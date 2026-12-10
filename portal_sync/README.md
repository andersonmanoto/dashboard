# portal_sync

Copia o catálogo do affiliateDash para o schema `portal` do AffiliatePortal e as
4 snapshots diárias de envio de lead (`snapshot_daily_leads_email`/`sms`/`nuyu`/
`sales_bound`) para o schema `brz` do TIGER-FINANCE, a cada
`SYNC_INTERVAL_SECONDS` (300). Spec completa: `WORKER-SINCRONIZACAO.md`.

## Rodar

```sh
# uma vez, no affiliateDash (SQL editor), depois do papel reader
migrations/20261209_portal_sync_log_affiliatedash.sql
migrations/20261210_role_reader_snapshot_leads.sql

# uma vez, no TIGER-FINANCE (SQL editor): tabelas em brz + papel leads_snapshot_sync
migrations/20261210_tiger_finance_snapshot_daily_leads.sql

# VPS: .env.portal-sync na raiz do repo (modelo em portal_sync/.env.portal-sync.example)
podman-compose build portal_sync && podman-compose up -d portal_sync

# local, um ciclo só
cd portal_sync && python -m portal_sync --once
```

`AFFILIATE_DASH_DATABASE_URL` precisa ser conexão direta ou pooler em modo
sessão (5432): o `pg_advisory_lock` (tomado na conexão de log) não funciona no
pooler em modo transação.

## Alerta de sync parado

Uma thread do worker (`portal_sync/watchdog.py`) posta no Slack
(`SLACK_ALERT_CHANNEL`, padrão `#monitor-sites`) quando passa
`SYNC_ALERT_AFTER_MINUTES` (15) sem ciclo ok (todas as entidades ok). É um
alerta por queda, com aviso quando volta. Também avisa quando um ciclo trava no
meio. Precisa de `SLACK_BOT_TOKEN` no `.env.portal-sync` (o mesmo bot do
`.env` da API); sem ele o alerta sai só no log. Não cobre o container parado
de vez nem um crash na subida.

## Log de sincronização

Fica no **affiliateDash**, schema `portal_sync` (fora da API, sem acesso de
anon/authenticated; até 09/12 ficava no schema `portal` do AffiliatePortal,
que tem muita gente com acesso). Retenção: `SYNC_LOG_RETENTION_DAYS`, padrão
30 dias.

- `portal_sync.sync_runs`: uma linha por entidade por ciclo (lidas, elegíveis,
  gravadas, apagadas, puladas, status, erro). `entity = 'cycle'` = o ciclo
  inteiro caiu (origem fora do ar etc.).
- `portal_sync.sync_run_items`: uma linha por registro que **mudou ou falhou**.
  Linha igual à origem não gera item.
- Views `portal_sync.sync_cycles` (resumo por ciclo) e `portal_sync.sync_log` (itens com
  o contexto do ciclo).

```sql
-- últimos ciclos
select * from portal_sync.sync_cycles order by started_at desc limit 20;

-- o que mudou/falhou no último ciclo
select entity, action, record_id, detail from portal_sync.sync_log
where cycle_id = (select cycle_id from portal_sync.sync_cycles order by started_at desc limit 1)
order by created_at;

-- problemas de cadastro na origem (FK ausente, e-mail inválido)
select distinct on (record_id, detail->>'reason') created_at, entity, record_id, detail
from portal_sync.sync_log where action = 'skipped'
order by record_id, detail->>'reason', created_at desc;

-- histórico de um produto/checkout/asset
select created_at, entity, action, detail from portal_sync.sync_log
where record_id = '<uuid>' order by created_at desc;
```

Ações: `inserted`, `updated` (`detail.changes` com de/para), `restored`,
`soft_deleted` (`not_eligible` | `removed_from_source`), `deleted` (checkout:
`not_winner` | `not_candidate` | `left_source_filter`), `skipped`
(`fk_missing` | `invalid_email` | `portal_newer`), `access_added`,
`access_removed`, `access_linked`, `access_unlinked`, `email_conflict`.
E-mails aparecem mascarados (`v***@dominio.com`).

`synced_at` só muda quando a linha é de fato escrita; a última leitura com
sucesso de cada entidade está em `portal_sync.sync_state.last_success_at`.

## Pendências

- Dois afiliados com o mesmo e-mail: Douglas vai ver com o Rafael. Hoje usa o
  menor id (`rules.AffiliateResolver`) e registra `email_conflict`.
- Duplicata viva em `script_network_pages` / `product_html_templates`: a origem
  já impede (Douglas, 09/12). Se aparecer, a unique do portal derruba a entidade
  e o erro fica em `sync_runs`.
