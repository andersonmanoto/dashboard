-- Rodar no TIGER-FINANCE (projeto gfzpnlznqabhzcdaoxzt), SQL editor.
-- Trocar SENHA_AQUI antes de rodar (ex.: `openssl rand -hex 32`).
--
-- Cópia das 4 snapshots diárias de envio de lead do affiliateDash
-- (migrations/20261118_snapshot_daily_leads_email_sms.sql e
-- 20261202_snapshot_daily_leads_nuyu_sales_bound.sql na raiz do repo),
-- feita pelo worker portal_sync a cada 5 min:
--
--   brz.snapshot_daily_leads_email        <- AWeber
--   brz.snapshot_daily_leads_sms          <- SlickText
--   brz.snapshot_daily_leads_nuyu         <- Nuyu
--   brz.snapshot_daily_leads_sales_bound  <- SalesBound
--
-- Uma linha por (dia, plataforma, rede, produto); dia no fuso America/Sao_Paulo.
-- Contagem por lead: success = pelo menos um envio ok; error = terminou sem
-- nenhum envio ok e com falha. Lead pendente ainda não conta.
--
-- id = UUID da origem; source_updated_at = updated_at de lá; synced_at = hora
-- da última cópia gravada; deleted_at = linha que sumiu da origem.
-- product_id / network_id: UUIDs do affiliateDash, sem FK (aqui não existem
-- products/networks). product_name / network_name: nome lá na hora da cópia.
--
-- RLS não é alterado aqui: as tabelas seguem o padrão do schema brz. O papel
-- do worker tem BYPASSRLS, então grava de qualquer jeito.

begin;

do $$
declare
    t text;
begin
    foreach t in array array[
        'snapshot_daily_leads_email',
        'snapshot_daily_leads_sms',
        'snapshot_daily_leads_nuyu',
        'snapshot_daily_leads_sales_bound'
    ] loop
        execute format($f$
            create table brz.%1$I (
                id uuid primary key,
                snapshot_date date not null,
                platform text not null,
                qty_neworder_success integer not null default 0,
                qty_neworder_error integer not null default 0,
                qty_abandon_success integer not null default 0,
                qty_abandon_error integer not null default 0,
                product_id uuid,
                product_name text,
                network_id uuid,
                network_name text,
                source_updated_at timestamptz,
                synced_at timestamptz not null default now(),
                deleted_at timestamptz
            )$f$, t);

        -- Mesma chave da origem, só entre as linhas vivas: se a origem apagar
        -- uma linha e recriar a combinação com outro id, a antiga fica com
        -- deleted_at e não bloqueia a nova.
        execute format(
            'create unique index %1$I on brz.%2$I '
            '(snapshot_date, platform, network_id, product_id) nulls not distinct '
            'where deleted_at is null',
            t || '_key', t);
        execute format(
            'create index %1$I on brz.%2$I (snapshot_date, product_id)',
            t || '_date_idx', t);
    end loop;
end $$;

-- Papel do worker: só estas 4 tabelas. Conexão (pooler em modo SESSÃO, porta
-- 5432; host no botão Connect do projeto), em LEADS_SNAPSHOT_DATABASE_URL:
--   postgresql://leads_snapshot_sync.gfzpnlznqabhzcdaoxzt:<senha>@aws-0-us-east-2.pooler.supabase.com:5432/postgres?sslmode=require
create role leads_snapshot_sync
    login
    password '3a5d66fa5b894dd26826d310d09b469933cf46be9940e94526c3fca2a19f625e'
    bypassrls
    connection limit 3;

alter role leads_snapshot_sync set statement_timeout = '5min';
alter role leads_snapshot_sync set idle_in_transaction_session_timeout = '5min';

grant usage on schema brz to leads_snapshot_sync;
grant select, insert, update, delete on
    brz.snapshot_daily_leads_email,
    brz.snapshot_daily_leads_sms,
    brz.snapshot_daily_leads_nuyu,
    brz.snapshot_daily_leads_sales_bound
to leads_snapshot_sync;

commit;

-- Conferência: 4 tabelas, com DELETE, INSERT, SELECT, UPDATE para o worker.
select table_name, string_agg(privilege_type, ', ' order by privilege_type) as privileges
from information_schema.role_table_grants
where grantee = 'leads_snapshot_sync'
group by table_name
order by table_name;

-- Para desfazer:
--   drop table brz.snapshot_daily_leads_email, brz.snapshot_daily_leads_sms,
--     brz.snapshot_daily_leads_nuyu, brz.snapshot_daily_leads_sales_bound;
--   revoke usage on schema brz from leads_snapshot_sync;
--   drop role leads_snapshot_sync;
