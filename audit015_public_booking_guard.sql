-- Serialize calendar writes by owner. Apply the existing public-booking
-- buffer when either meeting originates in a public Neona session.
create function public.guard_neona_public_booking_overlap()
returns trigger
language plpgsql
volatile
set search_path = pg_catalog, public
as $$
begin
    if new.status in ('Отменена', 'Перенесена') then
        return new;
    end if;

    -- The availability SELECT must see commits made while waiting for the lock.
    if current_setting('transaction_isolation') <> 'read committed' then
        raise exception 'Calendar writes require read committed isolation';
    end if;
    perform pg_advisory_xact_lock(
        hashtextextended('agency_meetings:owner:' || new.owner_telegram_id::text, 0)
    );

    if exists (
        select 1
        from public.agency_meetings as existing
        where existing.owner_telegram_id = new.owner_telegram_id
          and existing.id is distinct from new.id
          and existing.status not in ('Отменена', 'Перенесена')
          and (new.source like 'Неона — сайт %' or existing.source like 'Неона — сайт %')
          and existing.start_at < new.end_at + interval '30 minutes'
          and existing.end_at > new.start_at - interval '30 minutes'
    ) then
        raise exclusion_violation using message = 'Calendar slot is no longer available';
    end if;
    return new;
end;
$$;

create trigger guard_neona_public_booking_overlap
before insert or update of owner_telegram_id, start_at, end_at, status, source
on public.agency_meetings
for each row execute function public.guard_neona_public_booking_overlap();
