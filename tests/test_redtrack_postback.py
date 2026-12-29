import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../app")))

import httpx
import pytest

from app import worker
from app.repositories.database import DatabaseRepository
from services.redtrack_conversion_service import build_conversion_row
from tests.test_redtrack_conversions import _event

OK = {"status": 1, "message": "OK"}


class FakeClient:
    def __init__(self, row):
        self.row = row

    def table(self, _):
        return self

    def select(self, columns):
        self.columns = [c.strip() for c in columns.split(",")]
        return self

    def eq(self, *_):
        return self

    order = limit = eq

    def execute(self):
        row = {"attempts": 0, **self.row}
        return SimpleNamespace(data=[{c: row[c] for c in self.columns}])


class FakeDB:
    def __init__(self, row):
        self.row, self.sent, self.failed = row, [], []

    def fetch_pending_redtrack_conversions(self, limit):
        # Passa pelo select real: só devolve as colunas que o repositório pede.
        repo = DatabaseRepository.__new__(DatabaseRepository)
        repo.client = FakeClient(self.row)
        return repo.fetch_pending_redtrack_conversions(limit)

    def mark_redtrack_conversion_sent(self, queue_id, text):
        self.sent.append(queue_id)

    def mark_redtrack_conversion_failed(self, queue_id, attempts, error):
        self.failed.append(error)


def _run(monkeypatch, networks, network="BuyGoods", status=200, body=OK, subid4="h126t6w6ll"):
    row = {**build_conversion_row(_event(subid4=subid4), None), "id": "q1", "network": network}
    db, requests = FakeDB(row), []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, json=body)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        worker.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(
        worker,
        "get_settings",
        lambda: SimpleNamespace(
            redtrack_conversions_send_from="2026-09-28",
            redtrack_postback_network_set=frozenset(networks),
            redtrack_postback_url="https://rt.test/postback",
            redtrack_api_key="k",
            redtrack_user_id="u",
        ),
    )
    asyncio.run(worker.cron_send_redtrack_conversions({"db_repo": db}))
    assert len(requests) == 1  # nunca API e postback juntos
    return requests[0], db


def test_postback_leva_product(monkeypatch):
    request, db = _run(monkeypatch, ["BuyGoods"])
    assert request.method == "GET"
    assert dict(request.url.params) == {
        "clickid": "6ab9e90dedb37fb6aea7aaef",
        "type": "Purchase",
        "sum": "240.00",
        "product": "h126t6w6ll",
        "product13": "h126t6w6ll",
    }
    assert db.sent == ["q1"]


@pytest.mark.parametrize("subid4", ["", "{sub13}"])
def test_sem_subid4_continua_pela_api(monkeypatch, subid4):
    request, db = _run(monkeypatch, ["BuyGoods"], status=201, subid4=subid4)
    assert request.method == "POST"
    assert b"created_at" in request.content
    assert db.sent == ["q1"]


@pytest.mark.parametrize("networks, network", [([], "BuyGoods"), (["BuyGoods"], "JVZoo")])
def test_api_continua_igual(monkeypatch, networks, network):
    request, db = _run(monkeypatch, networks, network=network, status=201)
    assert request.method == "POST"
    assert request.url.path == "/conversions"
    assert b"product" not in request.content
    assert db.sent == ["q1"]


@pytest.mark.parametrize("status, body", [(200, {"status": 0}), (500, OK), (200, [])])
def test_postback_recusado_fica_pra_retry(monkeypatch, status, body):
    _, db = _run(monkeypatch, ["BuyGoods"], status=status, body=body)
    assert db.sent == [] and len(db.failed) == 1
