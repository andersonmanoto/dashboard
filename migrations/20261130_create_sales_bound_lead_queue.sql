-- Rode isso no SQL editor do Supabase (ou via psql) do projeto do dashboard.
--
-- Fila de leads da SalesBound (DigiStore24 -> GNT -> SalesBound).
--
-- Antes, a integração "Generic" da DigiStore24 chamada SalesBound (Orders by
-- customers, evento Payment, POST, sem senha no IPN) mandava direto pra
-- https://api.level7labs.com/wwgrowth/digistore24/webhook.php. Agora a IPN URL
-- aponta pro nosso endpoint /digistore24/salesbound/{token}, que grava aqui o
-- corpo CRU da requisição (raw_body + content_type, byte a byte) e responde
-- "OK". O cron do worker (cron_send_sales_bound_leads) reenvia o mesmo corpo,
-- com o mesmo content-type, pra SalesBound -- sem mapear campo nenhum. Como o
-- IPN não tem senha, não há sha_sign pra preservar.
--
-- payload (jsonb) e as colunas order_id/email/phone/event/product_id são só
-- pra consulta/dashboard; o que vai pra SalesBound é o raw_body.
--
-- Sem unique em order_id: o IPN manda uma chamada por pagamento (inclusive
-- recorrências e add-ons), então o mesmo pedido pode aparecer mais de uma vez
-- de propósito.

create table if not exists public.sales_bound_lead_queue (
  id uuid primary key default gen_random_uuid(),
  raw_body text not null,
  content_type text,
  payload jsonb not null default '{}'::jsonb,
  order_id text,
  email text,
  phone text,
  event text,
  product_id text,
  status text not null default 'pending',
  attempts integer not null default 0,
  last_error text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  sent_at timestamptz,
  constraint sales_bound_lead_queue_status_check
    check (status in ('pending', 'sent', 'failed'))
);

create index if not exists idx_sales_bound_lead_queue_status
  on public.sales_bound_lead_queue (status, created_at);
create index if not exists idx_sales_bound_lead_queue_order_id
  on public.sales_bound_lead_queue (order_id);

-- Limpeza automática (mesma retenção da nuyu_lead_queue):
--   - status='sent'   -> apaga depois de 7 dias
--   - status='failed' -> apaga depois de 30 dias
create extension if not exists pg_cron with schema extensions;

create or replace function public.cleanup_sales_bound_lead_queue()
returns void
language sql
as $$
  delete from public.sales_bound_lead_queue
  where (status = 'sent' and sent_at < now() - interval '7 days')
     or (status = 'failed' and updated_at < now() - interval '30 days');
$$;

do $$
begin
  if exists (select 1 from cron.job where jobname = 'cleanup-sales-bound-lead-queue') then
    perform cron.unschedule('cleanup-sales-bound-lead-queue');
  end if;
end $$;

select cron.schedule(
  'cleanup-sales-bound-lead-queue',
  '0 3 * * *', -- 03:00 UTC, todo dia
  $$ select public.cleanup_sales_bound_lead_queue(); $$
);
