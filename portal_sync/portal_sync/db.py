"""Conexões e helpers SQL do portal."""

from __future__ import annotations

from typing import Any, Iterable, Sequence

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .rules import mask_email

SCHEMA = "portal"


def connect_source(url: str) -> psycopg.Connection:
    """affiliateDash: só leitura, autocommit (cada SELECT é independente)."""
    conn = psycopg.connect(
        url,
        autocommit=True,
        row_factory=dict_row,
        prepare_threshold=None,
        application_name="portal_sync",
    )
    conn.execute("SET default_transaction_read_only = on")
    return conn


def connect_log(url: str) -> psycopg.Connection:
    """affiliateDash, schema portal_sync: log, estado e lock do worker.

    Mesmo papel da leitura (portal_sync_reader), que só tem escrita nesse
    schema. O papel nasce com default_transaction_read_only = on; esta
    sessão desliga para poder gravar o log. Autocommit: o registro do run
    sobrevive ao rollback da entidade.
    """
    conn = psycopg.connect(
        url,
        autocommit=True,
        row_factory=dict_row,
        prepare_threshold=None,
        application_name="portal_sync_log",
    )
    conn.execute("SET default_transaction_read_only = off")
    return conn


def connect_target(url: str, *, autocommit: bool = False) -> psycopg.Connection:
    """Banco de destino (portal ou TIGER-FINANCE)."""
    return psycopg.connect(
        url,
        autocommit=autocommit,
        row_factory=dict_row,
        prepare_threshold=None,
        application_name="portal_sync",
    )


def table(name: str) -> sql.Composed:
    """Tabela no schema portal; "schema.tabela" escolhe outro schema."""
    schema, _, tbl = name.rpartition(".")
    return sql.SQL("{}.{}").format(sql.Identifier(schema or SCHEMA), sql.Identifier(tbl))


def _upsert_query(table_name: str, cols: list[str], soft_delete: bool) -> sql.Composed:
    target = table(table_name)
    insert_cols = cols + ["synced_at"]
    values = [sql.Placeholder(c) for c in cols] + [sql.SQL("now()")]
    updates = [
        sql.SQL("{} = excluded.{}").format(sql.Identifier(c), sql.Identifier(c))
        for c in cols
        if c != "id"
    ]
    updates.append(sql.SQL("synced_at = excluded.synced_at"))
    if soft_delete:
        updates.append(sql.SQL("deleted_at = NULL"))
    return sql.SQL(
        "INSERT INTO {t} ({cols}) VALUES ({vals}) "
        "ON CONFLICT (id) DO UPDATE SET {updates} "
        "WHERE {t}.source_updated_at IS NULL "
        "OR {t}.source_updated_at <= excluded.source_updated_at"
    ).format(
        t=target,
        cols=sql.SQL(", ").join(sql.Identifier(c) for c in insert_cols),
        vals=sql.SQL(", ").join(values),
        updates=sql.SQL(", ").join(updates),
    )


def _short(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    return text if len(text) <= 200 else f"({len(text)} caracteres)"


def _plain(value: Any) -> Any:
    """Jsonb(...) vira o valor de dentro, para comparar com o que veio do banco."""
    return value.obj if isinstance(value, Jsonb) else value


def _diff(column: str, old: Any, new: Any) -> dict:
    new = _plain(new)
    if column in ("emails", "affiliate_emails"):
        # Log não guarda e-mail por extenso (mesma regra do acesso).
        def masked(v: Any) -> Any:
            return [mask_email(e) for e in v] if isinstance(v, list) else v

        old, new = masked(old), masked(new)
    return {"de": _short(old), "para": _short(new)}


def apply_upserts(
    cur: psycopg.Cursor,
    table_name: str,
    columns: Sequence[str],
    rows: Iterable[dict],
    *,
    soft_delete: bool = True,
) -> list[dict]:
    """Upsert por id, gravando só o que mudou; devolve os itens do log.

    Compara cada linha com a cópia atual do portal:
      - não existe                    -> inserted
      - portal com source_updated_at
        mais novo que a origem        -> skipped (reason=portal_newer), não grava
      - tinha deleted_at              -> restored (+ campos alterados)
      - algum campo diferente         -> updated (changes={campo: {de, para}})
      - só o updated_at da origem
        andou                         -> grava em silêncio, sem item
      - igual                         -> não grava (synced_at = última cópia
                                         de fato escrita)
    """
    rows = list(rows)
    if not rows:
        return []

    cols = list(columns) + ["source_updated_at"]
    extra = ", deleted_at" if soft_delete else ""
    cur.execute(
        sql.SQL("SELECT {cols}" + extra + " FROM {t}").format(
            cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
            t=table(table_name),
        )
    )
    current = {r["id"]: r for r in cur.fetchall()}
    query = _upsert_query(table_name, cols, soft_delete)

    items: list[dict] = []
    batch: list[dict] = []
    for row in rows:
        values = {c: row.get(c) for c in cols}
        old = current.get(row["id"])
        if old is None:
            action, detail = "inserted", {}
        else:
            old_ts, new_ts = old["source_updated_at"], values["source_updated_at"]
            if old_ts is not None and new_ts is not None and old_ts > new_ts:
                items.append(
                    {
                        "record_id": row["id"],
                        "action": "skipped",
                        "detail": {"reason": "portal_newer"},
                    }
                )
                continue
            changed = [
                c for c in columns if c != "id" and old.get(c) != _plain(values.get(c))
            ]
            revived = soft_delete and old.get("deleted_at") is not None
            if not changed and not revived and old_ts == new_ts:
                continue
            detail = {"changes": {c: _diff(c, old.get(c), values.get(c)) for c in changed}}
            if revived:
                action = "restored"
            elif changed:
                action = "updated"
            else:
                action = None
        batch.append(values)
        if action:
            items.append({"record_id": row["id"], "action": action, "detail": detail})
    # Um envio só: o executemany do psycopg 3 usa pipeline, sem esperar a
    # resposta de cada linha (o portal fica longe; linha a linha custava ~0,3 s).
    if batch:
        cur.executemany(query, batch)
    return items


def soft_delete_missing(cur: psycopg.Cursor, table_name: str, keep_ids: set) -> list:
    """Marca deleted_at nas linhas vivas cujo id não está em keep_ids."""
    cur.execute(
        sql.SQL(
            "UPDATE {t} SET deleted_at = now(), synced_at = now() "
            "WHERE deleted_at IS NULL AND NOT (id = ANY(%s::uuid[])) RETURNING id"
        ).format(t=table(table_name)),
        (list(keep_ids),),
    )
    return [r["id"] for r in cur.fetchall()]


def existing_ids(cur: psycopg.Cursor, table_name: str) -> set:
    cur.execute(sql.SQL("SELECT id FROM {t}").format(t=table(table_name)))
    return {r["id"] for r in cur.fetchall()}


def error_text(exc: BaseException) -> str:
    """Mensagem curta do erro, sem DETAIL (que pode trazer e-mails/valores)."""
    if isinstance(exc, psycopg.Error):
        diag = exc.diag
        parts = [p for p in (exc.sqlstate, diag.message_primary) if p]
        if diag.table_name:
            parts.append(f"tabela={diag.table_name}")
        if diag.constraint_name:
            parts.append(f"constraint={diag.constraint_name}")
        if parts:
            return " | ".join(parts)[:1000]
    return f"{type(exc).__name__}: {exc}"[:1000]


def fetch_all(conn: psycopg.Connection, query: str, params: Any = None) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(query, params)
        return cur.fetchall()
