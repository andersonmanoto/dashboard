"""portal_sync.sync_runs / sync_run_items / sync_state, no affiliateDash.

Usa uma conexão própria em autocommit (db.connect_log): o registro do run
sobrevive ao rollback da entidade no portal.
"""

from __future__ import annotations

import uuid

import psycopg
from psycopg.types.json import Jsonb

SOURCE_AFFILIATE_DASH = "affiliate_dash"


class RunRecorder:
    def __init__(self, conn: psycopg.Connection, source: str = SOURCE_AFFILIATE_DASH):
        self.conn = conn
        self.source = source
        # Agrupa as entidades de um mesmo ciclo em sync_runs.
        self.cycle_id = uuid.uuid4()

    def start(self, entity: str):
        row = self.conn.execute(
            "INSERT INTO portal_sync.sync_runs (cycle_id, source, entity, status) "
            "VALUES (%s, %s, %s, 'running') RETURNING id",
            (self.cycle_id, self.source, entity),
        ).fetchone()
        return row["id"]

    def finish(
        self,
        run_id,
        *,
        status: str,
        read: int = 0,
        eligible: int = 0,
        upserted: int = 0,
        deleted: int = 0,
        skipped: int = 0,
        error: str | None = None,
    ) -> None:
        self.conn.execute(
            "UPDATE portal_sync.sync_runs SET finished_at = now(), status = %s, "
            "rows_read = %s, rows_eligible = %s, rows_upserted = %s, "
            "rows_deleted = %s, rows_skipped = %s, error = %s WHERE id = %s",
            (status, read, eligible, upserted, deleted, skipped, error, run_id),
        )

    def write_items(self, run_id, entity: str, items: list[dict]) -> None:
        if not items:
            return
        with self.conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO portal_sync.sync_run_items "
                "(run_id, entity, record_id, action, detail) VALUES (%s, %s, %s, %s, %s)",
                [
                    (
                        run_id,
                        item.get("entity") or entity,
                        item.get("record_id"),
                        item["action"],
                        Jsonb(item.get("detail") or {}),
                    )
                    for item in items
                ],
            )

    def record_cycle_error(self, error: str) -> None:
        """Falha fora de uma entidade (conexão com a origem, por exemplo)."""
        self.conn.execute(
            "INSERT INTO portal_sync.sync_runs "
            "(cycle_id, source, entity, status, finished_at, error) "
            "VALUES (%s, %s, 'cycle', 'error', now(), %s)",
            (self.cycle_id, self.source, error),
        )

    def mark_success(self, entity: str) -> None:
        self.conn.execute(
            "INSERT INTO portal_sync.sync_state (source, entity, last_success_at) "
            "VALUES (%s, %s, now()) "
            "ON CONFLICT (source, entity) DO UPDATE "
            "SET last_success_at = excluded.last_success_at",
            (self.source, entity),
        )

    def close_orphans(self) -> None:
        """Run que ficou 'running' (processo morto no meio) vira erro."""
        self.conn.execute(
            "UPDATE portal_sync.sync_runs SET status = 'error', finished_at = now(), "
            "error = 'interrompido (processo encerrado durante o ciclo)' "
            "WHERE source = %s AND status = 'running'",
            (self.source,),
        )

    def purge(self, retention_days: int) -> None:
        """Apaga runs (e itens, em cascata) mais velhos que a retenção."""
        self.conn.execute(
            "DELETE FROM portal_sync.sync_runs "
            "WHERE started_at < now() - make_interval(days => %s)",
            (retention_days,),
        )


def last_ok_cycle_at(conn: psycopg.Connection, source: str = SOURCE_AFFILIATE_DASH):
    """Epoch do fim do último ciclo com todas as entidades ok (None se não há).

    Mesmo critério do watchdog: ciclo ok = nenhuma entidade com erro.
    """
    row = conn.execute(
        "SELECT extract(epoch FROM max(finished_at))::float8 AS ts FROM ("
        "  SELECT cycle_id, max(finished_at) AS finished_at"
        "  FROM portal_sync.sync_runs"
        "  WHERE source = %s AND started_at > now() - interval '7 days'"
        "  GROUP BY cycle_id"
        "  HAVING bool_and(status = 'ok')"
        ") c",
        (source,),
    ).fetchone()
    return row["ts"] if row else None
