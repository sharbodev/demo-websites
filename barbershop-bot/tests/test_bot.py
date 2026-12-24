import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

import booking
import config
import main

NOW = datetime(2026, 1, 5, 12, 10)  # Monday
TODAY, TOMORROW, SUNDAY = "2026-01-05", "2026-01-06", "2026-01-11"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(booking, "BOOKINGS_FILE", tmp_path / "bookings.json")
    for name in ("CLIENTS_FILE", "REVIEWS_FILE", "LOYALTY_LOG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name}.json")
    monkeypatch.setattr(config, "now", lambda: NOW)
    monkeypatch.setattr(main, "bot", AsyncMock())


def record(**kw):
    return {
        "id": "bk_1", "user_id": 1, "username": "ivan_petrov", "client_name": "Иван",
        "client_phone": "0555", "service_id": "haircut", "service_name": "Стрижка", "price": 600,
        "barber_id": "alex", "barber_name": "Алекс", "date": TOMORROW, "time": "12:00",
        "status": "confirmed", **kw,
    }


def run_loop_once(loop, monkeypatch):
    monkeypatch.setattr(main.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loop())


def make_state():
    return FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=1, user_id=1))


def make_message(text="0555123456"):
    msg = MagicMock(text=text, contact=None, answer=AsyncMock())
    msg.from_user.id, msg.from_user.username, msg.from_user.first_name = 1, "ivan_petrov", "Иван"
    return msg


def make_callback(data, user_id=1):
    cb = MagicMock(data=data, answer=AsyncMock())
    cb.from_user.id = user_id
    cb.message.edit_text, cb.message.answer = AsyncMock(), AsyncMock()
    return cb


# --- time zone

def test_now_uses_business_time_zone(monkeypatch):
    monkeypatch.undo()
    expected = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=6)
    assert abs(config.now() - expected) < timedelta(seconds=5)


# --- availability

def test_past_times_are_hidden_today():
    assert booking.get_available_slots(TODAY, "any", 60)[0] == "12:30"


def test_working_hours_and_duration_are_respected():
    slots = booking.get_available_slots(SUNDAY, "any", 60)  # 11:00 - 19:00
    assert (slots[0], slots[-1]) == ("11:00", "18:00")


def test_closed_day(monkeypatch):
    monkeypatch.setattr(config, "get_business_context", lambda: {"working_hours": {"sunday": "Выходной"}})
    assert booking.get_available_slots(SUNDAY, "any", 60) == []


def test_overlap_uses_service_length():
    booking.save_booking(record(service_id="combo"))  # 12:00 - 13:00
    slots = booking.get_available_slots(TOMORROW, "alex", 40)
    assert "11:00" in slots and "13:00" in slots
    assert not {"11:30", "12:00", "12:30"} & set(slots)
    assert "12:00" in booking.get_available_slots(TOMORROW, "john", 40)


def test_cancelled_booking_frees_the_slot():
    booking.save_booking(record(status="cancelled"))
    assert "12:00" in booking.get_available_slots(TOMORROW, "alex", 40)


def test_old_any_bookings_still_take_capacity():
    for i in range(3):
        booking.save_booking(record(id=f"bk_{i}", barber_id="any"))
    assert "12:00" not in booking.get_available_slots(TOMORROW, "any", 40)


# --- creating bookings

def test_any_gets_real_distinct_barbers_until_full():
    got = {booking.create_booking(record(id=f"bk_{i}", barber_id="any"), 40)["barber_id"] for i in range(3)}
    assert got == {"alex", "john", "samat"}
    with pytest.raises(booking.SlotUnavailableError):
        booking.create_booking(record(id="bk_4", barber_id="any"), 40)


def test_double_booking_is_rejected():
    booking.create_booking(record(), 40)
    with pytest.raises(booking.SlotUnavailableError):
        booking.create_booking(record(id="bk_2", time="12:30"), 40)


def test_supabase_failure_is_not_hidden(monkeypatch):
    client = MagicMock()
    client.table.side_effect = RuntimeError("down")
    monkeypatch.setattr(config, "supabase_client", client)
    with pytest.raises(booking.BookingStorageError):
        booking.create_booking(record(), 40)
    assert not booking.BOOKINGS_FILE.exists()


# --- conversation

async def book(state, **kw):
    data = record(**kw)
    await state.update_data(duration_minutes=40, **{
        k: data[k] for k in ("service_id", "service_name", "price", "barber_id", "barber_name", "date", "time", "client_name")
    })
    msg = make_message()
    await main.process_phone(msg, state)
    return msg


def test_full_wizard():
    async def go():
        state = make_state()
        await main.process_service(make_callback("select_service:haircut"), state)
        await main.process_barber(make_callback("select_barber:any"), state)
        await main.process_date(make_callback(f"select_date:{TOMORROW}"), state)
        await main.process_time(make_callback("select_time:14:30"), state)
        await main.process_name(make_message("Иван"), state)
        await main.process_phone(make_message(), state)
        assert await state.get_state() is None
    asyncio.run(go())
    [saved] = booking.load_bookings()
    assert saved["time"] == "14:30" and saved["barber_id"] in {"alex", "john", "samat"}
    # Underscores in usernames must be escaped or Telegram rejects the owner's notification
    assert r"ivan\_petrov" in main.bot.send_message.call_args.args[1]


def test_taken_slot_offers_other_times():
    async def go():
        booking.save_booking(record())
        state = make_state()
        msg = await book(state)
        assert await state.get_state() == main.BookingState.waiting_for_time.state
        assert "успешно" not in str(msg.answer.call_args_list)
    asyncio.run(go())
    assert len(booking.load_bookings()) == 1


def test_failed_save_tells_client_and_owner(monkeypatch):
    monkeypatch.setattr(booking, "save_booking", MagicMock(side_effect=booking.BookingStorageError("x")))
    msg = asyncio.run(book(make_state()))
    assert "НЕ закреплено" in msg.answer.call_args.args[0]
    assert "0555123456" in main.bot.send_message.call_args.args[1]


@pytest.mark.parametrize("date,time,user_id,status", [
    (TOMORROW, "12:00", 1, "cancelled"),
    (TODAY, "14:00", 1, "confirmed"),   # less than 3 hours left
    (TOMORROW, "12:00", 2, "confirmed"),  # somebody else's booking
])
def test_cancellation_rules(date, time, user_id, status):
    booking.save_booking(record(date=date, time=time))
    asyncio.run(main.cb_cancel_booking(make_callback("cancel_bk:bk_1", user_id)))
    assert booking.load_bookings()[0]["status"] == status


# --- background loops

@pytest.mark.parametrize("date,time,flag", [
    (TOMORROW, "11:30", "reminder_sent_24h"),
    (TODAY, "14:00", "reminder_sent_2h"),
])
def test_reminders_are_sent_once(date, time, flag, monkeypatch):
    booking.save_booking(record(date=date, time=time))
    run_loop_once(main.booking_reminder_loop, monkeypatch)
    run_loop_once(main.booking_reminder_loop, monkeypatch)
    assert main.bot.send_message.await_count == 1
    assert booking.load_bookings()[0][flag] is True


@pytest.mark.parametrize("date,expected", [(TODAY, 1), ("2025-12-01", 0)])
def test_reviews_only_for_recent_visits(date, expected, monkeypatch):
    booking.save_booking(record(date=date, time="10:00", status="completed", loyalty_processed=True))
    run_loop_once(main.loyalty_processing_loop, monkeypatch)
    assert main.bot.send_message.await_count == expected


def test_loyalty_visit_is_counted(monkeypatch):
    booking.save_booking(record(date=TODAY, time="10:00", status="completed"))
    run_loop_once(main.loyalty_processing_loop, monkeypatch)
    assert config.get_client_by_tg_id(1)["loyalty_visits"] == 1
    assert booking.load_bookings()[0]["loyalty_processed"] is True


def test_referral_clients_without_phone_stay_separate():
    a = config.get_or_create_client(1, "a", "Аня", "", "X-1")
    b = config.get_or_create_client(2, "b", "Бек", "", "X-1")
    assert a["id"] != b["id"]
