-- Rodar no AffiliatePortal (SQL editor), DEPOIS de 20261209_portal_sync_control.sql.
-- Papel do worker portal_sync: escreve só no schema portal, só nas tabelas
-- que o worker usa. Não enxerga auth, storage, public nem as demais tabelas.
-- Trocar SENHA_AQUI antes de rodar (ex.: `openssl rand -hex 32`).
--
-- BYPASSRLS: todas as tabelas do portal têm RLS ligado, com policies só para
-- `authenticated`. Sem o atributo, o worker não leria nem gravaria nada.
-- O acesso continua limitado pelos GRANTs abaixo.
--
-- Conexão (pooler em modo SESSÃO, porta 5432 — o pg_advisory_lock não
-- funciona no modo transação, 6543; host no botão Connect):
--   postgresql://portal_sync_writer.bkmzxjkjstfmsodekbhm:<senha>@<host-do-pooler>:5432/postgres

create role portal_sync_writer
    login
    password 'SENHA_AQUI'
    bypassrls
    connection limit 5;

-- Um ciclo inteiro leva segundos; 5 min evita transação presa para sempre.
alter role portal_sync_writer set statement_timeout = '5min';
alter role portal_sync_writer set idle_in_transaction_session_timeout = '5min';

grant usage on schema portal to portal_sync_writer;

-- Catálogo + acesso: upsert (INSERT ... ON CONFLICT DO UPDATE), soft delete
-- (UPDATE deleted_at) e DELETE em checkouts / product_access / asset_access.
grant select, insert, update, delete on
    portal.niches,
    portal.networks,
    portal.products,
    portal.product_front_urls,
    portal.product_network_scripts,
    portal.product_html_templates,
    portal.assets,
    portal.checkouts,
    portal.product_access,
    portal.asset_access
to portal_sync_writer;

-- Log e estado do worker (DELETE = retenção de SYNC_LOG_RETENTION_DAYS).
grant select, insert, update, delete on
    portal.sync_runs,
    portal.sync_run_items,
    portal.sync_state
to portal_sync_writer;
grant usage, select on sequence
    portal.sync_runs_id_seq,
    portal.sync_run_items_id_seq
to portal_sync_writer;
grant select on portal.sync_cycles, portal.sync_log to portal_sync_writer;

-- Os CHECKs de affiliates, product_access e asset_access chamam esta função;
-- sem EXECUTE o INSERT falha com 42501 (permission denied for function).
grant execute on function portal.emails_are_valid(text[]) to portal_sync_writer;

-- Afiliados: hoje só leitura (preenche affiliate_id no acesso por e-mail).
-- Quando o módulo de afiliados for ligado (AFFILIATE_SOURCE_DATABASE_URL),
-- trocar por: grant select, insert, update on portal.affiliates, portal.affiliations
grant select on portal.affiliates, portal.affiliations to portal_sync_writer;

-- Conferência: tabelas e privilégios do papel.
select table_name, string_agg(privilege_type, ', ' order by privilege_type) as privileges
from information_schema.role_table_grants
where grantee = 'portal_sync_writer'
group by table_name
order by table_name;

-- Para revogar tudo depois:
--   revoke all on all tables in schema portal from portal_sync_writer;
--   revoke all on all sequences in schema portal from portal_sync_writer;
--   revoke usage on schema portal from portal_sync_writer;
--   drop role portal_sync_writer;
