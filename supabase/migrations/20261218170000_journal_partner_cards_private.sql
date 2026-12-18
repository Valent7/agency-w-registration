create table public.journal_partner_cards (
 owner_id bigint primary key references public.agency_members(telegram_id) on delete cascade,
 display_name text not null check (char_length(display_name) between 2 and 70),
 story text not null default '' check (char_length(story)<=650),
 email text not null default '' check (char_length(email)<=150),
 tg text not null default '' check (char_length(tg)<=32),
 wa text not null default '' check (char_length(wa)<=16),
 portrait text not null default '' check (char_length(portrait)<=180000),
 recording text not null default '' check (recording='' or recording ~ '^[0-9a-f]{32}\.(mp3|m4a|mp4|webm|ogg|wav)$'),
 published boolean not null default false,
 consent_at timestamptz, consent_version text,
 updated_at timestamptz not null default now(),
 check (not published or (consent_at is not null and consent_version is not null))
);
alter table public.journal_partner_cards enable row level security;
revoke all on table public.journal_partner_cards from public, anon, authenticated;
grant select,insert,update,delete on public.journal_partner_cards to service_role;