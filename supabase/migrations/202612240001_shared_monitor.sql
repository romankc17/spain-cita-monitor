begin;

create schema if not exists spain_monitor;
revoke all on schema spain_monitor from public;

create table if not exists spain_monitor.pool (
    id boolean primary key default true check (id),
    next_turn timestamptz not null default '-infinity',
    lease_until timestamptz not null default '-infinity',
    claim_id uuid
);
insert into spain_monitor.pool (id) values (true) on conflict do nothing;

create table if not exists spain_monitor.jobs (
    job_key text primary key,
    next_turn timestamptz not null
);

create table if not exists spain_monitor.preferences (
    id boolean primary key default true check (id),
    value jsonb not null
);

create or replace function spain_monitor.claim(
    job text, token uuid, interval_seconds integer, gap_seconds integer
) returns integer
language plpgsql
set search_path = pg_catalog
as $$
declare
    pool_state spain_monitor.pool%rowtype;
    now_at timestamptz;
    due_at timestamptz;
begin
    -- Serialize the shared pool turn and the per-job cooldown in one transaction.
    select * into strict pool_state from spain_monitor.pool where id for update;
    now_at := clock_timestamp();
    select greatest(pool_state.next_turn, (
        select next_turn from spain_monitor.jobs where job_key = job
    )) into due_at;
    if pool_state.lease_until > now_at then
        due_at := greatest(due_at, least(pool_state.lease_until, now_at + interval '10 seconds'));
    end if;
    if due_at > now_at then
        return least(2147483647, ceil(extract(epoch from due_at - now_at) * 1000))::integer;
    end if;

    insert into spain_monitor.jobs (job_key, next_turn)
    values (job, now_at + make_interval(secs => interval_seconds))
    on conflict (job_key) do update set next_turn = excluded.next_turn;

    update spain_monitor.pool
    set next_turn = now_at + make_interval(secs => gap_seconds),
        lease_until = now_at + interval '5 minutes',
        claim_id = token
    where id;
    return 0;
end;
$$;

create or replace function spain_monitor.finish(token uuid, pause_seconds integer)
returns void
language sql
set search_path = pg_catalog
as $$
    update spain_monitor.pool
    set claim_id = null, lease_until = '-infinity',
        next_turn = greatest(next_turn, clock_timestamp() + make_interval(secs => pause_seconds))
    where id and claim_id = token;
$$;

revoke execute on all functions in schema spain_monitor from public;
commit;
