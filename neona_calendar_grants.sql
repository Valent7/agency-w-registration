create table public.neona_calendar_grants (
  owner_id bigint primary key,
  sealed text not null
);
alter table public.neona_calendar_grants enable row level security;
revoke all on public.neona_calendar_grants from public, anon, authenticated;
grant select,insert,update,delete on public.neona_calendar_grants to service_role;
