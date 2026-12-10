"""Configuração do worker, lida só do ambiente do processo."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    interval_seconds: int
    # Dias de sync_runs/sync_run_items guardados (affiliateDash, schema portal_sync).
    log_retention_days: int
    affiliate_dash_url: str
    portal_url: str
    # TIGER-FINANCE (snapshots de lead em brz). Vazio = snapshots não rodam.
    leads_url: str | None
    # Vazio = módulo de afiliados desligado (ver affiliates_source.py).
    affiliate_source_url: str | None
    # Alerta no Slack sem ciclo ok por alert_after_minutes (watchdog.py).
    # Token vazio = alerta só no log.
    slack_bot_token: str | None
    slack_alert_channel: str
    alert_after_minutes: int


def load_settings() -> Settings:
    def required(name: str) -> str:
        value = os.environ.get(name, "").strip()
        if not value:
            raise RuntimeError(f"variável de ambiente {name} não definida")
        return value

    interval = int(os.environ.get("SYNC_INTERVAL_SECONDS", "300") or "300")
    if interval < 30:
        raise RuntimeError("SYNC_INTERVAL_SECONDS precisa ser >= 30")

    retention = int(os.environ.get("SYNC_LOG_RETENTION_DAYS", "30") or "30")
    if retention < 1:
        raise RuntimeError("SYNC_LOG_RETENTION_DAYS precisa ser >= 1")

    alert_after = int(os.environ.get("SYNC_ALERT_AFTER_MINUTES", "15") or "15")
    if alert_after * 60 <= interval:
        raise RuntimeError("SYNC_ALERT_AFTER_MINUTES precisa ser maior que o intervalo")

    return Settings(
        interval_seconds=interval,
        log_retention_days=retention,
        affiliate_dash_url=required("AFFILIATE_DASH_DATABASE_URL"),
        portal_url=required("PORTAL_DATABASE_URL"),
        leads_url=os.environ.get("LEADS_SNAPSHOT_DATABASE_URL", "").strip() or None,
        affiliate_source_url=os.environ.get("AFFILIATE_SOURCE_DATABASE_URL", "").strip()
        or None,
        slack_bot_token=os.environ.get("SLACK_BOT_TOKEN", "").strip() or None,
        slack_alert_channel=os.environ.get("SLACK_ALERT_CHANNEL", "").strip()
        or "#monitor-sites",
        alert_after_minutes=alert_after,
    )
