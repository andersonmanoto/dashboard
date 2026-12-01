-- Rode isso no SQL editor do Supabase (ou via psql) do projeto do dashboard.
-- Pode rodar antes ou depois do deploy: o backend só lê estas tabelas quando
-- LEAD_ROUTING_ENABLED=true (desligado por padrão).
--
-- Roteamento de leads por canal (contrato em
-- docs/lead-channel-routing-contrato-backend.md). O backend decide, canal a
-- canal, se o lead (compra "neworder" ou carrinho "abandon") entra na fila:
-- casa as regras ativas do canal pro lead_type do lead, NULL = "todos", e a
-- regra mais específica vence (desempate: priority, depois created_at). Sem
-- regra que case, o lead não entra naquele canal. O critério próprio de cada
-- canal (ex.: Nuyu recebe upsell, AWeber BG/DS24 só front) continua valendo;
-- a regra entra por cima.
--
-- 1. channels: catálogo dos canais (email, sms, nuyu, salesbound).
-- 2. lead_channel_rules: regras de recebimento por canal + lead_type.
-- 3. Seed combinado com o Douglas em 01/12/2026: duas regras catch-all por
--    canal (abandon e neworder, todas as dimensões NULL), pra o go-live ficar
--    idêntico ao comportamento de hoje. Pra restringir um canal depois, além
--    de criar a regra específica é preciso DESATIVAR a catch-all: enquanto
--    ela estiver ativa, o lead que não casa com a específica cai nela.
-- 4. abandoned_carts.checkout_id: checkout de origem do carrinho (potes,
--    ticket e idioma no match). O backend preenche dali pra frente; o
--    backfill no fim desta migration cobre os carrinhos antigos.
-- 5. sales_bound_lead_queue aceita status 'skipped' (IPN que não casou com
--    nenhuma regra do canal salesbound; o motivo vai em last_error). A regra
--    da SalesBound é aplicada na hora do envio, porque o IPN cru chega antes
--    do event_id estar ligado.

begin;

-- 1. channels ---------------------------------------------------------------

create table if not exists public.channels (
  id uuid primary key default gen_random_uuid(),
  slug text not null unique,
  name text not null,
  kind text not null,
  queue_table text,
  is_active boolean not null default true,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint channels_kind_check check (kind in ('internal', 'partner'))
);

insert into public.channels (slug, name, kind, queue_table) values
  ('email',      'Email',     'internal', 'aweber_lead_queue'),
  ('sms',        'SMS',       'internal', 'slicktext_sync_queue'),
  ('nuyu',       'Nuyu',      'partner',  'nuyu_lead_queue'),
  ('salesbound', 'SaleBound', 'partner',  'sales_bound_lead_queue')
on conflict (slug) do nothing;

-- 2. lead_channel_rules -----------------------------------------------------

create table if not exists public.lead_channel_rules (
  id uuid primary key default gen_random_uuid(),
  channel_id uuid not null references public.channels(id) on delete cascade,
  lead_type text not null,
  network_id uuid references public.networks(id) on delete cascade,
  niche_id uuid references public.niches(id) on delete cascade,
  product_id uuid references public.products(id) on delete cascade,
  quantity integer,
  ticket text,
  language text,
  priority integer not null default 0,
  is_active boolean not null default true,
  starts_at timestamptz,
  ends_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint lead_channel_rules_lead_type_check
    check (lead_type in ('neworder', 'abandon')),
  constraint lead_channel_rules_period_check
    check (starts_at is null or ends_at is null or starts_at < ends_at),
  -- Idioma sempre em maiúsculo, no formato de checkouts.language (EN, ES...).
  -- O backend compara sem diferenciar maiúsculas, mas assim o painel não
  -- cria duas regras iguais com "en" e "EN".
  constraint lead_channel_rules_language_upper_check
    check (language is null or language = upper(language)),
  constraint lead_channel_rules_unique
    unique nulls not distinct
    (channel_id, lead_type, network_id, niche_id, product_id, quantity, ticket, language)
);

create index if not exists idx_lead_channel_rules_channel
  on public.lead_channel_rules (channel_id, lead_type)
  where is_active;

-- updated_at automático (mesma função dos triggers da events)
drop trigger if exists trg_channels_updated_at on public.channels;
create trigger trg_channels_updated_at
  before update on public.channels
  for each row execute function public.update_updated_at_column();

drop trigger if exists trg_lead_channel_rules_updated_at on public.lead_channel_rules;
create trigger trg_lead_channel_rules_updated_at
  before update on public.lead_channel_rules
  for each row execute function public.update_updated_at_column();

-- Acesso: service_role (backend) lê e escreve; o painel (authenticated) lê.
-- A UI de CRUD das regras vai precisar de policies de escrita próprias.
alter table public.channels enable row level security;
alter table public.lead_channel_rules enable row level security;

drop policy if exists channels_read on public.channels;
create policy channels_read
  on public.channels for select to authenticated using (true);

drop policy if exists lead_channel_rules_read on public.lead_channel_rules;
create policy lead_channel_rules_read
  on public.lead_channel_rules for select to authenticated using (true);

-- 3. Seed: abandon + neworder catch-all por canal ---------------------------

insert into public.lead_channel_rules (channel_id, lead_type)
select c.id, t.lead_type
from public.channels c
cross join (values ('neworder'), ('abandon')) as t(lead_type)
on conflict on constraint lead_channel_rules_unique do nothing;

-- 4. abandoned_carts.checkout_id --------------------------------------------

alter table public.abandoned_carts
  add column if not exists checkout_id uuid
    references public.checkouts(id) on delete set null;

create index if not exists idx_abandoned_carts_checkout_id
  on public.abandoned_carts (checkout_id);

-- 5. sales_bound_lead_queue: status 'skipped' -------------------------------

alter table public.sales_bound_lead_queue
  drop constraint if exists sales_bound_lead_queue_status_check;
alter table public.sales_bound_lead_queue
  add constraint sales_bound_lead_queue_status_check
  check (status in ('pending', 'sent', 'failed', 'skipped'));

-- Pulado por regra sai da fila junto com os enviados (7 dias)
create or replace function public.cleanup_sales_bound_lead_queue()
returns void
language sql
as $$
  delete from public.sales_bound_lead_queue
  where (status = 'sent' and sent_at < now() - interval '7 days')
     or (status = 'skipped' and updated_at < now() - interval '7 days')
     or (status = 'failed' and updated_at < now() - interval '30 days');
$$;

commit;

-- Backfill opcional de abandoned_carts.checkout_id (fora da transação; pode
-- demorar em tabela grande). Mesma busca do backend: checkout pelo codename
-- (checkout_code é único por rede + conta). Na BuyGoods o account_id do
-- carrinho vem no payload.
update public.abandoned_carts ac
set checkout_id = c.id
from public.checkouts c
where ac.checkout_id is null
  and coalesce(ac.product_codename, '') <> ''
  and c.checkout_code = ac.product_codename
  and c.network_id = ac.network_id
  and (ac.payload->>'account_id' is null
       or c.account_id = ac.payload->>'account_id');

-- Conferência:
--   select c.slug, r.lead_type, r.is_active from lead_channel_rules r
--   join channels c on c.id = r.channel_id order by 1, 2;
--   -> 8 linhas (4 canais x neworder/abandon)
