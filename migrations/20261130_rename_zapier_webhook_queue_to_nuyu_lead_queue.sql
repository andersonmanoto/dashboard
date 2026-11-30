-- Renomeia zapier_webhook_queue -> nuyu_lead_queue.
--
-- O Zapier é só a ponte: os leads (neworder/abandon) vão pra Nuyu via um
-- webhook "Catch Hook" do Zapier. O nome novo deixa claro o destino.
--
-- Ordem do deploy:
--   1. Rodar ESTA migration. Ela cria uma view zapier_webhook_queue
--      apontando pra tabela nova, então o código antigo (ainda rodando na
--      VPS) continua inserindo/lendo/atualizando normalmente.
--   2. Deploy da API + worker com o código novo (e NUYU_WEBHOOK_URL no .env).
--   3. Rodar 20261130_drop_zapier_webhook_queue_compat_view.sql.

begin;

alter table public.zapier_webhook_queue rename to nuyu_lead_queue;

alter table public.nuyu_lead_queue
  rename constraint zapier_webhook_queue_pkey to nuyu_lead_queue_pkey;
alter table public.nuyu_lead_queue
  rename constraint zapier_webhook_queue_status_check to nuyu_lead_queue_status_check;
alter index public.idx_zapier_webhook_queue_status
  rename to idx_nuyu_lead_queue_status;

-- View de compatibilidade (temporária): view simples sobre uma tabela só é
-- atualizável no Postgres, então insert/update/select do código antigo via
-- PostgREST continuam funcionando.
create view public.zapier_webhook_queue as
  select * from public.nuyu_lead_queue;

-- Limpeza automática: troca função e job pelo nome novo.
create or replace function public.cleanup_nuyu_lead_queue()
returns void
language sql
as $$
  delete from public.nuyu_lead_queue
  where (status = 'sent' and sent_at < now() - interval '7 days')
     or (status = 'failed' and updated_at < now() - interval '30 days');
$$;

do $$
begin
  if exists (select 1 from cron.job where jobname = 'cleanup-zapier-webhook-queue') then
    perform cron.unschedule('cleanup-zapier-webhook-queue');
  end if;
  if exists (select 1 from cron.job where jobname = 'cleanup-nuyu-lead-queue') then
    perform cron.unschedule('cleanup-nuyu-lead-queue');
  end if;
end $$;

select cron.schedule(
  'cleanup-nuyu-lead-queue',
  '0 3 * * *', -- 03:00 UTC, todo dia
  $$ select public.cleanup_nuyu_lead_queue(); $$
);

drop function if exists public.cleanup_zapier_webhook_queue();

commit;
