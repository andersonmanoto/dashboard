-- Rode isso no SQL editor do Supabase (ou via psql) do projeto do dashboard.
--
-- Fila do webhook de carrinho abandonado do Douglas (pedido de 04/12/2026).
-- TODO carrinho abandonado que chega (BuyGoods, DigiStore24, JVZoo,
-- PagAmerican), sem roteamento por canal nem filtro de produto, vira uma
-- linha aqui com o JSON padronizado (app/services/abandon_webhook_service.py).
-- O cron do worker (cron_send_abandon_webhooks, a cada 5 min) faz o POST pra
-- ABANDON_WEBHOOK_URL. URL vazia = a fila só acumula.
--
-- Só daqui pra frente: sem backfill dos carrinhos antigos.

create table if not exists public.abandon_webhook_queue (
  id uuid primary key default gen_random_uuid(),
  abandoned_cart_id uuid
    references public.abandoned_carts(id) on delete set null,
  network text not null,
  email text,
  payload jsonb not null,
  status text not null default 'pending',
  attempts integer not null default 0,
  last_error text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  sent_at timestamptz,
  constraint abandon_webhook_queue_status_check
    check (status in ('pending', 'sent', 'failed')),
  -- Um envio por carrinho (null não conflita: carrinho apagado depois)
  constraint abandon_webhook_queue_cart_unique unique (abandoned_cart_id)
);

create index if not exists idx_abandon_webhook_queue_status
  on public.abandon_webhook_queue (status, created_at);

-- Limpeza automática (mesma retenção da nuyu_lead_queue):
--   - status='sent'   -> apaga depois de 7 dias
--   - status='failed' -> apaga depois de 30 dias
create extension if not exists pg_cron with schema extensions;

create or replace function public.cleanup_abandon_webhook_queue()
returns void
language sql
as $$
  delete from public.abandon_webhook_queue
  where (status = 'sent' and sent_at < now() - interval '7 days')
     or (status = 'failed' and updated_at < now() - interval '30 days');
$$;

do $$
begin
  if exists (select 1 from cron.job where jobname = 'cleanup-abandon-webhook-queue') then
    perform cron.unschedule('cleanup-abandon-webhook-queue');
  end if;
end $$;

select cron.schedule(
  'cleanup-abandon-webhook-queue',
  '0 3 * * *', -- 03:00 UTC, todo dia
  $$ select public.cleanup_abandon_webhook_queue(); $$
);
