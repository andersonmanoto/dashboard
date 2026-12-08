"""HelpGrid: só carrinho JVZoo de produto com conta; cron só aceita {"message":"OK"}."""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../app")))

import httpx
from services.event_processor import EventProcessor

from app import worker
from tests.test_aweber import BUYGOODS_ABANDON

JVZOO_ABANDON = {
    "product_id": "462531",
    "email": "jane@example.com",
    "customer_name": "Jane Doe",
    "product_name": "HoneyCog - 3 Bottles",
    "product_description": "desc",
    "product_image_url": "https://img/x.png",
    "phone_number": "+17189999990",
}

URL = "https://abandonedcart.helpgrid.com/abc?a=14307"


class FakeCheckout:
    product_id = "prod-1"
    checkout_id = "chk-1"


class FakeDB:
    def __init__(self, known_checkout=True, account=True):
        self.queued = []
        self.known_checkout = known_checkout
        self.account = account

    def insert_abandoned_cart(self, cart_data):
        return {"id": "cart-1", "created_at": "2026-12-08T15:00:00+00:00"}

    def get_network_id(self, network):
        return f"net-{network.value}"

    def get_checkout_by_code(self, code, account_id=None):
        return FakeCheckout() if self.known_checkout else None

    def get_helpgrid_account(self, product_id):
        assert product_id == "prod-1"
        return {"id": "hg-1", "name": "HoneyCog", "abandon_url": URL + "\n"} if self.account else None

    def enqueue_helpgrid_lead(self, row):
        self.queued.append(row)
        return {"id": "q-1"}


def _processor(db, enabled=True):
    return EventProcessor(db, nuyu_lead_enabled=False, helpgrid_enabled=enabled)


def test_carrinho_jvzoo_vai_cru_pra_url_do_produto():
    db = FakeDB()
    assert asyncio.run(_processor(db).process_jvzoo_abandon_cart(dict(JVZOO_ABANDON)))
    assert db.queued == [
        {
            "lead_type": "abandon",
            "helpgrid_account_id": "hg-1",
            "url": URL,
            "email": "jane@example.com",
            "payload": JVZOO_ABANDON,
            "abandoned_cart_id": "cart-1",
        }
    ]


def test_produto_sem_conta_nao_entra():
    db = FakeDB(account=False)
    assert asyncio.run(_processor(db).process_jvzoo_abandon_cart(dict(JVZOO_ABANDON)))
    assert db.queued == []


def test_checkout_nao_cadastrado_nao_entra():
    db = FakeDB(known_checkout=False)
    assert asyncio.run(_processor(db).process_jvzoo_abandon_cart(dict(JVZOO_ABANDON)))
    assert db.queued == []


def test_desligado_nao_enfileira():
    db = FakeDB()
    asyncio.run(_processor(db, enabled=False).process_jvzoo_abandon_cart(dict(JVZOO_ABANDON)))
    assert db.queued == []


def test_outras_redes_nao_vao_pra_helpgrid():
    db = FakeDB()
    asyncio.run(_processor(db).process_buygoods_abandon_cart(dict(BUYGOODS_ABANDON)))
    assert db.queued == []


def test_falha_na_fila_nao_derruba_o_carrinho():
    class BrokenDB(FakeDB):
        def enqueue_helpgrid_lead(self, row):
            raise RuntimeError("boom")

    assert asyncio.run(_processor(BrokenDB()).process_jvzoo_abandon_cart(dict(JVZOO_ABANDON)))


# --- Envio (cron do worker) --------------------------------------------------


class QueueDB:
    def __init__(self, rows):
        self.rows = rows
        self.sent, self.failed = [], []

    def fetch_pending_helpgrid_leads(self, limit=100):
        return self.rows

    def mark_helpgrid_lead_sent(self, queue_id):
        self.sent.append(queue_id)

    def mark_helpgrid_lead_failed(self, queue_id, attempts, error):
        self.failed.append((queue_id, attempts, error))


def test_cron_so_ok_conta_como_enviado(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        email = json.loads(request.content)["email"]
        if email == "ok@x.com":
            return httpx.Response(200, json={"message": "OK"})
        if email == "invalid@x.com":
            return httpx.Response(200, json={"message": "Invalid data"})
        return httpx.Response(502, text="bad gateway")

    db = QueueDB(
        [
            {"id": "a", "attempts": 0, "url": URL, "payload": {"email": "ok@x.com"}},
            {"id": "b", "attempts": 1, "url": URL, "payload": {"email": "invalid@x.com"}},
            {"id": "c", "attempts": 4, "url": URL, "payload": {"email": "down@x.com"}},
        ]
    )
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        worker.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    asyncio.run(worker.cron_send_helpgrid_leads({"db_repo": db}))

    assert [str(r.url) for r in seen] == [URL] * 3
    assert seen[0].headers["content-type"] == "application/json"
    assert db.sent == ["a"]
    assert db.failed == [
        ("b", 1, 'HTTP 200: {"message":"Invalid data"}'),
        ("c", 4, "HTTP 502: bad gateway"),
    ]


def test_helpgrid_delivered():
    assert worker.helpgrid_delivered(200, '{"message":"OK"}')
    assert not worker.helpgrid_delivered(200, '{"message":"Invalid data"}')
    assert not worker.helpgrid_delivered(200, "OK")
    assert not worker.helpgrid_delivered(500, '{"message":"OK"}')
