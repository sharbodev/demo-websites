import json
import logging
import re
from pathlib import Path
from datetime import datetime, timedelta
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
import config

logger = logging.getLogger(__name__)

# File to persist bookings locally (fallback)
BOOKINGS_FILE = Path(__file__).resolve().parent / "bookings.json"

class BookingState(StatesGroup):
    waiting_for_service = State()
    waiting_for_barber = State()
    waiting_for_date = State()
    waiting_for_time = State()
    waiting_for_name = State()
    waiting_for_phone = State()

class BookingStorageError(Exception):
    """The bookings database could not be read or written."""

class SlotUnavailableError(Exception):
    """The requested time is no longer free."""

def _load_local_bookings() -> list:
    if not BOOKINGS_FILE.exists():
        return []
    try:
        with open(BOOKINGS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Error loading bookings: {e}")
        return []

def save_local_bookings(bookings: list):
    with open(BOOKINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(bookings, f, ensure_ascii=False, indent=2)

def load_bookings() -> list:
    """
    Loads bookings, oldest first. Supabase returns at most 1000 rows per request,
    so ask for the newest ones.
    """
    if config.supabase_client:
        try:
            res = (
                config.supabase_client.table("barbershop_bookings")
                .select("*").order("created_at", desc=True).execute()
            )
            return list(reversed(res.data or []))
        except Exception as e:
            logger.error(f"Error loading bookings from Supabase: {e}")
            return []
    return _load_local_bookings()

def load_day_bookings(date_str: str) -> list:
    """
    Active bookings for one day. Raises BookingStorageError instead of returning an
    empty list, because an empty list would make every slot look free.
    """
    if config.supabase_client:
        try:
            res = (
                config.supabase_client.table("barbershop_bookings")
                .select("*").eq("date", date_str).execute()
            )
            bookings = res.data or []
        except Exception as e:
            raise BookingStorageError(f"Could not load bookings for {date_str}: {e}") from e
    else:
        bookings = [b for b in _load_local_bookings() if b.get("date") == date_str]
    return [b for b in bookings if b.get("status") != "cancelled"]

def save_booking(booking_data: dict):
    """
    Saves a booking. Raises BookingStorageError on failure, so the client is never
    told "success" for a booking the barbershop cannot see.
    """
    try:
        if config.supabase_client:
            config.supabase_client.table("barbershop_bookings").insert(booking_data).execute()
        else:
            save_local_bookings(_load_local_bookings() + [booking_data])
    except Exception as e:
        raise BookingStorageError(f"Could not save booking: {e}") from e
    logger.info("Booking saved.")

def update_booking(booking_id: str, **fields):
    """Updates one booking. The local file is reread so newer bookings are not overwritten."""
    if config.supabase_client:
        config.supabase_client.table("barbershop_bookings").update(fields).eq("id", booking_id).execute()
        return
    bookings = _load_local_bookings()
    for b in bookings:
        if b.get("id") == booking_id:
            b.update(fields)
    save_local_bookings(bookings)

# ----------------- Availability -----------------

SLOT_STEP_MINUTES = 30
DEFAULT_DURATION_MINUTES = 60
DEFAULT_HOURS = (10 * 60, 21 * 60)

def _to_minutes(time_str: str) -> int:
    hours, minutes = time_str.split(":")[:2]
    return int(hours) * 60 + int(minutes)

def get_working_hours(date_str: str):
    """Returns (open, close) in minutes from midnight, or None if closed that day."""
    weekday = datetime.strptime(date_str, "%Y-%m-%d").weekday()
    key = {5: "saturday", 6: "sunday"}.get(weekday, "weekdays")
    hours = str((config.get_business_context().get("working_hours") or {}).get(key) or "").strip()
    if not hours:
        return DEFAULT_HOURS
    if "24/7" in hours or "круглосуточно" in hours.lower():
        return (0, 24 * 60)
    times = re.findall(r"(\d{1,2})[:.](\d{2})", hours)
    if len(times) < 2:
        return None  # e.g. "Выходной"
    opens, closes = (int(h) * 60 + int(m) for h, m in times[:2])
    if closes <= opens:
        closes = 24 * 60  # open past midnight: offer slots until the end of the day
    return (opens, closes)

def _free_barbers(start: int, duration: int, day_bookings: list, barbers: list, durations: dict) -> list:
    """Barbers with nothing overlapping [start, start + duration)."""
    active_ids = {b["id"] for b in barbers}
    busy, unassigned = set(), 0
    for b in day_bookings:
        try:
            b_start = _to_minutes(b["time"])
        except (KeyError, ValueError, AttributeError):
            continue
        b_end = b_start + durations.get(b.get("service_id"), DEFAULT_DURATION_MINUTES)
        if b_start < start + duration and start < b_end:
            if b.get("barber_id") in active_ids:
                busy.add(b["barber_id"])
            elif b.get("barber_id") in (None, "any"):
                unassigned += 1
    free = [b for b in barbers if b["id"] not in busy]
    # Old bookings without a specific barber still need somebody to do them
    return free if len(free) > unassigned else []

def get_available_slots(date_str: str, barber_id: str, duration: int) -> list:
    hours = get_working_hours(date_str)
    if not hours:
        return []
    opens, closes = hours
    now = config.now()
    day_start = datetime.strptime(date_str, "%Y-%m-%d")
    day_bookings = load_day_bookings(date_str)
    barbers = config.get_active_barbers()
    durations = config.get_service_durations()

    slots = []
    for start in range(opens, closes - duration + 1, SLOT_STEP_MINUTES):
        if day_start + timedelta(minutes=start) <= now:
            continue
        free = _free_barbers(start, duration, day_bookings, barbers, durations)
        if free and (barber_id == "any" or any(b["id"] == barber_id for b in free)):
            slots.append(f"{start // 60:02d}:{start % 60:02d}")
    return slots

def create_booking(record: dict, duration: int) -> dict:
    """
    Rechecks the slot, assigns a real barber if the client chose "any", and saves.
    Deliberately has no awaits: two clients cannot both pass the check.
    """
    start = _to_minutes(record["time"])
    starts_at = datetime.strptime(record["date"], "%Y-%m-%d") + timedelta(minutes=start)
    if starts_at <= config.now():
        raise SlotUnavailableError(record["time"])

    day_bookings = load_day_bookings(record["date"])
    free = _free_barbers(
        start, duration, day_bookings, config.get_active_barbers(), config.get_service_durations()
    )
    if record["barber_id"] != "any":
        free = [b for b in free if b["id"] == record["barber_id"]]
    if not free:
        raise SlotUnavailableError(record["time"])

    # Give "any" bookings to whoever has the fewest that day
    barber = min(free, key=lambda b: sum(d.get("barber_id") == b["id"] for d in day_bookings))
    record = {**record, "barber_id": barber["id"], "barber_name": barber["name"]}
    save_booking(record)
    return record

# Keyboard Builders for States
def get_services_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    services = config.get_active_services()
    ctx = config.get_business_context()
    for s in services:
        builder.button(
            text=f"{s['name']} ({s['price']} {ctx.get('currency', 'сом')})",
            callback_data=f"select_service:{s['id']}"
        )
    builder.adjust(1)
    builder.button(text="❌ Отмена", callback_data="cancel_booking")
    return builder.as_markup()

def get_barbers_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    barbers = config.get_active_barbers()
    
    # Any barber option
    builder.button(text="💇‍♂️ Любой свободный мастер", callback_data="select_barber:any")
    
    for b in barbers:
        builder.button(
            text=f"💈 {b['name']} ({b.get('rating', 5.0)} ⭐)",
            callback_data=f"select_barber:{b['id']}"
        )
    builder.adjust(1)
    builder.button(text="❌ Отмена", callback_data="cancel_booking")
    return builder.as_markup()

def get_dates_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    today = config.now()
    
    # Generate buttons for next 5 days
    for i in range(5):
        date_val = today + timedelta(days=i)
        date_str = date_val.strftime("%Y-%m-%d")
        date_display = date_val.strftime("%d.%m")
        # Weekday name in Russian
        weekdays_ru = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
        wday = weekdays_ru[date_val.weekday()]
        
        day_label = "Сегодня" if i == 0 else "Завтра" if i == 1 else f"{wday}, {date_display}"
        builder.button(
            text=day_label,
            callback_data=f"select_date:{date_str}"
        )
    builder.adjust(2)
    builder.button(text="❌ Отмена", callback_data="cancel_booking")
    return builder.as_markup()

def get_times_keyboard(slots: list) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for slot in slots:
        builder.button(text=slot, callback_data=f"select_time:{slot}")
    builder.adjust(4)
    builder.row(InlineKeyboardButton(text="📅 Другой день", callback_data="change_date"))
    builder.row(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_booking"))
    return builder.as_markup()
