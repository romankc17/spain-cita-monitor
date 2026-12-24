begin;

create table if not exists spain_monitor.applicants (
    id boolean primary key default true check (id),
    roster jsonb not null check (jsonb_typeof(roster) = 'array' and jsonb_array_length(roster) > 0)
);
alter table spain_monitor.applicants enable row level security;
revoke all on spain_monitor.applicants from public, anon, authenticated, service_role, spain_runner;
drop policy if exists monitor_read_applicants on spain_monitor.applicants;
create policy monitor_read_applicants on spain_monitor.applicants
    for select to spain_runner using (id);
grant select on spain_monitor.applicants to spain_runner;

commit;
