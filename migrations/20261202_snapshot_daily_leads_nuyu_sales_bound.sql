-- Rode isso no SQL editor do Supabase (ou via psql) do projeto do dashboard.
--
-- Mais duas snapshots de envio de leads, com as mesmas colunas e regras de
-- snapshot_daily_leads_email / snapshot_daily_leads_sms
-- (20261118_snapshot_daily_leads_email_sms.sql):
--
--   snapshot_daily_leads_nuyu         <- nuyu_lead_queue         (platform = 'nuyu')
--   snapshot_daily_leads_sales_bound  <- sales_bound_lead_queue  (platform = 'sales_bound')
--
-- Regras (iguais às de e-mail/SMS):
--   - Conta LEAD, não linha da fila; a data é o primeiro created_at do lead,
--     no fuso America/Sao_Paulo.
--   - success: pelo menos uma linha do lead com status 'sent'
--   - error:   todas as linhas terminaram ('sent'/'failed'/'skipped') e
--              nenhuma foi enviada, e pelo menos uma 'failed'
--   - pending: lead ainda não conta; entra numa rodada seguinte do cron.
--
-- Nuyu:
--   - lead = event_id (venda) ou abandoned_cart_id (abandono); linhas
--     antigas, de antes de f31b9f4, não têm nenhum dos dois: cada linha conta
--     como um lead, com produto/rede null.
--   - lead_type pela coluna (backfill pelo payload já feito).
--
-- SalesBound:
--   - só venda (lead_type 'neworder'; colunas de abandono ficam 0).
--   - lead = order_id da DigiStore24. O IPN manda uma chamada por pagamento
--     (recorrência, add-on), então o mesmo pedido no mesmo dia é um lead só;
--     uma recorrência em outro dia conta como lead novo naquele dia (foi
--     outro envio pra SalesBound).
--   - 'skipped' = IPN que o roteamento por canal descartou de propósito
--     (lead_channel_rules): não é sucesso nem erro. Lead só com linhas
--     skipped não entra na contagem.
--   - produto/rede: da venda (event_id, ligado por trigger). Se o IPN chegou
--     antes do postback e ainda não tem event_id, cai no checkout da
--     DigiStore24 pelo checkout_code = product_id do IPN, e a rede é sempre
--     DigiStore24. Assim a combinação não muda quando o trigger ligar a venda
--     depois (o upsert nunca apaga, uma linha null ficaria órfã).
--
-- Mesma rotina das outras: a função update_daily_leads_snapshot(date), que o
-- pg_cron 'update-snapshot-daily-leads' já chama a cada 15 min (hoje e
-- ontem), passa a recalcular as quatro. UPSERT, nunca apaga (as filas são
-- limpas: sent/skipped 7 dias, failed 30 dias).
--
-- Carga inicial (o que ainda está nas filas):
--   select public.update_daily_leads_snapshot(d::date)
--   from generate_series(current_date - 30, current_date, '1 day') d;

begin;

-- 1. Tabelas ---------------------------------------------------------------------

create table if not exists public.snapshot_daily_leads_nuyu (
  id uuid primary key default gen_random_uuid(),
  snapshot_date date not null,
  platform text not null default 'nuyu',
  qty_neworder_success integer not null default 0,
  qty_neworder_error integer not null default 0,
  qty_abandon_success integer not null default 0,
  qty_abandon_error integer not null default 0,
  product_id uuid references public.products (id) on delete set null,
  network_id uuid references public.networks (id) on delete set null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint snapshot_daily_leads_nuyu_key
    unique nulls not distinct (snapshot_date, platform, network_id, product_id)
);

create index if not exists idx_snapshot_daily_leads_nuyu_product
  on public.snapshot_daily_leads_nuyu (product_id, snapshot_date);

create table if not exists public.snapshot_daily_leads_sales_bound (
  id uuid primary key default gen_random_uuid(),
  snapshot_date date not null,
  platform text not null default 'sales_bound',
  qty_neworder_success integer not null default 0,
  qty_neworder_error integer not null default 0,
  qty_abandon_success integer not null default 0,
  qty_abandon_error integer not null default 0,
  product_id uuid references public.products (id) on delete set null,
  network_id uuid references public.networks (id) on delete set null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint snapshot_daily_leads_sales_bound_key
    unique nulls not distinct (snapshot_date, platform, network_id, product_id)
);

create index if not exists idx_snapshot_daily_leads_sales_bound_product
  on public.snapshot_daily_leads_sales_bound (product_id, snapshot_date);

-- Mesmo acesso das outras snapshots: só service_role escreve; o front lê.
alter table public.snapshot_daily_leads_nuyu enable row level security;
alter table public.snapshot_daily_leads_sales_bound enable row level security;

drop policy if exists snapshot_daily_leads_nuyu_read on public.snapshot_daily_leads_nuyu;
create policy snapshot_daily_leads_nuyu_read
  on public.snapshot_daily_leads_nuyu for select to authenticated using (true);

drop policy if exists snapshot_daily_leads_sales_bound_read on public.snapshot_daily_leads_sales_bound;
create policy snapshot_daily_leads_sales_bound_read
  on public.snapshot_daily_leads_sales_bound for select to authenticated using (true);

-- 2. Nuyu ------------------------------------------------------------------------

create or replace function public.update_daily_leads_nuyu_snapshot(target_date date)
returns void
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_start timestamptz := (target_date::timestamp) at time zone 'America/Sao_Paulo';
  v_end   timestamptz := ((target_date + 1)::timestamp) at time zone 'America/Sao_Paulo';
begin
  insert into public.snapshot_daily_leads_nuyu as s (
    snapshot_date, platform, network_id, product_id,
    qty_neworder_success, qty_neworder_error,
    qty_abandon_success, qty_abandon_error,
    updated_at
  )
  select
    target_date, 'nuyu', l.network_id, l.product_id,
    count(*) filter (where l.lead_type = 'neworder' and l.ok),
    count(*) filter (where l.lead_type = 'neworder' and not l.ok and l.done),
    count(*) filter (where l.lead_type = 'abandon' and l.ok),
    count(*) filter (where l.lead_type = 'abandon' and not l.ok and l.done),
    now()
  from (
    select
      q.lead_type,
      coalesce(e.network_id, ac.network_id) as network_id,
      coalesce(e.product_id, ac.product_id) as product_id,
      bool_or(q.status = 'sent') as ok,
      bool_and(q.status in ('sent', 'failed')) as done
    from public.nuyu_lead_queue q
    left join public.events e on e.id = q.event_id
    left join public.abandoned_carts ac on ac.id = q.abandoned_cart_id
    -- folga de 1 dia, igual às outras (lead com mais de uma linha)
    where q.created_at >= v_start - interval '1 day'
      and q.created_at < v_end + interval '1 day'
    group by q.lead_type,
             coalesce(q.event_id::text, q.abandoned_cart_id::text, q.id::text),
             2, 3
    having min(q.created_at) >= v_start and min(q.created_at) < v_end
  ) l
  group by l.network_id, l.product_id
  on conflict (snapshot_date, platform, network_id, product_id) do update set
    qty_neworder_success = excluded.qty_neworder_success,
    qty_neworder_error   = excluded.qty_neworder_error,
    qty_abandon_success  = excluded.qty_abandon_success,
    qty_abandon_error    = excluded.qty_abandon_error,
    updated_at           = excluded.updated_at;
end;
$$;

-- 3. SalesBound ------------------------------------------------------------------

create or replace function public.update_daily_leads_sales_bound_snapshot(target_date date)
returns void
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_start timestamptz := (target_date::timestamp) at time zone 'America/Sao_Paulo';
  v_end   timestamptz := ((target_date + 1)::timestamp) at time zone 'America/Sao_Paulo';
  v_ds24  uuid;
begin
  select id into v_ds24 from public.networks where name = 'DigiStore24' limit 1;

  insert into public.snapshot_daily_leads_sales_bound as s (
    snapshot_date, platform, network_id, product_id,
    qty_neworder_success, qty_neworder_error,
    qty_abandon_success, qty_abandon_error,
    updated_at
  )
  select
    target_date, 'sales_bound', l.network_id, l.product_id,
    count(*) filter (where l.lead_type = 'neworder' and l.ok),
    count(*) filter (where l.lead_type = 'neworder' and not l.ok and l.done and l.any_failed),
    count(*) filter (where l.lead_type = 'abandon' and l.ok),
    count(*) filter (where l.lead_type = 'abandon' and not l.ok and l.done and l.any_failed),
    now()
  from (
    select
      q.lead_type,
      coalesce(e.network_id, v_ds24) as network_id,
      coalesce(e.product_id, (
        select c.product_id
        from public.checkouts c
        where c.network_id = v_ds24
          and c.checkout_code = q.product_id
          and c.product_id is not null
        limit 1
      )) as product_id,
      bool_or(q.status = 'sent') as ok,
      bool_and(q.status in ('sent', 'failed', 'skipped')) as done,
      bool_or(q.status = 'failed') as any_failed
    from public.sales_bound_lead_queue q
    left join public.events e on e.id = q.event_id
    where q.created_at >= v_start - interval '1 day'
      and q.created_at < v_end + interval '1 day'
    group by q.lead_type,
             coalesce(nullif(q.order_id, ''), q.id::text),
             2, 3
    having min(q.created_at) >= v_start and min(q.created_at) < v_end
  ) l
  group by l.network_id, l.product_id
  on conflict (snapshot_date, platform, network_id, product_id) do update set
    qty_neworder_success = excluded.qty_neworder_success,
    qty_neworder_error   = excluded.qty_neworder_error,
    qty_abandon_success  = excluded.qty_abandon_success,
    qty_abandon_error    = excluded.qty_abandon_error,
    updated_at           = excluded.updated_at;
end;
$$;

-- 4. Função das snapshots de lead (chamada pelo cron) ----------------------------

create or replace function public.update_daily_leads_snapshot(target_date date)
returns void
language plpgsql
security definer
set search_path = public, pg_temp
as $$
begin
  perform public.update_daily_leads_email_snapshot(target_date);
  perform public.update_daily_leads_sms_snapshot(target_date);
  perform public.update_daily_leads_nuyu_snapshot(target_date);
  perform public.update_daily_leads_sales_bound_snapshot(target_date);
end;
$$;

revoke all on function public.update_daily_leads_nuyu_snapshot(date) from public, anon, authenticated;
revoke all on function public.update_daily_leads_sales_bound_snapshot(date) from public, anon, authenticated;
grant execute on function public.update_daily_leads_nuyu_snapshot(date) to service_role;
grant execute on function public.update_daily_leads_sales_bound_snapshot(date) to service_role;

commit;

notify pgrst, 'reload schema';

-- Conferência:
-- select snapshot_date, sum(qty_neworder_success) nw_ok, sum(qty_neworder_error) nw_err,
--        sum(qty_abandon_success) ab_ok, sum(qty_abandon_error) ab_err
-- from public.snapshot_daily_leads_nuyu group by 1 order by 1 desc;
-- select snapshot_date, sum(qty_neworder_success) ok, sum(qty_neworder_error) err,
--        count(*) filter (where product_id is null) sem_produto
-- from public.snapshot_daily_leads_sales_bound group by 1 order by 1 desc;
