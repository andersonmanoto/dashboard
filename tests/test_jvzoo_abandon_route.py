"""Rota /jvzoo/abandon: aceita JSON, form e GET; sem email só guarda na inbox."""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../app")))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.dependencies import get_event_processor  # noqa: E402
from app.routers import webhooks  # noqa: E402


class _Inbox:
    def __init__(self):
        self.rows = []

    def table(self, name):
        self.name = name
        return self

    def insert(self, row):
        self.rows.append(row)
        return self

    async def execute(self):
        return None


class _Proc:
    def __init__(self):
        self.calls = []

    async def process_jvzoo_abandon_cart(self, payload, raw=None):
        self.calls.append((payload, raw))
        return True


def _client(monkeypatch):
    inbox, proc = _Inbox(), _Proc()

    async def _get_inbox(settings):
        return inbox

    monkeypatch.setattr(webhooks, "get_inbox_supabase", _get_inbox)
    app = FastAPI()
    app.include_router(webhooks.router)
    settings = get_settings().model_copy(update={"webhook_secret": "tok"})
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_event_processor] = lambda: proc
    return TestClient(app), inbox, proc


def test_json(monkeypatch):
    client, inbox, proc = _client(monkeypatch)
    body = '{"product_id": "458160", "email": "a@b.com"}'
    r = client.post("/jvzoo/abandon/tok", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 200
    assert inbox.rows[0]["status"] == "abandon_captured"
    payload, raw = proc.calls[0]
    assert payload["product_id"] == "458160"
    assert raw == (body, "application/json")


def test_form_e_get(monkeypatch):
    client, inbox, proc = _client(monkeypatch)
    client.post("/jvzoo/abandon/tok", data={"email": "a@b.com", "product_id": "1"})
    client.get("/jvzoo/abandon/tok", params={"email": "c@d.com", "product_id": "2"})
    assert [c[0]["email"] for c in proc.calls] == ["a@b.com", "c@d.com"]
    assert proc.calls[1][1] is None


def test_sem_email_so_inbox(monkeypatch):
    client, inbox, proc = _client(monkeypatch)
    r = client.post("/jvzoo/abandon/tok", json={"product_id": "1"})
    assert r.json()["status"] == "ignored"
    assert len(inbox.rows) == 1 and proc.calls == []
