-- Rodar no affiliateDash (SQL editor).
-- Papel do worker portal_sync: SELECT nas 8 tabelas do catálogo. A única
-- escrita é no schema portal_sync (log/estado/lock), com GRANTs dados em
-- 20261209_portal_sync_log_affiliatedash.sql. Trocar SENHA_AQUI antes de rodar (ex.:
-- `openssl rand -hex 32`, que não tem caractere que precise de escape na URL).
--
-- BYPASSRLS: as 8 tabelas têm RLS ligado e nenhuma policy para este papel.
-- Sem o atributo, os SELECTs voltariam VAZIOS sem erro, e o worker marcaria
-- todo o catálogo do portal como removido. O acesso continua limitado pelos
-- GRANTs abaixo: BYPASSRLS não dá permissão em tabela nenhuma.
--
-- Conexão (pooler em modo sessão, porta 5432; host no botão Connect):
--   postgresql://portal_sync_reader.eagomlcnhjpofqunbedf:<senha>@<host-do-pooler>:5432/postgres

create role portal_sync_reader
    login
    password 'SENHA_AQUI'
    bypassrls
    connection limit 5;

-- Uma leitura do catálogo não deveria passar de segundos.
alter role portal_sync_reader set statement_timeout = '60s';
-- Garante que nenhuma escrita passe, mesmo com GRANT dado por engano depois.
alter role portal_sync_reader set default_transaction_read_only = on;

grant usage on schema public to portal_sync_reader;
grant select on
    public.niches,
    public.networks,
    public.products,
    public.products_urls,
    public.script_network_pages,
    public.product_html_templates,
    public.assets,
    public.checkouts
to portal_sync_reader;

-- Conferência: deve listar só SELECT nas 8 tabelas.
select table_name, privilege_type
from information_schema.role_table_grants
where grantee = 'portal_sync_reader'
order by table_name;

-- Para revogar tudo depois:
--   revoke all on all tables in schema public from portal_sync_reader;
--   revoke usage on schema public from portal_sync_reader;
--   drop role portal_sync_reader;
