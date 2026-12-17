-- Rodar no AffiliatePortal (SQL editor).
-- 17/12: a origem (affiliateDash) passou a aceitar products.type = 'serum' e o
-- GoldenSkinPro virou 'serum'; o CHECK do portal não tinha o valor e products
-- (e tudo que depende dele) parou de sincronizar com erro 23514.
begin;

alter table portal.products drop constraint products_type_check;

alter table portal.products add constraint products_type_check check (
    type is null
    or lower(type) = any (array[
        'capsula', 'gotas', 'digital', 'gummie', 'spray', 'creme', 'info',
        'capsula gelatinosa', 'serum'
    ])
);

commit;
