"""
Importa vendas da BuyGoods a partir de um export da API (JSON) quando o IPN
não chegou -- ex: conta vendor criada sem o webhook da GNT configurado
(TitanHoney, conta 13732, nov/2026).

O export da API tem quase os mesmos campos do IPN, mas com diferenças que
quebrariam o PayloadNormalizer ou gravariam dado errado:
  - rr_createdate vem em UTC com sufixo "+00"; o IPN manda horário de Nova
    York sem fuso (é o que normalizer e RedTrack esperam) -> convertido.
  - product_name é o código interno (ex: TTHN04FT0FN01BGSOUSA); no IPN é o
    nome legível, que no export está em order_details -> trocado.
  - payment_method vem "creditcard"; no IPN é "Visa ending with 1234".
  - números/None em vez de strings -> tudo vira string, None vira "" (datas
    vazias viram "0000-00-00 00:00:00", igual ao IPN).

Cada venda segue o mesmo caminho do IPN ao vivo: grava na webhook_inbox e
passa por PayloadNormalizer + EventProcessor com as mesmas filas do worker
(Nuyu, AWeber, RedTrack, conforme config). Sem Slack. O payload ganha
"_imported_from": "buygoods_api_export" pra auditoria.

Pedido que já existe na events é pulado (nada é reprocessado).

Depois de importar, recalcula as snapshots (update_full_snapshot) de cada
event_date afetado -- o cron diário nunca revisita datas passadas.

Uso:
    PYTHONPATH=app python3 app/scripts/import_buygoods_api_export.py <arquivo.json> [--apply]

    Sem --apply só mostra o que seria importado (dry-run).
"""

import asyncio
import json
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from config import get_settings
from loguru import logger
from models.enums import NetworkType
from repositories.database import DatabaseRepository
from services.event_processor import EventProcessor
from services.normalizer import PayloadNormalizer

NY = ZoneInfo("America/New_York")
EMPTY_DATE = "0000-00-00 00:00:00"
DATE_FIELDS = ("rr_createdate", "date_fulfillment", "date_canceled", "date_refunded", "sale_saved_date")
# Campos que só existem no export (metadados da API), fora do IPN.
EXPORT_ONLY = ("api_payload", "api_updated_at", "fetched_at", "first_seen_at", "source", "updated_at")


def _to_ny(value) -> str:
    """'2026-11-08 03:20:16+00' (UTC) -> '2026-11-07 22:20:16' (Nova York)."""
    if not value:
        return EMPTY_DATE
    dt = datetime.fromisoformat(str(value).replace("+00", "+00:00"))
    return dt.astimezone(NY).strftime("%Y-%m-%d %H:%M:%S")


def to_ipn_payload(row: dict) -> dict:
    payload = {}
    for k, v in row.items():
        if k in EXPORT_ONLY:
            continue
        payload[k] = "" if v is None else str(v)

    for f in DATE_FIELDS:
        if f in row:
            payload[f] = _to_ny(row.get(f))

    if row.get("order_details"):
        payload["product_name"] = str(row["order_details"])

    last4 = row.get("payment_cardlast4")
    if row.get("payment_cardtype") and last4:
        payload["payment_method"] = f"{row['payment_cardtype']} ending with {last4}"

    payload.setdefault("salespage_url", "")
    payload["_imported_from"] = "buygoods_api_export"
    return payload


async def main() -> None:
    if len(sys.argv) not in (2, 3) or (len(sys.argv) == 3 and sys.argv[2] != "--apply"):
        logger.error("Uso: PYTHONPATH=app python3 app/scripts/import_buygoods_api_export.py <arquivo.json> [--apply]")
        return
    apply = len(sys.argv) == 3

    rows = json.load(open(sys.argv[1]))
    settings = get_settings()
    db = DatabaseRepository(settings)
    db.load_networks_cache()
    normalizer = PayloadNormalizer()
    processor = EventProcessor(
        db,
        slack_service=None,
        nuyu_lead_enabled=True,
        redtrack_send_from=settings.redtrack_conversions_send_from,
        redtrack_excluded_product_ids=settings.redtrack_conversions_excluded_product_id_set,
        redtrack_networks=settings.redtrack_conversions_network_set,
        aweber_enabled=settings.aweber_enabled,
    )
    logger.info(
        f"Modo={'APPLY' if apply else 'DRY-RUN'} | aweber_enabled={settings.aweber_enabled} "
        f"| redtrack_send_from={settings.redtrack_conversions_send_from}"
    )

    dates = set()
    for row in rows:
        payload = to_ipn_payload(row)
        order_id = payload.get("order_id_global")

        existing = db.client.table("events").select("id").eq("order_id", order_id).execute().data
        if existing:
            logger.warning(f"{order_id}: já existe na events, pulado")
            continue

        event = normalizer.normalize(NetworkType.BUYGOODS, payload)
        logger.info(
            f"{order_id}: {event.event_date} {event.event_time} NY | {payload['product_codename']} "
            f"| {payload['product_name']} | total={event.sale_total} | aff={payload['aff_id']} "
            f"| clickid={event.click_id}"
        )
        if not apply:
            continue

        inbox = (
            db.client.table("webhook_inbox")
            .insert({"network": NetworkType.BUYGOODS.value, "payload": payload, "status": "processing"})
            .execute()
            .data
        )
        inbox_id = str(inbox[0]["id"]) if inbox else None  # type: ignore[index]
        ok = await processor.process_event(event)
        if inbox_id:
            db.update_inbox_status(inbox_id, "processed" if ok else "processed_with_ignored")
        logger.info(f"{order_id}: processado={ok} | product_id={event.product_id} | funnel_stage={event.funnel_stage}")
        if ok and event.event_date:
            dates.add(event.event_date)

    for d in sorted(dates):
        db.client.rpc("update_full_snapshot", {"target_date": d}).execute()
        logger.info(f"Snapshot recalculada: {d}")


if __name__ == "__main__":
    asyncio.run(main())
