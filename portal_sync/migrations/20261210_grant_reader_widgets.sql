-- Rodar no affiliateDash (projeto eagomlcnhjpofqunbedf), SQL editor.
--
-- 10/12: o worker passa a copiar public.widgets para portal.widgets. Sem este
-- GRANT a leitura falha com 42501 (permission denied for table widgets).

grant select on public.widgets to portal_sync_reader;

-- Conferência: deve dar true.
select has_table_privilege('portal_sync_reader', 'public.widgets', 'SELECT')
    as pode_ler;
