# Contrato do backend — Roteamento de leads por canal

Documento para o worker que decide **em quais canais** um lead entra (Email, SMS, Nuyu, SaleBound, futuros), de forma **independente por canal**.

O painel (affiliateDash) será a fonte de configuração das regras. A **UI de CRUD fica fora desta entrega**; até ela existir, as linhas em `channels` / `lead_channel_rules` podem ser inseridas via SQL/service role. O contrato abaixo é a fonte de verdade do comportamento do worker.

Conexão: **service role** do projeto Supabase `eagomlcnhjpofqunbedf`. Nunca usar a anon key para ler regras ou escrever filas.

**Fora da v1:** percentual / quota diária (`weight_pct`, contadores). Se o lead casa com a regra do canal → enfileira (100%).

---

## O que o backend faz

Para cada lead elegível (compra `neworder` ou carrinho `abandon`, conforme o fluxo atual):

1. Montar o **contexto dimensional** do lead (ver seção “Contexto do lead”).
2. Carregar canais ativos + regras ativas (com cache curto — ver “Performance”).
3. **Para cada canal ativo**, avaliar as regras daquele canal de forma **independente**:
   - filtrar regras que **match** o contexto;
   - se nenhuma casa → **não** enfileira neste canal;
   - se uma ou mais casam → escolher a de **maior especificidade** e enfileirar na fila do canal.
4. Seguir o processamento já existente da fila (AWeber / SlickText / Nuyu / SaleBound).

O mesmo lead **pode** ir para 1..N canais na mesma passagem (modelo independente).

## O que o backend não faz

- Não decide UI, % de split, nem exclusividade entre canais.
- Não inventa regras: só lê `lead_channel_rules` (+ `channels.is_active`).
- Não substitui o mapeamento de listas (`aweber_product_lists`, `slicktext_product_lists`). Depois do “sim, este canal recebe”, o fan-out para lista/conta continua como hoje.
- Não trata input em lote SlickText (`slicktext_inputs` / `slicktext_input_queue`).
- Na v1, **não** aplica quota percentual.

---

## Tabelas (contrato de schema)

Estas tabelas serão criadas por migration no dash antes do go-live do roteamento. Até lá, o worker não deve assumir que já existem em produção.

### `channels`

Catálogo de canais. Seed mínimo esperado:

| slug | name | kind | queue_table (metadado) |
|------|------|------|------------------------|
| `email` | Email | `internal` | `aweber_lead_queue` |
| `sms` | SMS | `internal` | `slicktext_sync_queue` |
| `nuyu` | Nuyu | `partner` | `nuyu_lead_queue` |
| `salesbound` | SaleBound | `partner` | `sales_bound_lead_queue` |

| Coluna | Tipo | Uso |
|--------|------|-----|
| `id` | uuid PK | Referenciado por regras |
| `slug` | text UNIQUE | Identificador estável |
| `name` | text | Label |
| `kind` | text | `internal` \| `partner` |
| `queue_table` | text, null | Só documentação/ops |
| `is_active` | boolean | Canal desligado → worker ignora |
| `created_at`, `updated_at` | timestamptz | |

### `lead_channel_rules`

Uma linha = uma regra de recebimento de **um** canal + **um** `lead_type`.

| Coluna | Tipo | Semântica |
|--------|------|-----------|
| `id` | uuid PK | |
| `channel_id` | uuid FK → `channels` | Canal destino |
| `lead_type` | text NOT NULL | `neworder` \| `abandon` (vocabulário igual às filas). **Obrigatório** — regras de compra e de carrinho são linhas separadas |
| `network_id` | uuid FK → `networks`, **null** | Plataforma; **null = todas** |
| `niche_id` | uuid FK → `niches`, **null** | **null = todos** |
| `product_id` | uuid FK → `products`, **null** | **null = todos** |
| `quantity` | int, **null** | Potes (`checkouts.quantity`); **null = todos** |
| `ticket` | text, **null** | `checkouts.ticket`; **null = todos** |
| `language` | text, **null** | Preferir `events.lang` / checkout; **null = todos** |
| `priority` | int NOT NULL DEFAULT 0 | Desempate se empatar especificidade |
| `is_active` | boolean NOT NULL DEFAULT true | |
| `starts_at` | timestamptz, null | Opcional; null = já vigente |
| `ends_at` | timestamptz, null | Opcional; null = sem fim |
| `created_at`, `updated_at` | timestamptz | |

CHECK: `lead_type IN ('neworder', 'abandon')`.

**Convenção:** nas dimensões opcionais, valor preenchido = filtro concreto. **`NULL` = sem restrição (“Todos” na UI).** `lead_type` **não** usa NULL — sempre explícito.

**UNIQUE** sugerido (com `NULLS NOT DISTINCT`):

`(channel_id, lead_type, network_id, niche_id, product_id, quantity, ticket, language)`

#### Seed inicial (foco em neworder)

Por enquanto o detalhamento fino será em **neworder**. Para **abandon**, seed de catch-all por canal (resto NULL), para o carrinho continuar fluindo sem bloquear:

```sql
-- Um INSERT por canal ativo (email, sms, nuyu, salesbound)
INSERT INTO lead_channel_rules (channel_id, lead_type, network_id, niche_id, product_id, quantity, ticket, language)
VALUES ('<channel-uuid>', 'abandon', NULL, NULL, NULL, NULL, NULL, NULL);
```

Regras `neworder` entram depois (catch-all e/ou recortes), conforme a operação. Sem regra `neworder` ativa no canal → compras **não** enfileiram naquele canal.

### Alteração em `abandoned_carts`

Adicionar:

| Coluna | Tipo | Semântica |
|--------|------|-----------|
| `checkout_id` | uuid FK → `checkouts`, **null** | Checkout/oferta de origem do abandon; permite join para potes, ticket e idioma |

Quem grava o abandon (backend/ingest) deve preencher `checkout_id` sempre que conhecido. Linhas antigas podem ficar `NULL` até backfill.

### Contas (opcional na v1 do worker)

- `slicktext_accounts.channel_id` → canal `sms` (quando a migration existir). O worker de SMS já conhece a conta via mapeamento de listas; `channel_id` é organização, não muda o algoritmo de match.
- AWeber / Nuyu / SaleBound: sem tabela de accounts obrigatória para o match.

---

## Contexto do lead

Valores usados no match. Origem:

### Compra (`lead_type = 'neworder'`)

Fonte: `events` (+ joins).

| Dimensão | Origem |
|----------|--------|
| `lead_type` | `'neworder'` |
| `network_id` | `events.network_id` |
| `product_id` | `events.product_id` |
| `niche_id` | `products.niche_id` via `events.product_id` |
| `quantity` | `checkouts.quantity` via `events.checkout_id` (sem checkout → sem valor; só casa regras com `quantity IS NULL`) |
| `ticket` | `checkouts.ticket` (idem) |
| `language` | `events.lang`; se vazio/null, fallback `checkouts.language` |

Elegibilidade mínima (alinhar ao que já existe no SMS orgânico, salvo regra de canal mais restrita):

- `action_type = 'neworder'`
- não teste / não upsell, conforme gates atuais do produto

### Carrinho (`lead_type = 'abandon'`)

Fonte: `abandoned_carts` (+ `products` + **`checkouts` via `abandoned_carts.checkout_id`**).

| Dimensão | Origem |
|----------|--------|
| `lead_type` | `'abandon'` |
| `network_id` | `abandoned_carts.network_id` |
| `product_id` | `abandoned_carts.product_id` |
| `niche_id` | `products.niche_id` |
| `quantity` | `checkouts.quantity` via `abandoned_carts.checkout_id` |
| `ticket` | `checkouts.ticket` via `checkout_id` |
| `language` | `checkouts.language` via `checkout_id` |

Se `checkout_id` for NULL (legado / ingest incompleto): `quantity`, `ticket` e `language` ficam **sem valor** → só casam regras com esses três campos `NULL`.

---

## Algoritmo de match (por canal)

Pseudo:

```
para cada channel em channels where is_active:
  regras = lead_channel_rules
            where channel_id = channel.id
              and lead_type = contexto.lead_type   -- neworder e abandon não se misturam
              and is_active
              and (starts_at is null or starts_at <= now())
              and (ends_at is null or ends_at > now())

  candidatas = regras onde match(regra, contexto) == true

  se candidatas vazio:
    não enfileira neste canal
  senão:
    vencedora = max por (especificidade, priority, created_at)
    enfileira na fila do channel.slug
```

Pré-filtro por `lead_type` é obrigatório: regras `abandon` nunca candidatas de compra e vice-versa.

### `match(regra, contexto)`

Para **cada** dimensão opcional abaixo, a condição deve valer:

`regra.<dim> IS NULL OR regra.<dim> = contexto.<dim>`

Dimensões no match (além do pré-filtro `lead_type`): `network_id`, `niche_id`, `product_id`, `quantity`, `ticket`, `language`.

Se o contexto **não tem** valor na dimensão (ex. abandon sem `checkout_id`) e a regra tem valor preenchido → **não match**.

### Especificidade

`especificidade = número de colunas opcionais não-nulas` entre as 6 dimensões (`network_id` … `language`) (0..6).  
`lead_type` **não** entra na contagem (já é pré-filtro fixo).

Desempate entre candidatas:

1. maior `especificidade`
2. maior `priority`
3. mais recente `created_at` (ou `updated_at` — travar um; preferir `created_at`)

**Uma** regra vencedora por canal. Não somar regras do mesmo canal no mesmo lead.

### Regras irmãs

Ex.: no mesmo canal

- A: `niche_id=X`, `product_id=Y`, resto NULL  
- B: `niche_id=X`, `product_id=Z`, resto NULL  

Lead Y → só A; lead Z → só B; lead W → nenhuma (a menos que exista pai `product_id=NULL` ou catch-all). Irmãs não conflitam.

### Pai / filho

- Pai: `niche_id=X`, `product_id=NULL`  
- Filho: `niche_id=X`, `product_id=Y`  

Lead Y casa com ambos → **filho vence** (especificidade maior). Lead W (outro produto do nicho X) casa só com o pai.

---

## Enfileiramento por canal

Depois do “sim” do roteamento, usar o fluxo/fila já existente:

| `channels.slug` | Fila | Observação |
|-----------------|------|------------|
| `email` | `aweber_lead_queue` | Resolver `list_id` via `aweber_product_lists` como hoje |
| `sms` | `slicktext_sync_queue` | Seed / fan-out via `slicktext_product_lists` como hoje |
| `nuyu` | `nuyu_lead_queue` | Já tem `event_id` e `abandoned_cart_id` — preencher no insert |
| `salesbound` / `sales_bound` | `sales_bound_lead_queue` | Idem |

Se o canal aceitou o lead mas **não há** mapeamento de lista/produto (Email/SMS), manter o comportamento atual (skip / não criar linha útil) — o roteamento não cria lista.

### Filas parceiras (`nuyu_lead_queue`, `sales_bound_lead_queue`)

**Já existentes no banco** (não precisam de migration de criação neste contrato):

| Coluna | Uso no enqueue |
|--------|----------------|
| `event_id` | Preencher em compra (`neworder`); null em abandon |
| `abandoned_cart_id` | Preencher em carrinho (`abandon`); null em neworder |
| `payload` / `raw_body` | Manter como hoje |

O worker **deve** popular `event_id` / `abandoned_cart_id` em todo insert roteado. Sem isso o Envio de Leads e a idempotência ficam cegos.

Se ainda não houver coluna `lead_type` tipada nessas filas, derivar de qual FK está preenchida (`event_id` → `neworder`, `abandoned_cart_id` → `abandon`) ou alinhar com o dash numa migration futura — **não** bloquear o roteamento v1 por isso.

### Idempotência

Reprocessar o mesmo lead não deve gerar linhas duplicadas úteis na mesma fila. Respeitar uniques existentes (SlickText/AWeber/Nuyu/SaleBound) em `event_id` / `abandoned_cart_id` onde houver.

---

## Performance

Volume esperado: ~10 canais × ~20 regras ≈ **200 linhas**.

- Carregar `channels` + `lead_channel_rules` ativas **uma vez** por ciclo/batch (TTL curto, ex. 30–60s) ou invalidar por versão.
- Match **em memória** por lead; **não** fazer 1 query de regra por dimensão/lead.
- Não materializar combinações cartesianas no banco.

---

## Exemplos

### Seed: abandon catch-all (todos os canais)

```sql
INSERT INTO lead_channel_rules (channel_id, lead_type, network_id, niche_id, product_id, quantity, ticket, language)
VALUES ('<sms-channel-uuid>', 'abandon', NULL, NULL, NULL, NULL, NULL, NULL);
-- repetir para email, nuyu, salesbound
```

### Email: neworder só nicho X, produto Y, 3 potes

```sql
INSERT INTO lead_channel_rules (
  channel_id, lead_type, network_id, niche_id, product_id, quantity, ticket, language
) VALUES (
  '<email-channel-uuid>', 'neworder', NULL, '<niche-x>', '<product-y>', 3, NULL, NULL
);
```

### Nuyu irmãos neworder (dois produtos)

Duas linhas: `(lead_type=neworder, niche=X, product=Y, resto NULL)` e `(lead_type=neworder, niche=X, product=Z, resto NULL)`.

---

## Checklist de implementação (backend)

1. [ ] Confirmar migrations: `channels`, `lead_channel_rules`, `abandoned_carts.checkout_id`.
2. [ ] Seed dos 4 canais + **1 regra `abandon` catch-all por canal**.
3. [ ] Ingest de abandon preenche `checkout_id` quando conhecido; join em `checkouts` no contexto.
4. [ ] Montagem do contexto neworder / abandon (com potes/ticket/idioma no abandon via checkout).
5. [ ] Match: pré-filtro `lead_type` + especificidade nas 6 dimensões + desempate.
6. [ ] Gate de enqueue por canal antes (ou no lugar) do fan-out atual.
7. [ ] No enqueue Nuyu/SaleBound, **preencher** `event_id` / `abandoned_cart_id` (colunas já existem).
8. [ ] Cache de regras; logs sem PII (channel slug, rule id, event_id / abandoned_cart_id, motivo skip).
9. [ ] **Não** implementar % / quota na v1.

---

## Fora deste contrato (próximos passos no dash)

- UI CRUD de regras / alerta de sobreposição.
- Snapshot unificado `snapshot_daily_leads` e Envio de Leads por canal.
- Regras detalhadas de `neworder` (além do seed de abandon).
- Quota percentual diária.
