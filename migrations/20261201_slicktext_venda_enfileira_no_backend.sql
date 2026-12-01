-- Rode isso no SQL editor do Supabase (ou via psql) do projeto do dashboard,
-- DEPOIS do deploy da API e do worker com o EventProcessor que enfileira a
-- venda do SMS (_enqueue_slicktext_order).
--
-- 1. save_event_transaction passa a devolver "inserted" (true = venda nova,
--    false = caiu no upsert). O backend só enfileira o SMS quando é insert,
--    igual ao trigger AFTER INSERT. Sem isso, reprocessar uma venda depois da
--    limpeza da fila (3 dias) mandaria o SMS de novo. Fora o "inserted", a
--    função é a mesma que estava no banco em 01/12.
-- 2. Remove os triggers do SMS.
--
-- A venda do SMS passa a entrar na slicktext_sync_queue pelo backend, igual
-- ao abandono, à AWeber e à Nuyu. Primeiro passo pra centralizar no Python
-- toda decisão de quem entra nas filas de lead (roteamento por canal).
--
-- Mesmo critério de antes, agora em EventProcessor._is_slicktext_order:
-- neworder, is_upsell = false, is_test false/null. A checagem de lista
-- (approved_list_id em slicktext_product_lists) também foi pro backend.
--
-- Durante o deploy, trigger e backend enfileiram juntos: o unique parcial
-- (event_id where list_id is null) segura a duplicata e o backend trata o
-- conflito como "já enfileirado". Por isso o código sobe antes.
--
-- Definição antiga, pra voltar atrás se precisar:
--
--   CREATE OR REPLACE FUNCTION public.enqueue_slicktext_approved_order()
--    RETURNS trigger LANGUAGE plpgsql AS $function$
--   BEGIN
--       IF NEW.action_type = 'neworder'
--          AND NEW.is_upsell = false
--          AND (NEW.is_test = false OR NEW.is_test IS NULL) THEN
--           INSERT INTO public.slicktext_sync_queue (event_id)
--           VALUES (NEW.id)
--           ON CONFLICT (event_id) WHERE list_id IS NULL DO NOTHING;
--       END IF;
--       RETURN NEW;
--   END;
--   $function$;
--
--   CREATE TRIGGER trg_enqueue_slicktext AFTER INSERT ON public.events
--     FOR EACH ROW EXECUTE FUNCTION enqueue_slicktext_approved_order();
--
-- O trigger trg_slicktext_queue_only_mapped_products (slicktext_sync_queue)
-- se recria com o trecho 1 de 20261123_slicktext_so_listas_da_tabela.sql.

begin;

-- 1. RPC ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION public.save_event_transaction(event_data jsonb, status_data jsonb DEFAULT NULL::jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path TO 'public'
AS $function$
DECLARE
    v_event_id uuid;
    v_inserted boolean;
    v_result jsonb;
    v_action_type text;
    v_affiliate_id uuid;
BEGIN
    v_action_type := event_data->>'action_type';
    v_affiliate_id := (event_data->>'affiliate_id')::uuid;

    -- 1. Upsert do Evento (Tabela events)
    INSERT INTO events (
        network_id, order_id, action_type, account_id, event_date, event_time,
        sale_total, product_price, aff_commission, tax_amount,
        merchant_commission, merchant_commission_rate, shipping_cost,
        customer_name, customer_email, customer_phone,
        currency, payment_method, payment_cardtype,
        click_id, sub_tiger_2, sub_tiger_3, sub_tiger_4, sub_tiger_5,
        is_upsell, is_test, affiliate_id, checkout_id, product_id,
        funnel_stage, funnel_number, lang, sale_url, order_details, shipping_details, payload
    )
    VALUES (
        (event_data->>'network_id')::uuid, event_data->>'order_id', v_action_type,
        event_data->>'account_id', (event_data->>'event_date')::date, (event_data->>'event_time')::time,
        (event_data->>'sale_total')::numeric, (event_data->>'product_price')::numeric, (event_data->>'aff_commission')::numeric,
        (event_data->>'tax_amount')::numeric, (event_data->>'merchant_commission')::numeric, (event_data->>'merchant_commission_rate')::numeric,
        (event_data->>'shipping_cost')::numeric, event_data->>'customer_name', event_data->>'customer_email', event_data->>'customer_phone',
        event_data->>'currency', event_data->>'payment_method', event_data->>'payment_cardtype',
        event_data->>'click_id', event_data->>'sub_tiger_2', event_data->>'sub_tiger_3', event_data->>'sub_tiger_4', event_data->>'sub_tiger_5',
        (event_data->>'is_upsell')::boolean, (event_data->>'is_test')::boolean, v_affiliate_id,
        (event_data->>'checkout_id')::uuid, (event_data->>'product_id')::uuid,
        event_data->>'funnel_stage', (event_data->>'funnel_number')::int,
        event_data->>'lang', event_data->>'sale_url', CAST(event_data->'order_details' AS jsonb),
        CAST(event_data->'shipping_details' AS jsonb), CAST(event_data->'payload' AS jsonb)
    )
    ON CONFLICT ON CONSTRAINT unique_event_granular
    DO UPDATE SET
        updated_at = NOW(),
        payload = EXCLUDED.payload,
        affiliate_id = EXCLUDED.affiliate_id,
        product_id = EXCLUDED.product_id,
        checkout_id = EXCLUDED.checkout_id
    -- xmax = 0: a linha foi inserida agora (no DO UPDATE vem o xid do update)
    RETURNING id, (xmax = 0) INTO v_event_id, v_inserted;

    -- Se for venda ('neworder' ou 'sale') e não for teste, tenta reativar o afiliado
    IF v_action_type IN ('neworder', 'SALE', 'sale') AND (event_data->>'is_test')::boolean IS FALSE THEN
        UPDATE affiliates
        SET status = 'active', updated_at = NOW()
        WHERE id = v_affiliate_id
          AND status = 'inactive';
    END IF;

    -- 2. Upsert do Sales Status (Tabela sales_status)
    IF status_data IS NOT NULL THEN
        INSERT INTO sales_status (
            event_id, order_id, affiliate_id, product_id, network_id,
            status_type, status_reason, status_date, status_time, amount_affected
        )
        VALUES (
            v_event_id,
            status_data->>'order_id',
            (status_data->>'affiliate_id')::uuid,
            (status_data->>'product_id')::uuid,
            (status_data->>'network_id')::uuid,
            status_data->>'status_type',
            status_data->>'status_reason',
            (status_data->>'status_date')::date,
            (status_data->>'status_time')::time,
            (status_data->>'amount_affected')::numeric
        )
        ON CONFLICT ON CONSTRAINT unique_granular_status
        DO UPDATE SET
            updated_at = NOW(),
            event_id = EXCLUDED.event_id,
            status_reason = EXCLUDED.status_reason,
            affiliate_id = EXCLUDED.affiliate_id,
            product_id = EXCLUDED.product_id;
    END IF;

    -- 3. Retorno
    v_result := jsonb_build_object('id', v_event_id, 'inserted', v_inserted);
    RETURN v_result;
END;
$function$;

-- 2. Triggers do SMS ---------------------------------------------------------------

drop trigger if exists trg_enqueue_slicktext on public.events;
drop function if exists public.enqueue_slicktext_approved_order();

drop trigger if exists trg_slicktext_queue_only_mapped_products on public.slicktext_sync_queue;
drop function if exists public.slicktext_queue_only_mapped_products();

commit;

notify pgrst, 'reload schema';

-- Conferência:
-- Logs da API: "Venda enfileirada pro SlickText" só em venda nova, nunca
-- em reprocessamento.
--
-- select tgname from pg_trigger
-- where tgrelid in ('public.events'::regclass, 'public.slicktext_sync_queue'::regclass)
--   and not tgisinternal;
-- -- events: só trg_events_link_sales_bound_lead, trigger_events_updated_at,
-- -- trigger_reactivate_affiliate; slicktext_sync_queue: nenhum da lista acima
--
-- Vendas da última hora enfileiradas (deve bater com as vendas front não-teste
-- de produtos com approved_list_id):
-- select count(*) from public.slicktext_sync_queue
-- where lead_type = 'neworder' and created_at > now() - interval '1 hour';
