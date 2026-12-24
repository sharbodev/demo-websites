-- Locks down client data. Run AFTER schema.sql and schema_migration.sql.
--
-- Without this, anyone holding the public "anon" key (it is visible in the admin website)
-- can read and change client names, phone numbers and bookings.
--
-- BEFORE running:
--   * the bot's SUPABASE_KEY must be the secret service_role key (it bypasses these rules);
--   * the admin website needs a Supabase Auth login, otherwise it will show no data.
--
-- AFTER running, give each owner access (create the user in Authentication > Users first):
--   INSERT INTO public.barbershop_admins (user_id)
--   SELECT id FROM auth.users WHERE email = 'owner@example.com';

BEGIN;

CREATE TABLE IF NOT EXISTS public.barbershop_admins (
    user_id UUID PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE
);
-- No policies on purpose: only the service_role key and the SQL Editor can manage admins.
ALTER TABLE public.barbershop_admins ENABLE ROW LEVEL SECURITY;

-- Being logged in is not enough, because Supabase allows public sign-ups by default.
CREATE OR REPLACE FUNCTION public.is_barbershop_admin()
RETURNS BOOLEAN
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT EXISTS (
        SELECT 1 FROM public.barbershop_admins WHERE user_id = auth.uid()
    );
$$;

DO $$
DECLARE
    t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'barbershop_services', 'barbershop_barbers', 'barbershop_settings',
        'barbershop_bookings', 'barbershop_clients', 'barbershop_loyalty_log',
        'barbershop_reviews'
    ] LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS "Admins only" ON public.%I', t);
        EXECUTE format(
            'CREATE POLICY "Admins only" ON public.%I FOR ALL TO authenticated '
            'USING ((SELECT public.is_barbershop_admin())) '
            'WITH CHECK ((SELECT public.is_barbershop_admin()))', t);
    END LOOP;
END $$;

COMMIT;
