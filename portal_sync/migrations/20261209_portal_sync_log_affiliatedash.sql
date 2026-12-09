-- Log e estado do worker portal_sync. Rodar no affiliateDash (SQL editor).
-- Ficava no schema portal do AffiliatePortal; saiu de lá porque muita gente
-- tem acesso àquele banco (pedido do Douglas, 09/12).
--
-- Schema próprio, fora do public: não é exposto pela API (PostgREST) e
-- anon/authenticated não têm USAGE. Só o postgres (SQL editor) e o papel
-- portal_sync_reader enxergam.

create schema if not exists portal_sync;
revoke all on schema portal_sync from public, anon, authenticated;

-- Um registro por entidade por ciclo. cycle_id agrupa as entidades do ciclo.
create table if not exists portal_sync.sync_runs (
    id            bigint generated always as identity primary key,
    cycle_id      uuid        not null,
    source        text        not null check (source in ('affiliate_dash', 'affiliates')),
    entity        text        not null,
    started_at    timestamptz not null default now(),
    finished_at   timestamptz,
    rows_read     integer     not null default 0,  -- lidas na origem
    rows_eligible integer     not null default 0,  -- passaram no filtro da entidade
    rows_upserted integer     not null default 0,  -- inseridas/alteradas/reativadas de fato
    rows_deleted  integer     not null default 0,  -- deleted_at, checkout apagado, acesso removido
    rows_skipped  integer     not null default 0,  -- FK ausente, e-mail inválido, portal mais novo
    status        text        not null default 'running'
                  check (status in ('running', 'ok', 'error')),
    error         text
);

create index if not exists sync_runs_started_idx on portal_sync.sync_runs (started_at desc);
create index if not exists sync_runs_cycle_idx on portal_sync.sync_runs (cycle_id);
create index if not exists sync_runs_entity_started_idx
    on portal_sync.sync_runs (source, entity, started_at desc);

-- Um registro por linha que mudou ou falhou num run. Linha igual à origem
-- não gera item (só entra na contagem rows_read/rows_eligible).
--   action: inserted | updated | restored | soft_deleted | deleted | skipped
--           | access_added | access_removed | access_linked | access_unlinked
--           | email_conflict
--   detail: updated/restored -> {"changes": {campo: {"de": .., "para": ..}}}
--           soft_deleted     -> {"reason": "not_eligible" | "removed_from_source"}
--           deleted (checkout)-> {"reason": "not_winner" | "not_candidate" | "left_source_filter", ...}
--           skipped          -> {"reason": "fk_missing" | "invalid_email" | "portal_newer", ...}
--           access_*         -> {"email": "v***@dominio", "affiliate_id": ..}
create table if not exists portal_sync.sync_run_items (
    id         bigint generated always as identity primary key,
    run_id     bigint      not null references portal_sync.sync_runs (id) on delete cascade,
    entity     text        not null,
    record_id  uuid,
    action     text        not null,
    detail     jsonb       not null default '{}'::jsonb,
    created_at timestamptz not null default now()
);

create index if not exists sync_run_items_run_idx on portal_sync.sync_run_items (run_id);
create index if not exists sync_run_items_record_idx
    on portal_sync.sync_run_items (record_id, created_at desc);
create index if not exists sync_run_items_action_idx
    on portal_sync.sync_run_items (action, created_at desc);

create table if not exists portal_sync.sync_state (
    source          text not null check (source in ('affiliate_dash', 'affiliates')),
    entity          text not null,
    -- Nulo na primeira versão (ciclo completo); reservado para o incremental.
    cursor          text,
    last_success_at timestamptz,
    primary key (source, entity)
);

-- Consulta rápida: resumo por ciclo (mais recente primeiro).
create or replace view portal_sync.sync_cycles
with (security_invoker = true) as
select
    cycle_id,
    min(started_at)                                  as started_at,
    max(finished_at)                                 as finished_at,
    count(*) filter (where status = 'error')         as entities_with_error,
    sum(rows_read)                                   as rows_read,
    sum(rows_upserted)                               as rows_upserted,
    sum(rows_deleted)                                as rows_deleted,
    sum(rows_skipped)                                as rows_skipped,
    string_agg(entity || ': ' || error, ' | ' order by id)
        filter (where error is not null)             as errors
from portal_sync.sync_runs
group by cycle_id;

-- Consulta rápida: tudo que mudou ou falhou, com o contexto do run.
create or replace view portal_sync.sync_log
with (security_invoker = true) as
select
    i.created_at,
    r.cycle_id,
    r.entity   as run_entity,
    i.entity,
    i.action,
    i.record_id,
    i.detail,
    r.status   as run_status,
    i.run_id
from portal_sync.sync_run_items i
join portal_sync.sync_runs r on r.id = i.run_id;

alter table portal_sync.sync_runs      enable row level security;
alter table portal_sync.sync_run_items enable row level security;
alter table portal_sync.sync_state     enable row level security;

revoke all on portal_sync.sync_runs      from anon, authenticated;
revoke all on portal_sync.sync_run_items from anon, authenticated;
revoke all on portal_sync.sync_state     from anon, authenticated;
revoke all on portal_sync.sync_cycles    from anon, authenticated;
revoke all on portal_sync.sync_log       from anon, authenticated;

-- Papel do worker (20261209_role_reader_affiliatedash.sql). Continua só
-- com SELECT no catálogo do public; escreve apenas aqui. A conexão de log
-- desliga o default_transaction_read_only do papel na própria sessão.
grant usage on schema portal_sync to portal_sync_reader;
grant select, insert, update, delete on
    portal_sync.sync_runs,
    portal_sync.sync_run_items,
    portal_sync.sync_state
to portal_sync_reader;
grant usage, select on sequence
    portal_sync.sync_runs_id_seq,
    portal_sync.sync_run_items_id_seq
to portal_sync_reader;
grant select on portal_sync.sync_cycles, portal_sync.sync_log to portal_sync_reader;

-- Conferência: privilégios do papel no schema novo.
select table_name, string_agg(privilege_type, ', ' order by privilege_type) as privileges
from information_schema.role_table_grants
where grantee = 'portal_sync_reader' and table_schema = 'portal_sync'
group by table_name
order by table_name;
