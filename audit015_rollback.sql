begin;
set local lock_timeout = '5s';
drop trigger if exists guard_neona_public_booking_overlap on public.agency_meetings;
drop function if exists public.guard_neona_public_booking_overlap();
commit;
