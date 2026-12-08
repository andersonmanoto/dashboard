-- Rode isso no SQL editor do Supabase (ou via psql) do projeto do dashboard,
-- ANTES do deploy do código que grava na helpgrid_lead_queue.
--
-- Carrinho abandonado da JVZoo pra HelpGrid (pedido de 08/12/2026).
--
-- A HelpGrid dá UMA URL (+ secret key) POR PRODUTO; o "?a=<n>" da URL é o que
-- muda entre eles. Por isso 1 conta = 1 produto, numa tabela só, no padrão da
-- slicktext_accounts (secret no Vault, status, RLS de admin, RPCs):
--
--   helpgrid_accounts    produto -> URL de abandono (e de venda, reservada)
--   helpgrid_lead_queue  fila; o cron do worker (cron_send_helpgrid_leads,
--                        todo minuto) faz o POST na URL gravada na linha
--
-- Formato do envio (testado em 08/12 com lead fictício na URL do BakingSlim):
-- o mesmo JSON do postback "Self-Managed Abandoned Cart" da JVZoo, sem
-- nenhuma secret -> 200 {"message":"OK"}. Payload incompleto também volta 200,
-- mas {"message":"Invalid data"}: o worker só considera enviado com "OK".
-- A secret key fica guardada (Vault) pra quando a HelpGrid exigir.
--
-- Escopo: SÓ abandono, SÓ JVZoo. lead_type 'neworder' e neworder_url existem
-- pra não precisar de migration se um dia usarem venda.
--
-- Produto sem linha active aqui (ou carrinho sem product_id, ou seja, checkout
-- JVZoo não cadastrado) não entra na fila. Isso não é erro.
--
-- Carga inicial: app/scripts/import_helpgrid_accounts.py (lê o CSV da
-- HelpGrid e chama create_helpgrid_account; a secret não passa pelo git).
--
-- Usa public.is_admin(), criada pela migration 001 da shipoffers (mesmo projeto).

-- 1. Contas --------------------------------------------------------------------

create table if not exists public.helpgrid_accounts (
  id uuid primary key default gen_random_uuid(),
  name text not null,
  account_code text not null unique,          -- o "?a=" da URL (ex.: 14288)
  product_id uuid not null unique
    references public.products(id) on delete cascade,
  abandon_url text not null,
  neworder_url text,                           -- reservado, não usado
  secret_id uuid,                              -- vault.secrets.id (secret key)
  status text not null default 'active',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint helpgrid_accounts_status_check check (status in ('active', 'inactive'))
);

comment on column public.helpgrid_accounts.status is 'active = recebe envio; inactive = desligada.';
comment on column public.helpgrid_accounts.secret_id is 'FK lógica para vault.secrets.id (secret key da HelpGrid) — nunca expor decifrada ao client.';

create or replace function public.set_helpgrid_accounts_updated_at()
returns trigger
language plpgsql
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

drop trigger if exists trg_helpgrid_accounts_updated_at on public.helpgrid_accounts;
create trigger trg_helpgrid_accounts_updated_at
  before update on public.helpgrid_accounts
  for each row
  execute function public.set_helpgrid_accounts_updated_at();

-- 2. Fila ----------------------------------------------------------------------

create table if not exists public.helpgrid_lead_queue (
  id uuid primary key default gen_random_uuid(),
  lead_type text not null default 'abandon',
  helpgrid_account_id uuid
    references public.helpgrid_accounts(id) on delete set null,
  url text not null,
  email text,
  payload jsonb not null,
  abandoned_cart_id uuid
    references public.abandoned_carts(id) on delete set null,
  event_id uuid
    references public.events(id) on delete set null,
  status text not null default 'pending',
  attempts integer not null default 0,
  last_error text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  sent_at timestamptz,
  constraint helpgrid_lead_queue_status_check
    check (status in ('pending', 'sent', 'failed')),
  constraint helpgrid_lead_queue_lead_type_check
    check (lead_type in ('abandon', 'neworder')),
  -- Um envio por carrinho (null não conflita)
  constraint helpgrid_lead_queue_cart_unique unique (abandoned_cart_id)
);

create index if not exists idx_helpgrid_lead_queue_status
  on public.helpgrid_lead_queue (status, created_at);

create index if not exists idx_helpgrid_lead_queue_event_id
  on public.helpgrid_lead_queue (event_id);

-- 3. RLS: front (admin) lê e edita; worker usa service_role ---------------------

alter table public.helpgrid_accounts enable row level security;
alter table public.helpgrid_lead_queue enable row level security;

drop policy if exists helpgrid_accounts_admin_select on public.helpgrid_accounts;
create policy helpgrid_accounts_admin_select on public.helpgrid_accounts
  for select to authenticated using (public.is_admin());

-- update pra status / nome / URL; conta nova só pelo RPC (precisa da secret)
drop policy if exists helpgrid_accounts_admin_update on public.helpgrid_accounts;
create policy helpgrid_accounts_admin_update on public.helpgrid_accounts
  for update to authenticated using (public.is_admin()) with check (public.is_admin());

drop policy if exists helpgrid_lead_queue_admin_select on public.helpgrid_lead_queue;
create policy helpgrid_lead_queue_admin_select on public.helpgrid_lead_queue
  for select to authenticated using (public.is_admin());

-- 4. RPC: criar conta (ou atualizar a do mesmo account_code) ---------------------

create or replace function public.create_helpgrid_account(
  p_name         text,
  p_account_code text,
  p_product_id   uuid,
  p_abandon_url  text,
  p_secret       text
)
returns uuid
language plpgsql security definer set search_path = ''
as $$
declare
  v_id     uuid;
  v_secret uuid;
begin
  if coalesce(auth.jwt() ->> 'role', '') <> 'service_role' and not public.is_admin() then
    raise exception 'permission denied' using errcode = '42501';
  end if;

  insert into public.helpgrid_accounts (name, account_code, product_id, abandon_url)
  values (p_name, p_account_code, p_product_id, btrim(p_abandon_url))
  on conflict (account_code) do update
    set name = excluded.name,
        product_id = excluded.product_id,
        abandon_url = excluded.abandon_url
  returning id, secret_id into v_id, v_secret;

  if coalesce(p_secret, '') <> '' then
    if v_secret is null then
      update public.helpgrid_accounts
         set secret_id = vault.create_secret(p_secret, 'helpgrid_' || v_id, 'HelpGrid secret key ' || p_name)
       where id = v_id;
    else
      perform vault.update_secret(v_secret, p_secret);
    end if;
  end if;

  return v_id;
end;
$$;

-- 5. RPC: trocar a secret --------------------------------------------------------

create or replace function public.update_helpgrid_account_secret(p_id uuid, p_secret text)
returns void
language plpgsql security definer set search_path = ''
as $$
declare
  v_name   text;
  v_secret uuid;
begin
  if coalesce(auth.jwt() ->> 'role', '') <> 'service_role' and not public.is_admin() then
    raise exception 'permission denied' using errcode = '42501';
  end if;

  select name, secret_id into v_name, v_secret from public.helpgrid_accounts where id = p_id;
  if not found then
    raise exception 'conta % não encontrada', p_id;
  end if;

  if v_secret is null then
    update public.helpgrid_accounts
       set secret_id = vault.create_secret(p_secret, 'helpgrid_' || p_id, 'HelpGrid secret key ' || v_name)
     where id = p_id;
  else
    perform vault.update_secret(v_secret, p_secret);
  end if;
end;
$$;

-- 6. RPC: credenciais decifradas das contas active — SOMENTE service_role --------
-- (o envio de hoje não usa a secret; fica pronta pra quando usar)

create or replace function public.get_helpgrid_credentials()
returns table (
  id           uuid,
  name         text,
  account_code text,
  product_id   uuid,
  abandon_url  text,
  secret       text
)
language sql security definer set search_path = ''
as $$
  select a.id, a.name, a.account_code, a.product_id, a.abandon_url, d.decrypted_secret
  from public.helpgrid_accounts a
  left join vault.decrypted_secrets d on d.id = a.secret_id
  where a.status = 'active'
  order by a.name;
$$;

revoke execute on function public.create_helpgrid_account(text, text, uuid, text, text) from public, anon;
revoke execute on function public.update_helpgrid_account_secret(uuid, text)            from public, anon;
revoke execute on function public.get_helpgrid_credentials()                            from public, anon, authenticated;

grant execute on function public.create_helpgrid_account(text, text, uuid, text, text) to authenticated, service_role;
grant execute on function public.update_helpgrid_account_secret(uuid, text)            to authenticated, service_role;
grant execute on function public.get_helpgrid_credentials()                            to service_role;

-- 7. Limpeza automática (mesma retenção das outras filas) -----------------------
--   - status='sent'   -> apaga depois de 7 dias
--   - status='failed' -> apaga depois de 30 dias
create extension if not exists pg_cron with schema extensions;

create or replace function public.cleanup_helpgrid_lead_queue()
returns void
language sql
as $$
  delete from public.helpgrid_lead_queue
  where (status = 'sent' and sent_at < now() - interval '7 days')
     or (status = 'failed' and updated_at < now() - interval '30 days');
$$;

do $$
begin
  if exists (select 1 from cron.job where jobname = 'cleanup-helpgrid-lead-queue') then
    perform cron.unschedule('cleanup-helpgrid-lead-queue');
  end if;
end $$;

select cron.schedule(
  'cleanup-helpgrid-lead-queue',
  '20 3 * * *', -- 03:20 UTC, todo dia
  $$ select public.cleanup_helpgrid_lead_queue(); $$
);

-- Conferência:
-- select a.name, a.account_code, a.status, a.secret_id is not null as tem_secret,
--        count(q.*) filter (where q.status = 'sent')    as sent,
--        count(q.*) filter (where q.status = 'pending') as pending,
--        count(q.*) filter (where q.status = 'failed')  as failed
-- from public.helpgrid_accounts a
-- left join public.helpgrid_lead_queue q on q.helpgrid_account_id = a.id
-- group by 1, 2, 3, 4 order by 1;
