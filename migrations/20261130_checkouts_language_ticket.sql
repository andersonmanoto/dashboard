-- Rode isso no SQL editor do Supabase (ou via psql) do projeto do dashboard.
--
-- checkouts.language: idioma do checkout. Padrão 'EN'.
-- checkouts.ticket:   ticket do checkout. Padrão 'high'.
--
-- As 2.587 linhas existentes recebem o valor padrão no próprio
-- "add column ... default".

alter table public.checkouts
  add column if not exists language text,
  add column if not exists ticket text;

-- Explícito (e não só no "add column"), pra valer mesmo se alguma coluna
-- já tiver sido criada por fora do repo sem default/not null.
update public.checkouts set language = 'EN' where language is null;
update public.checkouts set ticket = 'high' where ticket is null;

alter table public.checkouts
  alter column language set default 'EN',
  alter column language set not null,
  alter column ticket set default 'high',
  alter column ticket set not null;

-- Conferência:
--   select column_name, data_type, column_default, is_nullable
--   from information_schema.columns
--   where table_schema = 'public' and table_name = 'checkouts'
--     and column_name in ('language', 'ticket');
