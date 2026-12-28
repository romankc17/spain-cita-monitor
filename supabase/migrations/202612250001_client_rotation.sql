begin;

alter table spain_monitor.applicants
    add column if not exists next_client integer not null default 0 check (next_client >= 0);

drop policy if exists monitor_update_applicants on spain_monitor.applicants;
create policy monitor_update_applicants on spain_monitor.applicants
    for update to spain_runner using (id) with check (id);
grant update (roster, next_client) on spain_monitor.applicants to spain_runner;

commit;
