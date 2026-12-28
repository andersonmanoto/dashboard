"""
Monta as conversões que vão pro RedTrack (API POST /conversions ou postback,
conforme REDTRACK_POSTBACK_NETWORKS).

Por enquanto só vendas de front (Purchase) de pares (produto, aff_id)
cadastrados em internal_aff_ids -- upsells/downsells não são enviados. Redes
suportadas: BuyGoods (no ar), DigiStore24 e JVZoo (prontas, ligam via
REDTRACK_CONVERSIONS_NETWORKS). Quem decide se o evento entra na fila é o
EventProcessor; aqui só se monta a linha da redtrack_conversion_queue.
"""

import re
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from models.enums import ActionType, NetworkType
from models.schemas import NormalizedEvent

REDTRACK_CONVERSION_TYPE = "Purchase"

# Redes que este módulo sabe montar (created_at + filtro de venda nova).
# Ligar/desligar o envio de cada uma é na config, não aqui.
SUPPORTED_NETWORKS = frozenset(
    {
        NetworkType.BUYGOODS.value,
        NetworkType.DIGISTORE24.value,
        NetworkType.JVZOO.value,
    }
)

# Filtro do IPN de venda nova no payload cru do webhook_inbox, por rede (usado
# pela reconciliação). DigiStore24 manda transaction_type=payment, que o
# normalizer traduz pra NEWORDER. JVZoo: só o IPN v2 (o v1 não é enviado).
INBOX_NEWORDER_FILTER = {
    NetworkType.BUYGOODS.value: ("action_type", "neworder"),
    NetworkType.DIGISTORE24.value: ("transaction_type", "payment"),
    NetworkType.JVZOO.value: ("transaction_type", "SALE"),
}

# clickid do RedTrack: 24 hex (estilo ObjectId, 8 primeiros = timestamp).
# Filtra fbclid/gclid/ids de outros trackers que chegam no subid.
REDTRACK_CLICKID_RE = re.compile(r"^[0-9a-f]{24}$")

# rr_createdate da BuyGoods vem no horário de Nova York, sem fuso (confirmado
# em 28/09: venda "00:13:43" com InitiateCheckout no RedTrack às 04:12Z).
BUYGOODS_TZ = ZoneInfo("America/New_York")

# `date` do JVZIPN v2 também vem no horário de Nova York, sem fuso (conferido
# em 21/12 contra a hora de chegada do IPN: vendas de outubro em UTC-4 e de
# dezembro em UTC-5).
JVZOO_TZ = ZoneInfo("America/New_York")


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_created_at(event: NormalizedEvent, tz: ZoneInfo) -> Optional[str]:
    if not event.event_date or not event.event_time:
        return None
    local = datetime.strptime(
        f"{event.event_date} {event.event_time}", "%Y-%m-%d %H:%M:%S"
    ).replace(tzinfo=tz)
    return _utc_iso(local)


def buygoods_created_at(event: NormalizedEvent) -> Optional[str]:
    """Data/hora da venda em UTC no formato que o RedTrack aceita (ISO com Z)."""
    return _local_created_at(event, BUYGOODS_TZ)


def jvzoo_created_at(event: NormalizedEvent) -> Optional[str]:
    """
    Data/hora da venda JVZoo em UTC.

    No JVZIPN v1 o normalizer grava a data em UTC, não em Nova York, e o v1
    nem traz a comissão do afiliado. Nunca recebemos venda v1, então ela
    devolve None (linha sai skipped) em vez de ir com horário errado.
    """
    if "ctransreceipt" in (event.payload or {}):
        return None
    return _local_created_at(event, JVZOO_TZ)


def digistore24_created_at(event: NormalizedEvent) -> Optional[str]:
    """
    Data/hora da venda em UTC a partir do datetime_full cru do IPN.

    Lê do payload (não de event_date/event_time) porque o parse_date descarta
    o fuso. Sem fuso no valor, devolve None (linha sai skipped): melhor não
    mandar do que mandar com horário chutado. Formato ainda não validado com
    IPN real de afiliado.
    """
    raw = (event.payload or {}).get("datetime_full")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return _utc_iso(dt)


_CREATED_AT_BY_NETWORK = {
    NetworkType.BUYGOODS.value: buygoods_created_at,
    NetworkType.DIGISTORE24.value: digistore24_created_at,
    NetworkType.JVZOO.value: jvzoo_created_at,
}


def _network_value(network) -> str:
    return getattr(network, "value", network)


def is_new_sale(event: NormalizedEvent) -> bool:
    """Venda nova (não refund/chargeback/rebill) numa rede suportada."""
    return (
        _network_value(event.network) in SUPPORTED_NETWORKS
        and event.action_type == ActionType.NEWORDER
    )


def conversion_created_at(event: NormalizedEvent) -> Optional[str]:
    fn = _CREATED_AT_BY_NETWORK.get(_network_value(event.network))
    return fn(event) if fn else None


def buygoods_product(event: NormalizedEvent) -> Optional[str]:
    """
    subid4 da BuyGoods: Content ID do produto no catálogo do Facebook. Só vai
    pro RedTrack quando o envio é por postback. Vazio, ou macro que ninguém
    substituiu ("{sub13}"), devolve None e a venda vai pela API, sem o campo.
    """
    if _network_value(event.network) != NetworkType.BUYGOODS.value:
        return None
    value = str((event.payload or {}).get("subid4") or "").strip()
    if not value or "{" in value:
        return None
    return value


def build_conversion_row(event: NormalizedEvent, event_id: Optional[str]) -> dict:
    """
    Monta a linha da fila pra um Purchase de afiliado interno já validado.

    A linha sai 'skipped' (com skip_reason) quando não dá pra enviar:
      - invalid_click_id: sem clickid ou clickid que não é do RedTrack
      - funnel_stage_fallback: codename não achado em checkouts, e o
        funnel_stage "Purchase" veio do fallback por nome do produto -- pode
        ser um upsell, então não arrisca mandar como front
      - missing_created_at: sem data da venda (ou, na DigiStore24, sem fuso;
        ou, na JVZoo, IPN v1)
      - missing_payout: só JVZoo -- a comissão vem do `transactionPayouts`,
        que pode faltar no IPN; não manda Purchase com payout 0
    """
    payload = event.payload or {}
    click_id = (event.click_id or "").strip() or None
    created_at = conversion_created_at(event)

    skip_reason = None
    if not click_id or not REDTRACK_CLICKID_RE.match(click_id):
        skip_reason = "invalid_click_id"
    elif event.checkout_id is None:
        skip_reason = "funnel_stage_fallback"
    elif not created_at:
        skip_reason = "missing_created_at"
    elif (
        _network_value(event.network) == NetworkType.JVZOO.value
        and not event.aff_commission
    ):
        skip_reason = "missing_payout"

    # Formato validado em 28/09: body é uma lista, campaign_id vazio (o
    # RedTrack resolve a campanha pelo clickid), created_at retroativo é
    # respeitado. A API não aceita status: a conversão entra como "other".
    conversion = {
        "campaign_id": "",
        "clickid": click_id,
        "type": REDTRACK_CONVERSION_TYPE,
        "payout": round(event.aff_commission or 0.0, 2),
        "created_at": created_at,
    }

    product = buygoods_product(event)
    if product:
        conversion["product"] = product

    return {
        "event_id": event_id,
        "network": _network_value(event.network),
        # Nome histórico (BuyGoods): é o order_id cru do payload da rede --
        # na BuyGoods o numérico, sequencial POR CONTA vendor (repete entre
        # contas), diferente do events.order_id global. Só informativo: a
        # chave única da fila é o event_order_id.
        "bg_order_id": str(payload.get("order_id") or event.order_id),
        "event_order_id": event.order_id,
        "conversion_type": REDTRACK_CONVERSION_TYPE,
        "click_id": click_id,
        "payload": conversion,
        "status": "skipped" if skip_reason else "pending",
        "skip_reason": skip_reason,
    }
