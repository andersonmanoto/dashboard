"""Entrypoint: python -m portal_sync [--once]

Intervalo fixo medido de início a início de ciclo, pelo relógio do processo.
Se um ciclo passar do intervalo, o próximo começa logo em seguida.
"""

from __future__ import annotations

import logging
import signal
import sys
import threading
import time

from .affiliates_source import build_affiliate_source
from .config import load_settings
from .cycle import run_cycle
from .db import connect_log, error_text
from .runs import last_ok_cycle_at
from .watchdog import Watchdog

log = logging.getLogger("portal_sync")


def main(argv: list[str]) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    settings = load_settings()
    # Sem adaptador: devolve None e o ciclo não toca em affiliates/affiliations.
    build_affiliate_source(settings.affiliate_source_url)

    stop = threading.Event()

    def handle_signal(signum, _frame):
        log.info("sinal %s recebido; encerrando após o ciclo atual", signum)
        stop.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    once = "--once" in argv
    watchdog = Watchdog(
        settings.slack_bot_token,
        settings.slack_alert_channel,
        settings.alert_after_minutes * 60,
    )
    if not once:
        try:
            with connect_log(settings.affiliate_dash_url) as conn:
                watchdog.resume(last_ok_cycle_at(conn))
        except Exception as exc:  # noqa: BLE001 - sem log, conta da subida
            log.warning("watchdog: último ciclo ok não lido: %s", error_text(exc))
        watchdog.start(stop)
        if not settings.slack_bot_token:
            log.warning("SLACK_BOT_TOKEN vazio: alerta de sync parado só no log")
    if not settings.leads_url:
        log.warning("LEADS_SNAPSHOT_DATABASE_URL vazio: snapshots de lead não sincronizam")
    log.info(
        "portal_sync iniciado (intervalo=%ss%s)",
        settings.interval_seconds,
        ", uma execução" if once else "",
    )

    while not stop.is_set():
        started = time.monotonic()
        try:
            if run_cycle(
                settings.affiliate_dash_url,
                settings.portal_url,
                settings.log_retention_days,
                settings.leads_url,
            ):
                watchdog.cycle_ok()
        except Exception as exc:  # noqa: BLE001 - conexão caiu etc.; tenta no próximo
            log.error("ciclo falhou: %s", error_text(exc))
        if once:
            break
        elapsed = time.monotonic() - started
        stop.wait(max(0.0, settings.interval_seconds - elapsed))

    log.info("portal_sync encerrado")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
