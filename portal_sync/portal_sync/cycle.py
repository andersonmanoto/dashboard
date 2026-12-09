"""Um ciclo completo de sincronização do catálogo."""

from __future__ import annotations

import logging
import time
from collections import Counter

import psycopg

from . import db, rules
from .entities import ENTITIES, Context, Stats
from .runs import RunRecorder

log = logging.getLogger(__name__)

# Chave fixa do pg_advisory_lock, tomado na conexão de log (affiliateDash):
# um ciclo por vez, mesmo com duas instâncias do container no ar.
ADVISORY_LOCK_KEY = 7_420_310_001


def _load_resolver(cur: psycopg.Cursor) -> rules.AffiliateResolver:
    cur.execute("SELECT id, emails FROM portal.affiliates WHERE deleted_at IS NULL")
    return rules.AffiliateResolver((r["id"], r["emails"]) for r in cur.fetchall())


def run_cycle(source_url: str, portal_url: str, retention_days: int) -> bool:
    """Roda um ciclo. True só se todas as entidades terminaram ok; False se
    alguma deu erro ou se outro ciclo segurava o lock (o watchdog usa isso)."""
    with db.connect_log(source_url) as control:
        got = control.execute(
            "SELECT pg_try_advisory_lock(%s) AS ok", (ADVISORY_LOCK_KEY,)
        ).fetchone()["ok"]
        if not got:
            log.info("ciclo anterior ainda rodando (lock ocupado); pulando")
            return False
        runs = RunRecorder(control)
        try:
            runs.close_orphans()
            try:
                failed = _run_entities(runs, source_url, portal_url)
            except Exception as exc:
                # Ex.: origem fora do ar. Fica no log de sync para consulta.
                runs.record_cycle_error(db.error_text(exc))
                raise
            finally:
                try:
                    runs.purge(retention_days)
                except Exception as exc:  # noqa: BLE001 - limpeza não derruba o ciclo
                    log.warning("limpeza do log de sync falhou: %s", db.error_text(exc))
        finally:
            control.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,))
    return not failed


def _summary(items: list[dict]) -> str:
    counts = Counter(i["action"] for i in items)
    return ", ".join(f"{a}={n}" for a, n in sorted(counts.items()))


def _run_entities(runs: RunRecorder, source_url: str, portal_url: str) -> set[str]:
    """Roda as entidades; devolve as que deram erro."""
    started = time.monotonic()
    failed: set[str] = set()

    with (
        db.connect_source(source_url) as source,
        db.connect_portal(portal_url) as portal,
    ):
        ctx = Context(source=source, resolver_factory=_load_resolver)

        for entity in ENTITIES:
            run_id = runs.start(entity.name)
            t0 = time.monotonic()

            blocked = entity.depends_on & failed
            if blocked:
                failed.add(entity.name)
                msg = f"não rodou: dependência com erro ({', '.join(sorted(blocked))})"
                runs.finish(run_id, status="error", error=msg)
                log.error("%s: %s", entity.name, msg)
                continue

            try:
                with portal.transaction(), portal.cursor() as cur:
                    stats: Stats = entity.run(ctx, cur)
            except Exception as exc:  # noqa: BLE001 - erro vira registro do run
                failed.add(entity.name)
                err = db.error_text(exc)
                runs.finish(run_id, status="error", error=err)
                log.error(
                    "%s: erro em %.2fs: %s", entity.name, time.monotonic() - t0, err
                )
                if portal.broken:
                    raise RuntimeError(
                        "conexão com o portal caiu no meio do ciclo"
                    ) from exc
                continue

            # Itens só depois do commit: se a entidade falhasse, o que eles
            # descrevem teria sido desfeito.
            runs.write_items(run_id, entity.name, stats.items)
            note = "; ".join(stats.notes) or None
            runs.finish(
                run_id,
                status="ok",
                read=stats.read,
                eligible=stats.eligible,
                upserted=stats.upserted,
                deleted=stats.deleted,
                skipped=stats.skipped,
                error=note,
            )
            runs.mark_success(entity.name)
            log.info(
                "%s: lidas=%d gravadas=%d apagadas=%d puladas=%d em %.2fs%s",
                entity.name,
                stats.read,
                stats.upserted,
                stats.deleted,
                stats.skipped,
                time.monotonic() - t0,
                f" [{_summary(stats.items)}]" if stats.items else "",
            )

    log.info(
        "ciclo %s concluído em %.2fs (%d entidade(s) com erro)",
        runs.cycle_id,
        time.monotonic() - started,
        len(failed),
    )
    return failed
