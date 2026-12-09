"""portal.product_access / portal.asset_access: uma linha por e-mail."""

from __future__ import annotations

from typing import Any

import psycopg
from psycopg import sql

from .db import table
from .rules import AffiliateResolver, mask_email


def sync_access(
    cur: psycopg.Cursor,
    table_name: str,
    parent_col: str,
    desired: dict[Any, list[str]],
    resolver: AffiliateResolver,
    *,
    protected_parents: set | frozenset = frozenset(),
) -> list[dict]:
    """Deixa a tabela igual a `desired` ({parent_id: [emails]}).

    Pai fora de `desired` perde todas as linhas, exceto os de
    `protected_parents` (linha da origem que falhou neste ciclo: não mexe).
    O affiliate_id é recalculado em toda linha, nova ou não.
    Devolve os itens do log (record_id = id do produto/asset; e-mail mascarado).
    """
    t = table(table_name)
    parent = sql.Identifier(parent_col)

    cur.execute(
        sql.SQL("SELECT {p} AS parent_id, email, affiliate_id FROM {t}").format(
            p=parent, t=t
        )
    )
    current = {(r["parent_id"], r["email"]): r["affiliate_id"] for r in cur.fetchall()}

    wanted: dict[tuple, Any] = {}
    for parent_id, emails in desired.items():
        for email in emails:
            wanted[(parent_id, email)] = resolver.resolve(email)

    to_delete = [
        key for key in current if key not in wanted and key[0] not in protected_parents
    ]
    to_insert = [(k, aff) for k, aff in wanted.items() if k not in current]
    to_update = [
        (k, aff) for k, aff in wanted.items() if k in current and current[k] != aff
    ]

    delete_q = sql.SQL("DELETE FROM {t} WHERE {p} = %s AND email = %s").format(
        t=t, p=parent
    )
    insert_q = sql.SQL(
        "INSERT INTO {t} ({p}, email, affiliate_id) VALUES (%s, %s, %s)"
    ).format(t=t, p=parent)
    update_q = sql.SQL(
        "UPDATE {t} SET affiliate_id = %s WHERE {p} = %s AND email = %s"
    ).format(t=t, p=parent)

    # Em lote (pipeline): uma ida e volta por tipo de operação, não por linha.
    if to_delete:
        cur.executemany(delete_q, to_delete)
    if to_insert:
        cur.executemany(insert_q, [(p, e, aff) for (p, e), aff in to_insert])
    if to_update:
        cur.executemany(update_q, [(aff, p, e) for (p, e), aff in to_update])

    def item(parent_id, email, action, **detail):
        return {
            "entity": table_name,
            "record_id": parent_id,
            "action": action,
            "detail": {"email": mask_email(email), **detail},
        }

    items = [item(p, e, "access_removed") for p, e in to_delete]
    items += [
        item(p, e, "access_added", affiliate_id=str(aff) if aff else None)
        for (p, e), aff in to_insert
    ]
    items += [
        item(
            p,
            e,
            "access_linked" if aff else "access_unlinked",
            affiliate_id=str(aff) if aff else None,
            previous=str(current[(p, e)]) if current[(p, e)] else None,
        )
        for (p, e), aff in to_update
    ]
    return items
