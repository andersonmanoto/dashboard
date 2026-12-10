-- Rodar no affiliateDash (SQL editor), depois de 20261209_role_reader_affiliatedash.sql.
-- O worker passa a copiar as 4 snapshots diárias de envio de lead para o
-- TIGER-FINANCE, schema brz (portal_sync/migrations/20261210_tiger_finance_snapshot_daily_leads.sql).
-- Só SELECT; o papel segue com default_transaction_read_only = on.

grant select on
    public.snapshot_daily_leads_email,
    public.snapshot_daily_leads_sms,
    public.snapshot_daily_leads_nuyu,
    public.snapshot_daily_leads_sales_bound
to portal_sync_reader;

-- Conferência: deve listar só SELECT, agora em 12 tabelas.
select table_name, privilege_type
from information_schema.role_table_grants
where grantee = 'portal_sync_reader' and table_schema = 'public'
order by table_name;
