"""
JSON padronizado do carrinho abandonado pro webhook do Douglas
(settings.abandon_webhook_url). Mesmo formato pra todas as redes (BuyGoods,
DigiStore24, JVZoo, PagAmerican); o payload original da rede vai em `raw`.

Todo carrinho que chega entra na fila (abandon_webhook_queue), sem
roteamento por canal nem filtro de produto. O envio é do cron do worker.

Sem uuid do nosso banco (Douglas, 04/12: "é outro banco"): produto e rede
vão por nome, e o product_codename identifica o buylink do lado dele.
"""
from typing import Optional

from services.nuyu_service import _format_phone_e164, _split_name
from utils.formatters import country_to_alpha2


def build_payload(
    cart_data: dict,
    cart: dict,
    network: str,
    product_name: Optional[str] = None,
) -> dict:
    """
    cart_data: o que o EventProcessor gravou em abandoned_carts.
    cart: a linha devolvida pelo insert (created_at).
    """
    location = cart_data.get("location") or {}
    country = country_to_alpha2(location.get("country")) or ""
    phone_raw = str(cart_data.get("customer_phone") or "")
    first_name, last_name = _split_name(cart_data.get("customer_name"))

    return {
        "lead_type": "abandon",
        "network": network,
        "abandoned_at": cart.get("created_at") or "",
        "name": cart_data.get("customer_name") or "",
        "first_name": first_name,
        "last_name": last_name,
        "email": cart_data.get("customer_email") or "",
        # E.164 quando o número é válido (região = país do carrinho, US se
        # não vier); phone_raw é o que a rede mandou.
        "phone": _format_phone_e164(phone_raw, country or "US"),
        "phone_raw": phone_raw,
        "ip": cart_data.get("ipaddress") or "",
        "street": location.get("address") or "",
        "city": location.get("city") or "",
        "state": location.get("state") or "",
        "country": country,
        "product_codename": cart_data.get("product_codename") or "",
        "product_name": product_name or "",
        "raw": cart_data.get("payload") or {},
    }
