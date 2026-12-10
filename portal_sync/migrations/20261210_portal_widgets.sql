-- Rodar no AffiliatePortal (projeto bkmzxjkjstfmsodekbhm), SQL editor.
-- Rodar ANTES do deploy do worker com a entidade widgets: sem a tabela, a
-- entidade falha a cada ciclo e o watchdog alerta.
--
-- Cópia de public.widgets do affiliateDash (tabela inteira, sem filtro), no
-- mesmo molde de portal.product_network_scripts: soft delete por deleted_at,
-- leitura para authenticated só de linha viva de produto visível.
--
-- Sem unique em (product_id, network_id) nem em widget_name: a origem já
-- garante as duas coisas, e um unique aqui pode travar o ciclo quando um
-- widget é apagado e recriado para o mesmo produto+rede (o upsert do novo
-- roda antes do soft delete do antigo).

create table portal.widgets (
    id                uuid primary key,
    product_id        uuid not null references portal.products (id) on delete cascade,
    network_id        uuid not null references portal.networks (id) on delete cascade,
    widget_name       text,
    script_widget     text,
    source_updated_at timestamptz,
    synced_at         timestamptz not null default now(),
    deleted_at        timestamptz
);

create index widgets_product_network_idx
    on portal.widgets (product_id, network_id) where deleted_at is null;

alter table portal.widgets enable row level security;

create policy widgets_select on portal.widgets
    for select to authenticated
    using (
        deleted_at is null
        and exists (select 1 from portal.products p where p.id = widgets.product_id)
    );

-- Mesmas permissões de portal.product_network_scripts.
revoke all on portal.widgets from anon;
grant select on portal.widgets to authenticated;
grant all on portal.widgets to service_role;
grant select, insert, update, delete on portal.widgets to portal_sync_writer;

-- Conferência: deve listar INSERT, SELECT, UPDATE, DELETE para o worker.
select grantee, string_agg(privilege_type, ', ' order by privilege_type) as privileges
from information_schema.role_table_grants
where table_schema = 'portal' and table_name = 'widgets'
group by grantee;
