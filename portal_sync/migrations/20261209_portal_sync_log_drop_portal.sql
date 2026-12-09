-- Rodar no AffiliatePortal (SQL editor), SÓ DEPOIS do deploy do worker que
-- grava o log no affiliateDash (20261209_portal_sync_log_affiliatedash.sql).
-- Antes disso o worker em produção ainda escreve aqui e os ciclos falhariam.
--
-- Remove log e estado do worker do schema portal (muita gente tem acesso a
-- este banco). O histórico de 09/12 que estava aqui não é copiado.

-- Conferência antes: o último run aqui deve ser anterior ao deploy.
select max(started_at) as ultimo_run_no_portal from portal.sync_runs;

drop view  if exists portal.sync_log;
drop view  if exists portal.sync_cycles;
drop table if exists portal.sync_run_items;
drop table if exists portal.sync_runs;
drop table if exists portal.sync_state;

-- Conferência: o writer não deve ter mais nada com sync_ no nome.
select table_name, privilege_type
from information_schema.role_table_grants
where grantee = 'portal_sync_writer' and table_name like 'sync%';
