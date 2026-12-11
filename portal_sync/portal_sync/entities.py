"""Uma função por entidade do catálogo.

Cada função recebe o contexto do ciclo e um cursor do portal já dentro da
transação da entidade, e devolve Stats. Exceção = entidade com erro (a
transação é desfeita pelo chamador).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Sequence

import psycopg
from psycopg.types.json import Jsonb

from . import rules
from .access import sync_access
from .db import apply_upserts, existing_ids, fetch_all, soft_delete_missing

log = logging.getLogger(__name__)


@dataclass
class Stats:
    read: int = 0
    # Lidas que passaram no filtro de elegibilidade (antes da checagem de FK).
    eligible: int = 0
    upserted: int = 0
    deleted: int = 0
    # Linhas que falharam sozinhas (FK ausente no portal etc.): não derrubam
    # a entidade, mas ficam registradas em sync_runs.error.
    notes: list[str] = field(default_factory=list)
    # Itens de sync_run_items: o que mudou, o que foi apagado, o que falhou.
    items: list[dict] = field(default_factory=list)

    def add(self, record_id, action: str, **detail) -> None:
        self.items.append({"record_id": record_id, "action": action, "detail": detail})

    @property
    def skipped(self) -> int:
        return sum(1 for i in self.items if i["action"] == "skipped")


@dataclass
class Context:
    source: psycopg.Connection
    resolver_factory: Callable[[psycopg.Cursor], rules.AffiliateResolver]
    _resolver: rules.AffiliateResolver | None = None

    def resolver(self, cur: psycopg.Cursor) -> rules.AffiliateResolver:
        if self._resolver is None:
            self._resolver = self.resolver_factory(cur)
        return self._resolver


def _split_by_fk(
    rows: list[dict], checks: list[tuple[str, set]], stats: Stats, label: str
) -> tuple[list[dict], set]:
    """Separa linhas cujas FKs existem no portal; devolve (ok, ids_falhos).

    FK nula é aceita (coluna opcional). A linha que falha não é gravada e
    também não recebe deleted_at: fica como estava até a FK aparecer.
    """
    ok, failed = [], set()
    for row in rows:
        missing = {
            col: str(row[col])
            for col, ids in checks
            if row.get(col) is not None and row[col] not in ids
        }
        if missing:
            failed.add(row["id"])
            stats.add(row["id"], "skipped", reason="fk_missing", missing=missing)
        else:
            ok.append(row)
    if failed:
        note = f"{len(failed)} linha(s) de {label} sem FK no portal"
        stats.notes.append(note)
        log.warning(
            "%s: %s", note, ", ".join(str(i) for i in sorted(failed, key=str)[:20])
        )
    return ok, failed


def _record_writes(stats: Stats, items: list[dict]) -> None:
    stats.items.extend(items)
    stats.upserted += sum(1 for i in items if i["action"] != "skipped")


def _record_access(stats: Stats, items: list[dict]) -> None:
    stats.items.extend(items)
    stats.deleted += sum(1 for i in items if i["action"] == "access_removed")
    stats.upserted += sum(1 for i in items if i["action"] != "access_removed")


def _record_conflicts(ctx: Context, cur: psycopg.Cursor, stats: Stats) -> None:
    for conflict in ctx.resolver(cur).drain_conflicts():
        stats.items.append(
            {
                "entity": "affiliates",
                "record_id": None,
                "action": "email_conflict",
                "detail": conflict,
            }
        )


def _record_bad_emails(stats: Stats, record_id, bad: int, column: str) -> None:
    if bad:
        stats.add(
            record_id, "skipped", reason="invalid_email", column=column, count=bad
        )


def _simple(
    ctx: Context,
    cur: psycopg.Cursor,
    *,
    target: str,
    query: str,
    columns: list[str],
    eligible: Callable[[dict], bool] | None = None,
    transform: Callable[[dict], dict] | None = None,
    fk: Sequence[tuple[str, str]] = (),
    reject: Callable[[dict], str | None] | None = None,
) -> tuple[Stats, list[dict], set]:
    """Lê, filtra, checa FK, faz upsert e soft delete do que saiu."""
    stats = Stats()
    rows = fetch_all(ctx.source, query)
    stats.read = len(rows)
    source_ids = {r["id"] for r in rows}

    if eligible:
        rows = [r for r in rows if eligible(r)]
    stats.eligible = len(rows)
    if transform:
        rows = [transform(r) for r in rows]

    checks = [(col, existing_ids(cur, parent)) for col, parent in fk]
    rows, failed = _split_by_fk(rows, checks, stats, target)
    if reject:
        # Linha que quebraria um CHECK do destino: como a FK ausente, não é
        # gravada nem apagada (fica como estava) e não derruba a entidade.
        kept = []
        for row in rows:
            reason = reject(row)
            if reason:
                failed.add(row["id"])
                stats.add(row["id"], "skipped", reason=reason)
                stats.notes.append(f"{target} {row['id']} não gravado: {reason}")
                log.warning("%s %s não gravado: %s", target, row["id"], reason)
            else:
                kept.append(row)
        rows = kept

    _record_writes(stats, apply_upserts(cur, target, columns, rows))
    removed = soft_delete_missing(cur, target, {r["id"] for r in rows} | failed)
    stats.deleted = len(removed)
    for record_id in removed:
        reason = "not_eligible" if record_id in source_ids else "removed_from_source"
        stats.add(record_id, "soft_deleted", reason=reason)
    return stats, rows, failed


# --- entidades ----------------------------------------------------------------


def sync_niches(ctx: Context, cur: psycopg.Cursor) -> Stats:
    stats, _, _ = _simple(
        ctx,
        cur,
        target="niches",
        query="SELECT id, name, niche_code, updated_at AS source_updated_at "
        "FROM public.niches",
        columns=["id", "name", "niche_code"],
    )
    return stats


def sync_networks(ctx: Context, cur: psycopg.Cursor) -> Stats:
    stats, _, _ = _simple(
        ctx,
        cur,
        target="networks",
        query="SELECT id, name, branding, affiliate_parameter, "
        "affiliate_parameter_type, updated_at AS source_updated_at "
        "FROM public.networks",
        columns=[
            "id",
            "name",
            "branding",
            "affiliate_parameter",
            "affiliate_parameter_type",
        ],
    )
    return stats


def _product_transform(row: dict) -> dict:
    row = dict(row)
    row["active"] = rules.product_active(row["allow_catalog"], row["exclusive"])
    row["destination"] = rules.product_destination(row["exclusive"])
    # portal.products.emails (jsonb, desde 10/12): a mesma lista limpa que vai
    # para product_access se exclusive; null se não (CHECK
    # products_exclusive_emails_check). O valor cru fica para o acesso.
    row["emails_raw"] = row["emails"]
    emails, _ = rules.parse_email_list(row["emails"]) if row["exclusive"] else ([], 0)
    row["emails"] = Jsonb(emails) if emails else None
    return row


def _product_reject(row: dict) -> str | None:
    # O CHECK exige pelo menos 1 e-mail válido em produto exclusivo.
    if row["exclusive"] and row["emails"] is None:
        return "exclusive_without_valid_emails"
    return None


def sync_products(ctx: Context, cur: psycopg.Cursor) -> Stats:
    stats, rows, failed = _simple(
        ctx,
        cur,
        target="products",
        query="SELECT id, niche_id, name, type, mockup, label, allow_catalog, "
        "top_offer_catalog, coalesce(exclusive, false) AS exclusive, emails, assets, "
        "updated_at AS source_updated_at FROM public.products",
        columns=[
            "id",
            "niche_id",
            "name",
            "type",
            "mockup",
            "label",
            "allow_catalog",
            "top_offer_catalog",
            "exclusive",
            "active",
            "destination",
            "emails",
            # Link do Drive com os mockups do produto (texto livre, desde 10/12).
            "assets",
        ],
        transform=_product_transform,
        fk=[("niche_id", "niches")],
        reject=_product_reject,
    )

    desired: dict = {}
    ignored = 0
    for row in rows:
        if not row["exclusive"]:
            continue
        emails, bad = rules.parse_email_list(row.get("emails_raw"))
        ignored += bad
        _record_bad_emails(stats, row["id"], bad, "products.emails")
        if emails:
            desired[row["id"]] = emails
    if ignored:
        stats.notes.append(
            f"{ignored} e-mail(s) inválido(s) em products.emails ignorado(s)"
        )
        log.warning("products.emails: %d e-mail(s) vazio(s)/sem @ ignorado(s)", ignored)

    _record_access(
        stats,
        sync_access(
            cur,
            "product_access",
            "product_id",
            desired,
            ctx.resolver(cur),
            protected_parents=failed,
        ),
    )
    _record_conflicts(ctx, cur, stats)
    return stats


def sync_front_urls(ctx: Context, cur: psycopg.Cursor) -> Stats:
    def transform(row: dict) -> dict:
        return {**row, "type": rules.lower(row["type"]), "url": row["url"].strip()}

    stats, _, _ = _simple(
        ctx,
        cur,
        target="product_front_urls",
        query="SELECT id, product_id, network_id, type, url, allow_catalog, "
        "updated_at AS source_updated_at FROM public.products_urls",
        columns=["id", "product_id", "network_id", "type", "url", "allow_catalog"],
        eligible=rules.front_url_eligible,
        transform=transform,
        fk=[("product_id", "products"), ("network_id", "networks")],
    )
    return stats


def sync_network_scripts(ctx: Context, cur: psycopg.Cursor) -> Stats:
    stats, _, _ = _simple(
        ctx,
        cur,
        target="product_network_scripts",
        query="SELECT id, product_id, network_id, page_tag, script, "
        "updated_at AS source_updated_at FROM public.script_network_pages",
        columns=["id", "product_id", "network_id", "page_tag", "script"],
        transform=lambda r: {**r, "page_tag": rules.lower(r["page_tag"])},
        fk=[("product_id", "products"), ("network_id", "networks")],
    )
    return stats


def sync_widgets(ctx: Context, cur: psycopg.Cursor) -> Stats:
    # Tabela inteira, sem filtro (pedido de 10/12). A origem já garante uma
    # linha por produto+rede e widget_name único.
    stats, _, _ = _simple(
        ctx,
        cur,
        target="widgets",
        query="SELECT id, product_id, network_id, widget_name, script_widget, "
        "updated_at AS source_updated_at FROM public.widgets",
        columns=["id", "product_id", "network_id", "widget_name", "script_widget"],
        fk=[("product_id", "products"), ("network_id", "networks")],
    )
    return stats


def sync_html_templates(ctx: Context, cur: psycopg.Cursor) -> Stats:
    stats, _, _ = _simple(
        ctx,
        cur,
        target="product_html_templates",
        query="SELECT id, product_id, code, url, preview_link, status, "
        "allow_catalog, updated_at AS source_updated_at "
        "FROM public.product_html_templates",
        columns=[
            "id",
            "product_id",
            "code",
            "url",
            "preview_link",
            "status",
            "allow_catalog",
        ],
        fk=[("product_id", "products")],
    )
    return stats


def sync_assets(ctx: Context, cur: psycopg.Cursor) -> Stats:
    def transform(row: dict) -> dict:
        destination = rules.lower(row["destination"])
        # portal.assets.affiliate_emails (jsonb, criada fora do repo): espelho
        # da origem, null quando destination = all. Grava a mesma lista limpa
        # que vai para asset_access; o valor cru fica para o acesso.
        emails, _ = (
            rules.parse_email_list(row["affiliate_emails"])
            if destination == "affiliate"
            else ([], 0)
        )
        return {
            **row,
            "type": rules.lower(row["type"]),
            "destination": destination,
            "affiliate_emails_raw": row["affiliate_emails"],
            "affiliate_emails": Jsonb(emails) if emails else None,
        }

    stats, rows, failed = _simple(
        ctx,
        cur,
        target="assets",
        query="SELECT id, type, destination, niche_id, product_id, mechanism, "
        "name, drive_url, affiliate_emails, updated_at AS source_updated_at "
        "FROM public.assets",
        columns=[
            "id",
            "type",
            "destination",
            "niche_id",
            "product_id",
            "mechanism",
            "name",
            "drive_url",
            "affiliate_emails",
        ],
        eligible=rules.asset_eligible,
        transform=transform,
        fk=[("niche_id", "niches"), ("product_id", "products")],
    )

    # Asset internal/sumido não está em `rows`: perde as linhas de acesso.
    desired: dict = {}
    ignored = 0
    for row in rows:
        if row["destination"] == "all":
            desired[row["id"]] = [rules.ALL_AFFILIATES_EMAIL]
        else:
            emails, bad = rules.parse_email_list(row.get("affiliate_emails_raw"))
            ignored += bad
            _record_bad_emails(stats, row["id"], bad, "assets.affiliate_emails")
            if emails:
                desired[row["id"]] = emails
    if ignored:
        stats.notes.append(
            f"{ignored} e-mail(s) inválido(s) em assets.affiliate_emails ignorado(s)"
        )
        log.warning(
            "assets.affiliate_emails: %d e-mail(s) inválido(s) ignorado(s)", ignored
        )

    _record_access(
        stats,
        sync_access(
            cur,
            "asset_access",
            "asset_id",
            desired,
            ctx.resolver(cur),
            protected_parents=failed,
        ),
    )
    _record_conflicts(ctx, cur, stats)
    return stats


def sync_checkouts(ctx: Context, cur: psycopg.Cursor) -> Stats:
    stats = Stats()
    # Pré-filtro no SQL só para não trazer milhares de linhas à toa; a regra
    # completa (e a escolha do funil) fica em rules.pick_checkout_winners.
    rows = fetch_all(
        ctx.source,
        "SELECT id, product_id, network_id, ticket, funnel_number, funnel_stage, "
        "quantity, language, url, checkout_code, status, allow_aff_link, "
        "updated_at AS source_updated_at FROM public.checkouts "
        "WHERE lower(funnel_stage) = 'purchase' AND allow_aff_link IS TRUE",
    )
    stats.read = len(rows)

    candidates = [r for r in rows if rules.checkout_is_candidate(r)]
    stats.eligible = len(candidates)
    winners = [
        {**r, "ticket": rules.lower(r["ticket"])}
        for r in rules.pick_checkout_winners(rows)
    ]
    checks = [
        ("product_id", existing_ids(cur, "products")),
        ("network_id", existing_ids(cur, "networks")),
    ]
    winners, _ = _split_by_fk(winners, checks, stats, "checkouts")

    # Substitui o conjunto: o que não é vencedor (funil antigo, trio que
    # sumiu, Purchase que perdeu allow_aff_link...) sai de vez. Checkout sem
    # FK no portal não pode existir lá, então não há o que proteger.
    cur.execute(
        "DELETE FROM portal.checkouts WHERE NOT (id = ANY(%s::uuid[])) "
        "RETURNING id, product_id, network_id, ticket, funnel_number, quantity, "
        "language",
        ([r["id"] for r in winners],),
    )
    deleted = cur.fetchall()
    stats.deleted = len(deleted)
    candidate_ids = {r["id"] for r in candidates}
    read_ids = {r["id"] for r in rows}
    for row in deleted:
        if row["id"] in candidate_ids:
            reason = "not_winner"  # funil mais novo assumiu o trio
        elif row["id"] in read_ids:
            reason = "not_candidate"  # inativo, ticket/funil inválido...
        else:
            reason = "left_source_filter"  # apagado, deixou de ser Purchase ou sem allow_aff_link
        stats.add(
            row["id"],
            "deleted",
            reason=reason,
            product_id=str(row["product_id"]),
            network_id=str(row["network_id"]),
            ticket=row["ticket"],
            funnel_number=row["funnel_number"],
            quantity=row["quantity"],
            language=row["language"],
        )

    _record_writes(
        stats,
        apply_upserts(
            cur,
            "checkouts",
            [
                "id",
                "product_id",
                "network_id",
                "ticket",
                "funnel_number",
                "funnel_stage",
                "quantity",
                "language",
                "url",
                "checkout_code",
            ],
            winners,
            soft_delete=False,
        ),
    )
    return stats


# --- snapshots de lead ----------------------------------------------------------

# As 4 snapshots diárias de envio de lead (AWeber, SlickText, Nuyu,
# SalesBound) vão para o TIGER-FINANCE, schema brz, com o mesmo nome (não
# para o portal). Lá não existem products/networks: os UUIDs vão soltos, sem
# FK, junto com o nome do produto e da rede no momento da cópia. A origem só
# faz UPSERT pelo cron, então o soft delete só pega limpeza manual. Produto e
# rede nulos são válidos (lead sem venda ligada).
LEADS_SCHEMA = "brz"

SNAPSHOT_LEAD_TABLES = (
    "snapshot_daily_leads_email",
    "snapshot_daily_leads_sms",
    "snapshot_daily_leads_nuyu",
    "snapshot_daily_leads_sales_bound",
)

_SNAPSHOT_LEAD_COLUMNS = [
    "id",
    "snapshot_date",
    "platform",
    "qty_neworder_success",
    "qty_neworder_error",
    "qty_abandon_success",
    "qty_abandon_error",
    "product_id",
    "product_name",
    "network_id",
    "network_name",
]


def _snapshot_leads(table_name: str) -> Callable[[Context, psycopg.Cursor], Stats]:
    def run(ctx: Context, cur: psycopg.Cursor) -> Stats:
        # Nome mudou na origem: a linha muda (product_name) e o upsert grava,
        # mesmo sem o updated_at da snapshot andar.
        stats, _, _ = _simple(
            ctx,
            cur,
            target=f"{LEADS_SCHEMA}.{table_name}",
            query="SELECT s.id, s.snapshot_date, s.platform, s.qty_neworder_success, "
            "s.qty_neworder_error, s.qty_abandon_success, s.qty_abandon_error, "
            "s.product_id, p.name AS product_name, "
            "s.network_id, n.name AS network_name, "
            "s.updated_at AS source_updated_at "
            f"FROM public.{table_name} s "
            "LEFT JOIN public.products p ON p.id = s.product_id "
            "LEFT JOIN public.networks n ON n.id = s.network_id",
            columns=_SNAPSHOT_LEAD_COLUMNS,
        )
        return stats

    run.__name__ = f"sync_{table_name}"
    return run


@dataclass(frozen=True)
class Entity:
    name: str
    depends_on: frozenset[str]
    run: Callable[[Context, psycopg.Cursor], Stats]
    # Banco de destino: "portal" (AffiliatePortal) ou "leads" (TIGER-FINANCE,
    # LEADS_SNAPSHOT_DATABASE_URL). O cursor recebido é desse banco.
    dest: str = "portal"


# Ordem das FKs. Entidade cuja dependência falhou no ciclo não roda.
ENTITIES: list[Entity] = [
    Entity("niches", frozenset(), sync_niches),
    Entity("networks", frozenset(), sync_networks),
    Entity("products", frozenset({"niches"}), sync_products),
    Entity("product_front_urls", frozenset({"products", "networks"}), sync_front_urls),
    Entity(
        "product_network_scripts",
        frozenset({"products", "networks"}),
        sync_network_scripts,
    ),
    Entity("product_html_templates", frozenset({"products"}), sync_html_templates),
    Entity("widgets", frozenset({"products", "networks"}), sync_widgets),
    Entity("assets", frozenset({"niches", "products"}), sync_assets),
    Entity("checkouts", frozenset({"products", "networks"}), sync_checkouts),
    *(
        Entity(t, frozenset(), _snapshot_leads(t), dest="leads")
        for t in SNAPSHOT_LEAD_TABLES
    ),
]
