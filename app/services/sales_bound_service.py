"""
Linhas da sales_bound_lead_queue para JVZoo e BuyGoods.

A DigiStore24 tem IPN próprio pra SalesBound, gravado cru pelo endpoint
/digistore24/salesbound. JVZoo e BuyGoods não têm: quem enfileira é o
EventProcessor, com o payload ORIGINAL da rede (o que a SalesBound recebia
direto da conta antes), re-codificado como form-urlencoded. Cada rede vai
pro endpoint próprio da level7labs (ver config.sales_bound_url_by_network).
"""

import json
from typing import Optional
from urllib.parse import urlencode

FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"
JSON_CONTENT_TYPE = "application/json"


def encode_payload(payload: dict, encoding: str = "utf-8") -> tuple[str, str]:
    """
    (raw_body, content_type) do payload da rede. raw_body é texto latin-1
    (1:1 com os bytes), igual ao do IPN da DigiStore24, pro cron mandar os
    mesmos bytes. Payload com valor aninhado (não veio de form) vai como JSON.
    """
    if any(isinstance(v, (dict, list)) for v in payload.values()):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return body.decode("latin-1"), JSON_CONTENT_TYPE
    pairs = [(k, "" if v is None else str(v)) for k, v in payload.items()]
    body = urlencode(pairs, encoding=encoding).encode("ascii")
    return body.decode("latin-1"), FORM_CONTENT_TYPE


def is_jvzoo_ipn(payload: dict) -> bool:
    """
    Só o JVZIPN (POST, com cverify) vai pra SalesBound. O postback S2S (GET,
    macros na query) é outro formato, que a SalesBound não recebia.
    """
    return bool(payload) and "cverify" in payload


def build_row(
    *,
    network: str,
    lead_type: str,
    payload: dict,
    encoding: str = "utf-8",
    event_id: Optional[str] = None,
    abandoned_cart_id: Optional[str] = None,
    order_id: Optional[str] = None,
    email: Optional[str] = None,
    phone: Optional[str] = None,
    product_id: Optional[str] = None,
    event: Optional[str] = None,
    raw: Optional[tuple[str, str]] = None,
) -> dict:
    """raw = (raw_body latin-1, content_type) do corpo original, quando há."""
    raw_body, content_type = raw or encode_payload(payload, encoding)

    def limpo(valor) -> Optional[str]:
        valor = str(valor or "").strip()
        return valor or None

    row = {
        "network": network,
        "lead_type": lead_type,
        "raw_body": raw_body,
        "content_type": content_type,
        "payload": payload,
        "order_id": limpo(order_id),
        "email": limpo(email),
        "phone": limpo(phone),
        "product_id": limpo(product_id),
        "event": limpo(event),
    }
    if event_id:
        row["event_id"] = str(event_id)
    if abandoned_cart_id:
        row["abandoned_cart_id"] = str(abandoned_cart_id)
    return row
