-- Rode isso no SQL editor do Supabase do projeto do dashboard (affiliateDash).
-- Rode antes das 03:00 UTC de 16/12: nessa hora a limpeza apaga da fila os
-- 'sent' de 08/12, e esse dia não dá mais pra recalcular (o script pula ele).
--
-- snapshot_daily_leads_sales_bound: carrinho abandonado de BuyGoods/JVZoo
-- estava caindo em rede DigiStore24 e produto null. A função foi escrita
-- quando só a venda DS24 ia pra SalesBound, e lia produto/rede só da venda
-- (event_id). Carrinho tem abandoned_cart_id, não event_id.
--
-- Agora: rede/produto = venda, senão carrinho; sem vínculo, a rede é a coluna
-- network da fila. O checkout_code só é usado pra DigiStore24.
--
-- Recalcula só os dias que ainda estão inteiros na fila. De 03 a 07/12 a fila
-- já foi limpa: os carrinhos desses dias continuam em DigiStore24/sem produto.

begin;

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
      coalesce(e.network_id, ac.network_id, n.id) as network_id,
      coalesce(e.product_id, ac.product_id, (
        select c.product_id
        from public.checkouts c
        where q.network = 'DigiStore24'
          and c.network_id = v_ds24
          and c.checkout_code = q.product_id
          and c.product_id is not null
        limit 1
      )) as product_id,
      bool_or(q.status = 'sent') as ok,
      bool_and(q.status in ('sent', 'failed', 'skipped')) as done,
      bool_or(q.status = 'failed') as any_failed
    from public.sales_bound_lead_queue q
    left join public.events e on e.id = q.event_id
    left join public.abandoned_carts ac on ac.id = q.abandoned_cart_id
    left join public.networks n on n.name = q.network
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

-- Recálculo. Zera os carrinhos antes: o upsert não apaga, e a linha antiga
-- (DigiStore24, produto null) ficaria somando em dobro. Zera em vez de apagar
-- porque o sync pro TIGER-FINANCE não propaga delete.
do $$
declare
  v_today date := (now() at time zone 'America/Sao_Paulo')::date;
  v_start date := case
    when now() < timestamptz '2026-12-16 03:00+00' then date '2026-12-08'
    -- depois disso: 1º dia inteiro que sobrou (sent fica 7 dias)
    else greatest(date '2026-12-09',
                  (now() at time zone 'America/Sao_Paulo')::date - 6)
  end;
begin
  update public.snapshot_daily_leads_sales_bound
     set qty_abandon_success = 0, qty_abandon_error = 0, updated_at = now()
   where snapshot_date >= v_start;

  perform public.update_daily_leads_sales_bound_snapshot(d::date)
  from generate_series(v_start, v_today, interval '1 day') d;
end $$;

commit;

-- Conferência (BullSodaRise: carrinhos em 14 e 15/12, BuyGoods e JVZoo):
-- select s.snapshot_date, n.name rede, s.qty_neworder_success venda,
--        s.qty_abandon_success carrinho, s.qty_abandon_error carrinho_erro
-- from public.snapshot_daily_leads_sales_bound s
-- left join public.networks n on n.id = s.network_id
-- where s.product_id = '5aa61da2-588b-4e18-b741-e44adadf178e'
-- order by 1 desc, 2;
