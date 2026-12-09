"""Alerta no Slack quando o worker fica sem ciclo ok por muito tempo.

Roda numa thread própria: avisa mesmo com um ciclo travado no meio (conexão
pendurada), não só quando os ciclos falham. Um alerta por queda e um aviso
quando volta. Não cobre o container parado de vez (restart: always no
compose) nem quebra antes do worker subir (config inválida).
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from datetime import datetime, timezone

log = logging.getLogger(__name__)

SLACK_POST_URL = "https://slack.com/api/chat.postMessage"
CHECK_EVERY_SECONDS = 60


def post_slack(token: str, channel: str, text: str) -> None:
    """chat.postMessage só com a stdlib (a imagem não tem slack_sdk)."""
    body = json.dumps(
        {"channel": channel, "text": text, "username": "Portal Sync Monitor"}
    ).encode()
    req = urllib.request.Request(
        SLACK_POST_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read())
    if not data.get("ok"):
        raise RuntimeError(f"Slack recusou: {data.get('error')}")


def _fmt_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%d/%m %H:%M UTC")


class Watchdog:
    def __init__(
        self,
        token: str | None,
        channel: str,
        stale_after_seconds: int,
        *,
        clock=time.time,
        send=post_slack,
    ):
        self.token = token
        self.channel = channel
        self.stale_after = stale_after_seconds
        self.clock = clock
        self.send = send
        self._lock = threading.Lock()
        # Conta a partir da subida: worker que nunca completa um ciclo também alerta.
        self._last_ok = clock()
        self._ever_ok = False
        self._alerted = False

    def cycle_ok(self) -> None:
        with self._lock:
            self._last_ok = self.clock()
            self._ever_ok = True
            recovered = self._alerted
            self._alerted = False
        if recovered:
            self._notify(
                ":white_check_mark: *portal_sync* voltou: ciclo de sincronização "
                "affiliateDash → portal concluído ok."
            )

    def check(self) -> None:
        with self._lock:
            stale = self.clock() - self._last_ok
            if self._alerted or stale < self.stale_after:
                return
            self._alerted = True
            since = (
                f"último ciclo ok em {_fmt_utc(self._last_ok)}"
                if self._ever_ok
                else f"nenhum ciclo ok desde a subida do worker ({_fmt_utc(self._last_ok)})"
            )
        self._notify(
            f"<!channel> :rotating_light: *portal_sync* parado: {int(stale // 60)} min "
            f"sem ciclo ok de sincronização affiliateDash → portal ({since}).\n"
            "Ver `podman logs dashhook-portal-sync` e "
            "`select * from portal_sync.sync_cycles order by started_at desc limit 5;` "
            "no affiliateDash."
        )

    def _notify(self, text: str) -> None:
        if not self.token:
            log.warning("SLACK_BOT_TOKEN vazio; alerta não enviado: %s", text)
            return
        try:
            self.send(self.token, self.channel, text)
            log.info("alerta enviado ao Slack (%s)", self.channel)
        except Exception as exc:  # noqa: BLE001 - Slack fora não derruba o worker
            log.error("falha ao enviar alerta ao Slack: %s", exc)

    def start(self, stop: threading.Event) -> threading.Thread:
        def loop() -> None:
            while not stop.wait(CHECK_EVERY_SECONDS):
                self.check()

        thread = threading.Thread(target=loop, name="watchdog", daemon=True)
        thread.start()
        return thread
