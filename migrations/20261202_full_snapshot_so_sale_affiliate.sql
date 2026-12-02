-- Rode isso no SQL editor do Supabase (ou via psql) do projeto do dashboard.
--
-- O "Dashboard" (telas com os dados compilados nas snapshots) foi
-- descontinuado. A update_full_snapshot passa a popular só as 3 snapshots
-- que ainda são usadas:
--
--   snapshot_daily_sale              <- update_daily_sale_snapshot
--   snapshot_daily_affiliate         <- update_daily_affiliate_snapshot
--   snapshot_daily_affiliate_product <- update_daily_affiliate_product_snapshot
--
-- Os crons full_snapshot_realtime (*/30, hoje) e full_snapshot_closing
-- (3h/6h/12h, ontem) continuam chamando update_full_snapshot, sem mudança.
--
-- As outras 15 funções e tabelas NÃO são apagadas: só deixam de ser
-- atualizadas (os dados param no último dia calculado). Limpeza, se quiser,
-- fica pra outra migration.
--
-- Fora deste escopo (crons próprios, seguem iguais): snapshots de lead
-- (update-snapshot-daily-leads), cs-agent, cancellation-reason e RedTrack.

create or replace function public.update_full_snapshot(target_date date)
returns void
language plpgsql
security definer
set search_path to 'public', 'pg_temp'
as $function$
begin
    -- 1. Snapshot geral (visão macro)
    perform public.update_daily_sale_snapshot(target_date);

    -- 2. Afiliado e afiliado + produto
    perform public.update_daily_affiliate_snapshot(target_date);
    perform public.update_daily_affiliate_product_snapshot(target_date);

    -- Desligadas em 02/12/2026 (dashboard descontinuado):
    --   update_daily_network_snapshot, update_daily_product_snapshot,
    --   update_daily_product_network_snapshot,
    --   update_daily_affiliate_network_snapshot,
    --   update_daily_affiliate_product_network_snapshot,
    --   update_daily_internal_product_network_snapshot,
    --   update_daily_affiliate_product_funnel_network_snapshot,
    --   update_daily_funnel_snapshot, update_daily_helpgrid_snapshot,
    --   update_daily_helpgrid_product_network_snapshot,
    --   update_daily_email_product_network_snapshot,
    --   update_daily_sms_product_network_snapshot,
    --   update_daily_quantity_snapshot,
    --   update_daily_affiliate_quantity_snapshot,
    --   update_daily_tiger_product_network_snapshot

    raise notice '3 snapshots atualizadas para a data %', target_date;
end;
$function$;

-- Partições mensais das snapshots de quantidade: as tabelas não recebem mais
-- dados, então os crons que criam a próxima partição (dia 28) saem.
-- As funções create_next_partition_* ficam, caso volte.
do $$
begin
  if exists (select 1 from cron.job
             where jobname = 'create-next-partition-snapshot-daily-quantity') then
    perform cron.unschedule('create-next-partition-snapshot-daily-quantity');
  end if;
  if exists (select 1 from cron.job
             where jobname = 'create-next-partition-snapshot-daily-affiliate-quantity') then
    perform cron.unschedule('create-next-partition-snapshot-daily-affiliate-quantity');
  end if;
end $$;

-- Conferência (updated_at das 3 deve andar a cada 30 min; as outras param):
-- select 'sale' t, max(updated_at) from public.snapshot_daily_sale
-- union all select 'affiliate', max(updated_at) from public.snapshot_daily_affiliate
-- union all select 'affiliate_product', max(updated_at) from public.snapshot_daily_affiliate_product
-- union all select 'product', max(updated_at) from public.snapshot_daily_product;
