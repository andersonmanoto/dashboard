# Worker de sincronização

Serviço Python que copia o catálogo do **affiliateDash** para o schema `portal` do **AffiliatePortal**. Roda a cada **5 minutos**. Não atende request do site. Não grava de volta na origem.

Afiliados e afiliações ficam de fora desta primeira entrega. As tabelas `portal.affiliates` e `portal.affiliations` já existem e permanecem vazias até o outro banco ter um contrato estável.

## Fronteira

| Papel | Projeto | O que o worker faz |
|---|---|---|
| Origem do catálogo | affiliateDash | `SELECT` nas tabelas listadas abaixo |
| Destino | AffiliatePortal, schema `portal` | upsert e, no checkout, replace |
| Destino das snapshots de lead | TIGER-FINANCE, schema `brz` | upsert |
| Fora | `affiliate_groups`, `affiliates`, eventos, demais snapshots, `internal_aff_ids`, imposto, dono, tráfego | não lê |

Credencial de leitura do affiliateDash e credencial de escrita do portal ficam só no ambiente do processo. Não entram no front, na anon key, nem em tabela.

O `id` de cada cópia é o UUID da origem. `source_updated_at` recebe o `updated_at` de lá. `synced_at` é o horário da cópia.

## Processo

Um processo contínuo, fora da Vercel. Um ciclo não começa se o anterior ainda está rodando (`pg_advisory_lock` no portal, ou o equivalente no scheduler com `max_instances=1`).

Intervalo fixo: **300 segundos**. Relógio do processo, não cron do banco de origem.

Volumes atuais cabem num ciclo inteiro: dezenas de nichos, redes e produtos, centenas de URLs, milhares de checkouts. A cada 5 minutos o worker relê o conjunto elegível de cada tabela e reconcilia. Cursor por `updated_at` pode entrar depois, nas tabelas que crescerem. Checkouts não usam cursor: a escolha do funil depende das linhas irmãs.

Ordem, por causa das foreign keys:

1. `niches`
2. `networks`
3. `products`
4. `product_front_urls`, `product_network_scripts`, `product_html_templates`, `widgets`, `assets`
5. `product_access` e `asset_access`, no mesmo passo do produto e do asset
6. `checkouts`
7. snapshots de lead, no TIGER-FINANCE (sem dependência: transação e conexão próprias)

Cada entidade abre a própria transação no portal. Falha numa entidade grava o erro, não avança o estado dessa entidade e segue para a próxima que não dependa dela. Nichos com falha interrompem produtos e o que aponta para produto. O ciclo seguinte, 5 minutos depois, tenta de novo.

## Tabelas de controle

Ainda não existem. Criar no schema `portal` junto com o worker. Sem policy de `SELECT` para `anon` nem `authenticated`. Escrita só pela role do worker.

`portal.sync_runs`

- `id`, `source` (`affiliate_dash` ou, no futuro, `affiliates`), `entity`, `started_at`, `finished_at`
- `rows_read`, `rows_upserted`, `rows_deleted`
- `status` (`running`, `ok`, `error`), `error`

`portal.sync_state`

- chave `(source, entity)`, `cursor`, `last_success_at`
- na primeira versão o cursor pode ficar nulo: o ciclo é completo
- reservado para o incremental posterior e para a fonte de afiliados

## Catálogo

Upsert por `id`. Se a linha do portal já tem `source_updated_at` maior que a da origem, a atualização é ignorada.

Linha que deixou de ser elegível ganha `deleted_at`. Não apagar a linha: um delete em cascata derruba script, HTML e checkout. Checkout é a exceção e está na seção seguinte.

### `niches` → `portal.niches`

`id`, `name`, `niche_code`.

### `networks` → `portal.networks`

`id`, `name`, `branding`, `affiliate_parameter`, `affiliate_parameter_type`.

`tax` e `last_user_update` não são copiados. `affiliate_parameter` é o nome do parâmetro do link (`aff_id`, `aff`, `aid`).

### `products` → `portal.products`

`id`, `niche_id`, `name`, `type`, `mockup`, `label`, `allow_catalog`, `top_offer_catalog`, `exclusive`, `assets`.

`assets` (desde 10/12) é o link do Drive com os mockups do produto, texto copiado como está.

A origem passa a ter `exclusive` (boolean) e `emails` (json, array de e-mails). Cada endereço vai para `portal.product_access`. Desde 10/12 a lista também vai para `portal.products.emails` (jsonb, pedido do Douglas): a mesma lista limpa do acesso (minúsculas, sem repetição, sem item vazio ou sem `@`) quando `exclusive` é true, `null` quando é false, como exige o check `products_exclusive_emails_check`. Produto exclusivo sem nenhum e-mail válido não é gravado (fica como estava no portal, com o acesso intacto) e entra no log como `skipped`, `exclusive_without_valid_emails`. No log de alterações os e-mails aparecem mascarados.

`active` é recalculado em todo ciclo, no insert e no update:

- `allow_catalog` e `exclusive` ambos false → o produto entra no portal com `active = false`
- qualquer uma das duas true → `active = true`

Produto inativo continua na tabela. Quando uma flag ligar de novo, o próximo ciclo reativa.

`destination` acompanha `exclusive`: `affiliate` se exclusive, senão `all`.

`niche_id` que não exista em `portal.niches` faz a linha falhar. Sincronizar nichos antes.

### `products_urls` → `portal.product_front_urls`

Elegível: `lower(type)` em `dtc`, `tsl`, `vsl`.

`id`, `product_id`, `network_id`, `type`, `url`, `allow_catalog`.

Várias VSL do mesmo produto e rede são válidas. Não há unique nessa combinação. URL em branco não entra.

Isto é a página de frente. Não substitui `portal.checkouts`.

### `script_network_pages` → `portal.product_network_scripts`

`id`, `product_id`, `network_id`, `page_tag`, `script`.

`page_tag` é `head`, `footer` ou `body`. Uma linha viva por produto, rede e posição (`deleted_at` nulo).

### `product_html_templates` → `portal.product_html_templates`

`id`, `product_id`, `code`, `url`, `preview_link`, `status`, `allow_catalog`.

Uma linha viva por produto e `lower(code)`.

### `widgets` → `portal.widgets`

Tabela inteira, sem filtro (desde 10/12). `id`, `product_id`, `network_id`, `widget_name`, `script_widget`. A origem garante uma linha por produto e rede e `widget_name` único; o portal não repete esses uniques (ver `migrations/20261210_portal_widgets.sql`).

### `assets` → `portal.assets`

Elegível: `lower(destination)` em `all` ou `affiliate`. Destino `internal` não entra e, se já estava no portal, recebe `deleted_at`.

`id`, `type`, `destination`, `niche_id`, `product_id`, `mechanism`, `name`, `drive_url`.

`type` é `ads` ou `vsl`. O ciclo grava o acesso em `portal.asset_access` no mesmo passo.

Desde 11/12 `portal.assets.affiliate_emails` (jsonb) espelha a origem: com `destination = affiliate`, recebe a mesma lista limpa do acesso (minúsculas, sem repetição, sem item vazio ou sem `@`), ou `null` se não sobrar e-mail. Com `destination = all`, fica `null`. A RLS usa `asset_access`, não esta coluna. No log de alterações os e-mails aparecem mascarados.

## Snapshots de lead

Desde 10/12. As 4 snapshots diárias de envio de lead vão para o **TIGER-FINANCE** (projeto `gfzpnlznqabhzcdaoxzt`), schema `brz`, com o mesmo nome: `snapshot_daily_leads_email` (AWeber), `snapshot_daily_leads_sms` (SlickText), `snapshot_daily_leads_nuyu` e `snapshot_daily_leads_sales_bound`. Não vão para o portal.

- copia `id`, `snapshot_date`, `platform`, `qty_neworder_success`, `qty_neworder_error`, `qty_abandon_success`, `qty_abandon_error`, `product_id`, `network_id`
- mais `product_name` e `network_name`, lidos de `products`/`networks` do affiliateDash na hora da cópia (no TIGER-FINANCE não há essas tabelas; os UUIDs vão sem FK). Nome alterado na origem atualiza a linha no ciclo seguinte
- todas as linhas, sem filtro; produto e rede nulos são válidos
- upsert e soft delete como no catálogo. A origem só faz UPSERT (pg_cron a cada 15 min, hoje e ontem), então `deleted_at` só aparece depois de uma limpeza manual lá
- conexão própria (`LEADS_SNAPSHOT_DATABASE_URL`, papel `leads_snapshot_sync`), aberta no passo das snapshots. TIGER-FINANCE fora do ar derruba só essas 4 entidades (o ciclo fica com erro e conta para o alerta); o catálogo segue normal. Variável vazia = as 4 nem rodam
- tabelas e papel: `migrations/20261210_tiger_finance_snapshot_daily_leads.sql`

## Checkouts

Destino: `portal.checkouts`. A etapa na origem chama-se `funnel_stage`.

Uma linha da origem entra no conjunto candidato quando:

- `lower(funnel_stage) = 'purchase'`
- `allow_aff_link is true`
- `lower(status) = 'active'`
- `product_id` e `network_id` não são nulos
- `lower(ticket)` é `high` ou `low`
- `funnel_number > 0`

Agrupar por `(product_id, network_id, lower(ticket))`. O funil vencedor é o `max(funnel_number)` **daquele ticket**. High e low não competem. High no funil 2 e low no funil 9 produzem os dois conjuntos. Dentro do funil vencedor entram todas as quantidades e idiomas.

Para cada grupo:

1. Apagar em `portal.checkouts` as linhas daquele produto, rede e ticket cujo `id` não está no conjunto vencedor.
2. Fazer upsert das vencedoras: `id`, `product_id`, `network_id`, `ticket`, `funnel_number`, `funnel_stage`, `quantity`, `language`, `url`, `checkout_code`, `source_updated_at`.

Grupo que sumiu da origem (o Purchase perdeu `allow_aff_link`, foi inativado, ou o produto/rede deixou de ter candidato) apaga as linhas daquele trio no portal. Esta tabela não usa `deleted_at`.

Não dá para decidir o vencedor olhando só a linha com `updated_at` novo. Um funil 3 não atualiza a data do funil 2. Por isso o ciclo relê os candidatos e substitui o conjunto.

## Acesso de produto e de asset

As duas tabelas têm a mesma forma: uma linha por e-mail, mais `affiliate_id` opcional com FK para `portal.affiliates`. O e-mail sempre entra. O `affiliate_id` só entra quando esse e-mail já está em `portal.affiliates.emails`. Sem correspondência, a coluna fica `null`. Dois e-mails geram duas linhas, cada uma com a sua busca.

A cada ciclo o worker refaz essa busca, inclusive em linha que já existia. Quando o afiliado passar a existir, o próximo ciclo preenche o `affiliate_id` sem esperar o json da origem mudar. Dois afiliados com o mesmo e-mail: o worker grava um, registra o conflito no log e não escolhe no escuro uma segunda vez no mesmo ciclo.

`portal.product_access` — quando `exclusive` é true, um e-mail de `products.emails` por linha. Exclusive false apaga as linhas daquele produto. E-mail vazio ou sem `@` é ignorado e entra no log.

`portal.asset_access` — substitui o conjunto daquele asset:

- `destination = all`: uma linha com e-mail `*`. Não é endereço de pessoa, então `affiliate_id` fica `null`. Vale para todo afiliado logado
- `destination = affiliate`: uma linha por endereço em `affiliate_emails`, com a mesma regra de correspondência, e a linha `*` sai
- `destination = internal`: o asset recebe `deleted_at` e as linhas de acesso são apagadas

O afiliado logado vê a própria linha pelo e-mail da sessão ou pelo `affiliate_id` ligado ao profile. A policy não devolve os e-mails dos outros.

## O que o ciclo não escreve

- `portal.affiliates.profile_id`
- qualquer tabela `public` do ranking
- qualquer tabela do affiliateDash

## Afiliados, segundo momento

O módulo existe no código como uma fonte desligada. Sem URL e sem adaptador concreto, o ciclo de 5 minutos não chama essa fonte e não toca nas tabelas abaixo.

Ainda não há padrão de colunas, nomes nem chave na origem. Não inventar mapeamento. Quando o contrato existir, o adaptador implementa duas leituras e devolve o formato do portal:

`portal.affiliates`, já criada:

- grava `id`, `name`, `emails`, `active`, `source_updated_at`, `synced_at`, `deleted_at`
- não grava `profile_id`
- `id` estável da origem, para o login deste portal não se soltar num resync
- `emails` é `text[]`; item vazio ou sem `@` quebra o check `portal.emails_are_valid`

`portal.affiliations`, já criada:

- grava `id`, `product_id`, `network_id`, `affiliate_id`, `aff_id`, `active`, `source_updated_at`, `synced_at`, `deleted_at`
- `product_id` e `network_id` precisam já existir no catálogo deste portal
- unique viva em `(product_id, network_id, affiliate_id)`

Contrato mínimo que o outro banco precisa ter antes de ligar o adaptador, seja qual for o nome das tabelas de lá:

- identificador estável da pessoa e da afiliação
- e-mail da pessoa
- `aff_id` por produto e por rede
- sinal de ativo
- `updated_at` que avance em cadastro, edição e inativação

`affiliate_groups` e `affiliates` do affiliateDash não são essa origem.

`portal.product_access` e `portal.asset_access` não esperam essa fonte para existir. O e-mail já é gravado pelo catálogo. Quando `portal.affiliates` passar a ter esse e-mail, o ciclo preenche `affiliate_id`. O módulo novo não reescreve a lista de e-mails a partir do outro banco.

## Ambiente

```text
SYNC_INTERVAL_SECONDS=300
AFFILIATE_DASH_DATABASE_URL=
PORTAL_DATABASE_URL=
LEADS_SNAPSHOT_DATABASE_URL=
AFFILIATE_SOURCE_DATABASE_URL=
```

`AFFILIATE_SOURCE_DATABASE_URL` vazio mantém o módulo de afiliados desligado. A URL do affiliateDash aponta para um papel com `SELECT` apenas em `niches`, `networks`, `products`, `products_urls`, `script_network_pages`, `product_html_templates`, `widgets`, `assets`, `checkouts` e nas 4 `snapshot_daily_leads_*`.

Log de cada entidade: lidas, gravadas, apagadas, duração, erro. Não logar URL de conexão, service role, nem lista de e-mail.

## Fora deste worker

- tela do portal
- geração do link de afiliado (isso lê `portal.checkouts` ou a frente, mais `affiliations`, em outro código)
- webhook de venda e ranking em `public`
- trigger, FDW ou dblink entre os projetos
