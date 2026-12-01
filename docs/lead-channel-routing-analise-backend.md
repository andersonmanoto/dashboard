# Roteamento de leads por canal — análise do backend

Resposta do backend ao documento `lead-channel-routing-contrato-backend.md`.

**Resumo:** dá para implementar o roteamento de **Email**, **Nuyu** e **SMS-abandono** como está no contrato. **SMS-compra** e **SalesBound** entram por caminhos que o contrato não prevê e precisam de uma decisão (itens 1 e 2). O item 4 é obrigatório para o deploy não cortar as compras de todas as filas. O item 3 precisa da confirmação de vocês sobre upsell.

---

## O que já está ok

- O algoritmo está bem definido: NULL = "todos", pré-filtro por `lead_type`, especificidade (0..6), desempate `priority` → `created_at`, uma regra vencedora por canal e cache das regras.
- As dimensões já existem nos dados:
  - `checkouts.language` e `checkouts.ticket` (migration de 30/11, NOT NULL, padrões `'EN'` e `'high'`)
  - `checkouts.quantity`
  - `products.niche_id`
  - `events.lang`, `events.checkout_id`, `events.network_id`
- No abandono, o backend já busca o checkout pelo codename para achar o `product_id`. Preencher `abandoned_carts.checkout_id` sai junto, sem custo extra.
- Nuyu (compra e abandono), AWeber (compra e abandono) e SMS-abandono são enfileirados no mesmo lugar do backend. Isso dá um ponto único para o gate.
- `nuyu_lead_queue` e `sales_bound_lead_queue` já têm `event_id` e `abandoned_cart_id`, e a Nuyu já preenche os dois.

---

## Pontos que precisam de decisão

O contrato parte do princípio de que um único worker decide tudo. Hoje os leads entram nas filas por **quatro caminhos diferentes**:

| Canal / tipo | Como entra na fila hoje |
|---|---|
| Email (compra e abandono) | Backend (processamento do evento / rota de abandono) |
| Nuyu (compra e abandono) | Backend (idem) |
| SMS — abandono | Backend (idem) |
| **SMS — compra** | **Trigger no banco** (`trg_enqueue_slicktext` na tabela `events`) |
| **SalesBound — compra** | **Webhook separado** da DigiStore24, que grava o IPN cru |

### 1. SMS de compra é enfileirado por trigger no banco

As linhas `neworder` da `slicktext_sync_queue` são criadas pelo trigger `trg_enqueue_slicktext` em `events`. O backend em Python não participa dessa decisão.

Opções:
- **A (recomendada):** desligar o trigger e passar a enfileirar o SMS de compra no backend, junto com os outros canais. Assim só existe uma implementação do algoritmo.
- B: reimplementar o match em plpgsql dentro do trigger. Seriam duas implementações do mesmo algoritmo para manter iguais.

### 2. SalesBound não passa pelo processamento de eventos

A `sales_bound_lead_queue` é preenchida pelo webhook `/digistore24/salesbound`, que grava o corpo do IPN sem interpretar. O `event_id` é ligado depois por trigger, e o IPN pode chegar antes ou depois da venda. Na hora do insert, então, pode não existir contexto nenhum (checkout, potes, idioma).

Além disso, essa fila **só recebe DigiStore24 e só compra**. O seed de abandono "catch-all" para `salesbound` que o contrato propõe não tem efeito.

**Proposta:** aplicar o gate na hora do **envio** (cron que manda para a SalesBound), quando o `event_id` já está ligado. Se nenhuma regra casar, a linha é marcada como pulada (por exemplo `status = 'skipped'` e o motivo em `last_error`) e não é enviada. Se a linha ainda não tiver `event_id`, ela espera.

> Para o painel: na SalesBound vai existir linha na fila que **não foi enviada por regra**. O "Envio de Leads" precisa distinguir *pulado por regra* de *falhou*.

### 3. Cada canal tem hoje um critério próprio para compras

| Canal | Quais compras entram hoje |
|---|---|
| Nuyu | Toda `neworder`, **inclusive upsell** |
| Email (AWeber) | PagAmerican: toda venda nova. BuyGoods e DigiStore24: **só o front** (`funnel_stage = 'Purchase'`) |
| SMS | Critério do trigger no banco (só produtos com lista em `slicktext_product_lists`) |
| SalesBound | Todo IPN de venda da DigiStore24 |

Todos excluem evento de teste. O contrato diz "não teste / não upsell, conforme gates atuais", e isso tem duas leituras:

- **A (proposta do backend):** manter o critério atual de cada canal e aplicar o roteamento **além** dele (as duas condições precisam valer). Nada muda até alguém criar uma regra mais restritiva.
- B: unificar o critério (sem upsell em nenhum canal). **Consequência: a Nuyu para de receber upsell.**

Confirmar qual das duas.

### 4. Go-live: do jeito que está, o deploy corta todas as compras

O contrato manda semear só regras de `abandon` e diz que, **sem regra `neworder` ativa, a compra não entra no canal**. Se o roteamento for ligado assim, Email, SMS, Nuyu e SalesBound param de receber compras na hora.

Proposta:
- **Seed de go-live com duas regras catch-all por canal**: uma `abandon` e uma `neworder` (todas as dimensões NULL). O comportamento fica idêntico ao de hoje, e as regras finas entram depois pelo painel.
  - Exceção: SalesBound só recebe compra, então só leva a regra `neworder`.
- **Flag no backend** (`LEAD_ROUTING_ENABLED`): desligada, ou sem as tabelas criadas, o backend continua como hoje. Assim o deploy do código não depende da migration.

---

## Pontos menores

- **Migrations:** `channels`, `lead_channel_rules` e `abandoned_carts.checkout_id` ainda não existem. O contrato diz que o dash cria. Falta combinar quem escreve e quando roda. O backend pode escrever a do `abandoned_carts.checkout_id`, se preferirem.
- **Idioma:** `checkouts.language` usa `'EN'` (maiúsculo), e o formato de `events.lang` varia por rede. O match vai comparar **sem diferenciar maiúsculas de minúsculas**. Sugestão: o painel salvar `language` sempre em maiúsculo, no mesmo formato de `checkouts.language`.
- **Abandono DigiStore24 e potes:** o abandono da DigiStore traz o produto, não a oferta. Se o produto tiver vários checkouts (2, 3, 6 potes), não dá para saber qual foi. Nesse caso o abandono fica sem `checkout_id` e **regras com `quantity`, `ticket` ou `language` preenchidos não vão casar** com abandono DigiStore. Vale um aviso na UI.
- **`checkout_id` no abandono antigo:** carrinhos antigos ficam com `checkout_id` NULL e só casam com regras sem `quantity`, `ticket` e `language`, como o contrato já prevê. Backfill é opcional.
- **Duplicatas na Nuyu:** a `nuyu_lead_queue` tem índice em `event_id` e `abandoned_cart_id`, mas não **unique**. Se o mesmo lead for reprocessado, pode duplicar. Sugestão para a migration: unique parcial em `event_id` e em `abandoned_cart_id` (where not null).
- **Lista do Email e do SMS:** como no contrato, o roteamento só diz "este canal recebe". Se o produto não tiver lista em `aweber_product_lists` ou `slicktext_product_lists`, o lead continua não entrando. No painel, uma regra pode casar e mesmo assim não gerar linha na fila.

---

## Perguntas para o front / dash

1. **SMS-compra:** pode desligar o trigger `trg_enqueue_slicktext` e passar a enfileirar pelo backend (opção 1A)?
2. **SalesBound:** gate na hora do envio, com status `skipped` na fila (item 2), serve para o painel?
3. **Upsell:** manter o critério atual de cada canal, com a Nuyu continuando a receber upsell (3A), ou unificar (3B)?
4. **Seed de go-live:** concordam com `neworder` catch-all em todos os canais, além do `abandon`?
5. **Migrations:** quem escreve e em que ordem? O backend sobe primeiro com a flag desligada.
6. **Idioma:** o painel salva `language` em maiúsculo (`EN`, `ES`, ...)?
