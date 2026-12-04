import asyncio
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../app")))

import httpx
import pytest
from services.event_processor import EventProcessor

from app import worker
from tests.test_aweber import ABANDON_BODY, BUYGOODS_ABANDON, DIGISTORE_ABANDON

JVZOO_ABANDON = {
    "product_id": 458160,
    "email": "jane@example.com",
    "customer_name": "Jane Doe",
    "product_name": "MatchaGlide",
    "phone_number": "+17189999990",
}


class FakeCheckout:
    product_id = "prod-1"
    checkout_id = "chk-1"


class FakeDB:
    def __init__(self, known_checkout=True):
        self.queued = []
        self.known_checkout = known_checkout

    def insert_abandoned_cart(self, cart_data):
        return {"id": "cart-1", "created_at": "2026-12-04T15:00:00+00:00"}

    def get_network_id(self, network):
        return f"net-{network.value}"

    def get_checkout_by_code(self, code, account_id=None):
        return FakeCheckout() if self.known_checkout else None

    def get_product_name(self, product_id):
        return "SodaHorsePeak" if product_id == "prod-1" else None

    def enqueue_abandon_webhook(self, abandoned_cart_id, network, payload):
        self.queued.append((abandoned_cart_id, network, payload))
        return {"id": "q-1"}


def _processor(db, enabled=True):
    return EventProcessor(db, nuyu_lead_enabled=False, abandon_webhook_enabled=enabled)


@pytest.mark.parametrize(
    "method, body, network, email",
    [
        ("process_buygoods_abandon_cart", BUYGOODS_ABANDON, "BuyGoods", "John.Smith@Example.com"),
        ("process_digistore24_abandon_cart", DIGISTORE_ABANDON, "DigiStore24", "Ana.Lima@Example.com"),
        ("process_jvzoo_abandon_cart", JVZOO_ABANDON, "JVZoo", "jane@example.com"),
        ("process_pagamerican_abandon_cart", ABANDON_BODY, "PagAmerican", "Jane.Doe@Example.com"),
    ],
)
def test_todo_carrinho_de_toda_rede_vai_pra_fila(method, body, network, email):
    db = FakeDB()
    assert asyncio.run(getattr(_processor(db), method)(dict(body)))
    assert len(db.queued) == 1
    cart_id, net, payload = db.queued[0]
    assert (cart_id, net) == ("cart-1", network)
    assert payload["lead_type"] == "abandon"
    assert payload["network"] == network
    assert payload["abandoned_at"] == "2026-12-04T15:00:00+00:00"
    assert payload["email"] == email
    assert payload["product_name"] == "SodaHorsePeak"
    assert not {"cart_id", "product_id", "checkout_id"} & payload.keys()
    assert payload["raw"]


def test_payload_buygoods_padronizado():
    db = FakeDB()
    asyncio.run(_processor(db).process_buygoods_abandon_cart(dict(BUYGOODS_ABANDON)))
    payload = db.queued[0][2]
    assert payload["name"] == "John Smith"
    assert (payload["first_name"], payload["last_name"]) == ("John", "Smith")
    assert payload["phone_raw"] == "5559876543"
    assert payload["country"] == "US"
    assert payload["ip"] == "8.8.4.4"
    assert payload["product_codename"] == "sohp_front_6b_fnn1"
    assert payload["raw"]["account_id"] == "13582"


def test_checkout_nao_cadastrado_entra_assim_mesmo():
    db = FakeDB(known_checkout=False)
    asyncio.run(_processor(db).process_digistore24_abandon_cart(dict(DIGISTORE_ABANDON)))
    payload = db.queued[0][2]
    assert payload["product_name"] == ""
    assert payload["product_codename"] == "753030"


def test_desligado_nao_enfileira():
    db = FakeDB()
    asyncio.run(_processor(db, enabled=False).process_buygoods_abandon_cart(dict(BUYGOODS_ABANDON)))
    assert db.queued == []


def test_falha_na_fila_nao_derruba_o_carrinho():
    class BrokenDB(FakeDB):
        def enqueue_abandon_webhook(self, *a):
            raise RuntimeError("boom")

    assert asyncio.run(_processor(BrokenDB()).process_jvzoo_abandon_cart(dict(JVZOO_ABANDON)))


# --- Envio (cron do worker) --------------------------------------------------


class QueueDB:
    def __init__(self, rows):
        self.rows = rows
        self.sent, self.failed = [], []

    def fetch_pending_abandon_webhooks(self, limit=100):
        return self.rows

    def mark_abandon_webhook_sent(self, queue_id):
        self.sent.append(queue_id)

    def mark_abandon_webhook_failed(self, queue_id, attempts, error):
        self.failed.append((queue_id, attempts, error))


def _run_cron(monkeypatch, db, url, handler, **extra):
    attrs = {
        "abandon_webhook_url": url,
        "abandon_webhook_supabase_key": "",
        "abandon_webhook_api_key": "",
        "abandon_webhook_origin": "",
        **extra,
    }
    monkeypatch.setattr(worker, "get_settings", lambda: type("S", (), attrs)())
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        worker.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    asyncio.run(worker.cron_send_abandon_webhooks({"db_repo": db}))


def test_cron_posta_json_e_marca_status(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        email = __import__("json").loads(request.content)["email"]
        return httpx.Response(200 if email == "ok@x.com" else 500, text="nope")

    db = QueueDB(
        [
            {"id": "a", "attempts": 0, "payload": {"email": "ok@x.com"}},
            {"id": "b", "attempts": 2, "payload": {"email": "bad@x.com"}},
        ]
    )
    _run_cron(monkeypatch, db, "https://douglas.example/hook", handler)
    assert [str(r.url) for r in seen] == ["https://douglas.example/hook"] * 2
    assert seen[0].headers["content-type"] == "application/json"
    assert db.sent == ["a"]
    assert db.failed == [("b", 2, "HTTP 500: nope")]


def test_cron_sem_url_nao_envia(monkeypatch):
    def handler(request):
        raise AssertionError("não devia postar")

    db = QueueDB([{"id": "a", "attempts": 0, "payload": {}}])
    _run_cron(monkeypatch, db, "", handler)
    assert db.sent == [] and db.failed == []


def test_cron_manda_headers_da_edge_function(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200)

    db = QueueDB([{"id": "a", "attempts": 0, "payload": {"email": "ok@x.com"}}])
    _run_cron(
        monkeypatch,
        db,
        "https://x.supabase.co/functions/v1/abandoned",
        handler,
        abandon_webhook_supabase_key="sb_pub",
        abandon_webhook_api_key="k123",
        abandon_webhook_origin="https://webhook.tigeroffers.com",
    )
    h = seen[0].headers
    assert h["authorization"] == "Bearer sb_pub"
    assert h["apikey"] == "sb_pub"
    assert h["x-api-key"] == "k123"
    assert h["origin"] == "https://webhook.tigeroffers.com"
    assert db.sent == ["a"]
