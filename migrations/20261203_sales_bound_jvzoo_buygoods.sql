-- Rode isso no SQL editor do Supabase ANTES do deploy do código que grava a
-- coluna network (sem ela, o insert de JVZoo/BuyGoods na fila falha).
--
-- SalesBound passa a receber JVZoo e BuyGoods além da DigiStore24, cada rede
-- num endpoint próprio da level7labs:
--   DigiStore24 -> .../wwgrowth/digistore24/webhook.php (IPN cru, como antes)
--   JVZoo       -> .../wwgrowth/jvzoo/webhook.php       (venda front)
--   BuyGoods    -> .../wwgrowth/buygoods/webhook.php    (venda front + carrinho)
--
-- JVZoo/BuyGoods não têm IPN dedicado: o EventProcessor grava o payload
-- original da rede (re-codificado como form) já com event_id ou
-- abandoned_cart_id, depois do filtro de front e das regras do canal. O
-- trigger de vínculo continua só pra DigiStore24 (sales_bound_find_event_id
-- filtra a rede; e ele só preenche event_id quando vem null).
--
-- Linhas existentes = DigiStore24 (default).

alter table public.sales_bound_lead_queue
  add column if not exists network text not null default 'DigiStore24';

alter table public.sales_bound_lead_queue
  drop constraint if exists sales_bound_lead_queue_network_check;
alter table public.sales_bound_lead_queue
  add constraint sales_bound_lead_queue_network_check
  check (network in ('DigiStore24', 'JVZoo', 'BuyGoods'));

alter table public.sales_bound_lead_queue
  drop constraint if exists sales_bound_lead_queue_lead_type_check;
alter table public.sales_bound_lead_queue
  add constraint sales_bound_lead_queue_lead_type_check
  check (lead_type in ('neworder', 'abandon'));

create index if not exists idx_sales_bound_lead_queue_network_status
  on public.sales_bound_lead_queue (network, status, created_at);

-- Conferência:
-- select network, lead_type, status, count(*)
-- from public.sales_bound_lead_queue group by 1, 2, 3 order by 1, 2, 3;
