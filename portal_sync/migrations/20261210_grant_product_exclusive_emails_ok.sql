-- Rodar no AffiliatePortal (projeto bkmzxjkjstfmsodekbhm), SQL editor.
--
-- Em 10/12 (~14:09 UTC) entrou no portal, fora deste repo, a coluna
-- portal.products.emails (jsonb) e o CHECK products_exclusive_emails_check,
-- que chama portal.product_exclusive_emails_ok(boolean, jsonb). Sem EXECUTE,
-- todo INSERT/UPDATE do worker em products falha com 42501 e trava products,
-- front urls, scripts, templates, assets e checkouts (mesmo caso do
-- emails_are_valid em 20261209_role_writer_portal.sql).

grant execute on function portal.product_exclusive_emails_ok(boolean, jsonb)
    to portal_sync_writer;

-- Conferência: deve dar true.
select has_function_privilege(
    'portal_sync_writer',
    'portal.product_exclusive_emails_ok(boolean, jsonb)',
    'EXECUTE'
) as pode_executar;
