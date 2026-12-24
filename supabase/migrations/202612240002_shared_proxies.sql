begin;

create table if not exists spain_monitor.proxies (
    position bigint generated always as identity unique,
    tag text primary key,
    url text not null unique,
    enabled boolean not null default true
);
revoke all on spain_monitor.proxies from public;
alter table spain_monitor.proxies enable row level security;
drop policy if exists monitor_proxies on spain_monitor.proxies;
create policy monitor_proxies on spain_monitor.proxies
    for all to spain_runner using (true) with check (true);
grant select, insert, update, delete on spain_monitor.proxies to spain_runner;

commit;
