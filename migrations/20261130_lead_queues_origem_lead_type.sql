-- Rode isso no SQL editor do Supabase (ou via psql) do projeto do dashboard
-- ANTES do deploy do código que grava essas colunas (sem elas, o insert na
-- fila falha e o lead se perde).
--
-- nuyu_lead_queue e sales_bound_lead_queue ganham as mesmas colunas de
-- origem da aweber_lead_queue (20261106_abandoned_carts_product_network_
-- aweber_queue_fks.sql), pra cruzar o lead com produto/rede:
--   - lead_type          'neworder' (venda) ou 'abandon' (carrinho)
--   - event_id           FK events          (lead de venda)
--   - abandoned_cart_id  FK abandoned_carts (lead de abandono)
--
-- nuyu_lead_queue: o backend grava as três no insert. Backfill do lead_type
-- pelo payload; event_id/abandoned_cart_id das linhas antigas ficam null (a
-- fila é limpa em 7/30 dias, mesma decisão da AWeber).
--
-- sales_bound_lead_queue: só venda (lead_type = 'neworder', abandoned_cart_id
-- sempre null). O IPN da SalesBound chega por fora do postback de venda, em
-- qualquer ordem, então o event_id é ligado no banco por trigger dos dois
-- lados: no insert da fila (se a venda já existe) e no insert da events (se
-- o IPN chegou antes). Casa pelo order_id da DigiStore24, action_type
-- 'neworder', preferindo o evento cujo checkout_code = product_id do IPN.

begin;

-- 1. nuyu_lead_queue ------------------------------------------------------------

alter table public.nuyu_lead_queue
  add column if not exists lead_type text,
  add column if not exists abandoned_cart_id uuid
    references public.abandoned_carts(id) on delete set null,
  add column if not exists event_id uuid
    references public.events(id) on delete set null;

update public.nuyu_lead_queue
set lead_type = payload->>'lead_type'
where lead_type is null;

create index if not exists idx_nuyu_lead_queue_abandoned_cart_id
  on public.nuyu_lead_queue (abandoned_cart_id);
create index if not exists idx_nuyu_lead_queue_event_id
  on public.nuyu_lead_queue (event_id);

-- 2. sales_bound_lead_queue -----------------------------------------------------

alter table public.sales_bound_lead_queue
  add column if not exists lead_type text not null default 'neworder',
  add column if not exists abandoned_cart_id uuid
    references public.abandoned_carts(id) on delete set null,
  add column if not exists event_id uuid
    references public.events(id) on delete set null;

create index if not exists idx_sales_bound_lead_queue_abandoned_cart_id
  on public.sales_bound_lead_queue (abandoned_cart_id);
create index if not exists idx_sales_bound_lead_queue_event_id
  on public.sales_bound_lead_queue (event_id);

-- Venda (events) de um IPN da SalesBound: order_id da DigiStore24, neworder,
-- preferindo o produto do IPN (checkout_code); senão a primeira do pedido.
create or replace function public.sales_bound_find_event_id(
  p_order_id text, p_product_id text
)
returns uuid
language sql
stable
as $$
  select e.id
  from public.events e
  join public.networks n on n.id = e.network_id and n.name = 'DigiStore24'
  left join public.checkouts c on c.id = e.checkout_id
  where e.order_id = p_order_id
    and e.action_type = 'neworder'
  order by (c.checkout_code is not distinct from p_product_id) desc,
           e.created_at
  limit 1;
$$;

-- IPN chegou depois da venda: liga no insert da fila.
create or replace function public.sales_bound_lead_queue_link_event()
returns trigger
language plpgsql
as $$
begin
  if new.event_id is null and coalesce(new.order_id, '') <> '' then
    new.event_id := public.sales_bound_find_event_id(new.order_id, new.product_id);
  end if;
  return new;
exception when others then
  -- Nunca derruba o insert do IPN por causa do vínculo
  return new;
end;
$$;

drop trigger if exists trg_sales_bound_lead_queue_link_event
  on public.sales_bound_lead_queue;
create trigger trg_sales_bound_lead_queue_link_event
  before insert on public.sales_bound_lead_queue
  for each row execute function public.sales_bound_lead_queue_link_event();

-- Venda chegou depois do IPN: completa as linhas da fila ainda sem event_id.
create or replace function public.events_link_sales_bound_lead()
returns trigger
language plpgsql
as $$
begin
  if new.action_type = 'neworder' then
    update public.sales_bound_lead_queue q
    set event_id = public.sales_bound_find_event_id(q.order_id, q.product_id),
        updated_at = now()
    where q.event_id is null
      and q.order_id = new.order_id;
  end if;
  return null;
exception when others then
  -- Nunca derruba o insert da venda por causa da fila da SalesBound
  return null;
end;
$$;

drop trigger if exists trg_events_link_sales_bound_lead on public.events;
create trigger trg_events_link_sales_bound_lead
  after insert on public.events
  for each row execute function public.events_link_sales_bound_lead();

-- Backfill do que já está na fila
update public.sales_bound_lead_queue q
set event_id = public.sales_bound_find_event_id(q.order_id, q.product_id)
where q.event_id is null
  and coalesce(q.order_id, '') <> '';

commit;

-- Conferência:
-- select lead_type, count(*), count(event_id) as com_venda,
--        count(abandoned_cart_id) as com_carrinho
-- from public.nuyu_lead_queue group by 1;
-- select count(*), count(event_id) as com_venda from public.sales_bound_lead_queue;
