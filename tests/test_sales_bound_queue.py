"""Fila da SalesBound: IPN da DigiStore24 gravado cru e reenviado idêntico."""

import asyncio
import os
import sys
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../app")))

from app import worker  # noqa: E402
from app.routers.webhooks import sales_bound_queue_row  # noqa: E402

# Mesmo formato do IPN "Generic" (Orders by customers / Payment) que já chega
# no /digistore24/order-contact.
_FIELDS = {
    "event": "payment",
    "order_id": "ABC123XY",
    "product_id": "775529",
    "product_name": "AudiLeaf 6 Bottles",
    "email": "jane@example.com",
    "phone_no": "+1 555 010 0199",
    "first_name": "Jane",
    "last_name": "Müller",
    "amount_brutto": "294.00",
    "custom": "",
    "utm_source": "fb",
}
_BODY = urlencode(_FIELDS).encode("utf-8")
_CT = "application/x-www-form-urlencoded"


def test_linha_guarda_corpo_cru_byte_a_byte():
    row = sales_bound_queue_row(_BODY, _CT)
    assert row["raw_body"].encode("latin-1") == _BODY
    assert row["content_type"] == _CT


def test_linha_separa_campos_pra_consulta():
    row = sales_bound_queue_row(_BODY, _CT)
    assert row["order_id"] == "ABC123XY"
    assert row["email"] == "jane@example.com"
    assert row["phone"] == "+1 555 010 0199"
    assert row["event"] == "payment"
    assert row["product_id"] == "775529"
    assert row["payload"]["last_name"] == "Müller"
    assert row["payload"]["custom"] == ""


def test_telefone_do_ipn_generic_1_6():
    # IPN 1.6 real (SQZRJ7MV): sem phone_no, telefone em billing/address_phone_no
    body = urlencode({
        "order_id": "SQZRJ7MV",
        "address_mobile_no": "",
        "address_phone_no": "+491776902047",
        "billing_phone_no": "+491776902047",
        "buyer_address_phone_no": "+491776902047",
    }).encode("utf-8")
    assert sales_bound_queue_row(body, _CT)["phone"] == "+491776902047"


def test_linha_com_json():
    row = sales_bound_queue_row(b'{"order_id": "J1", "buyer_email": "a@b.com"}', "application/json")
    assert row["order_id"] == "J1"
    assert row["email"] == "a@b.com"


def test_criterio_de_entrega_igual_ao_da_digistore():
    assert worker.sales_bound_delivered(200, "OK")
    assert worker.sales_bound_delivered(200, " ok\n")
    assert not worker.sales_bound_delivered(200, "ERROR")
    assert not worker.sales_bound_delivered(500, "OK")


class _Repo:
    def __init__(self, rows):
        self.rows = rows
        self.sent = []
        self.failed = []

    def fetch_pending_sales_bound_leads(self, limit=50):
        return self.rows

    def mark_sales_bound_lead_sent(self, queue_id):
        self.sent.append(queue_id)

    def mark_sales_bound_lead_failed(self, queue_id, attempts, error):
        self.failed.append((queue_id, attempts, error))


def _run_cron(monkeypatch, repo, handler, url="https://salesbound.test/webhook.php"):
    monkeypatch.setattr(
        worker, "get_settings", lambda: SimpleNamespace(sales_bound_webhook_url=url)
    )
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        worker.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    asyncio.run(worker.cron_send_sales_bound_leads({"db_repo": repo}))


def test_cron_reenvia_o_mesmo_corpo_e_content_type(monkeypatch):
    row = sales_bound_queue_row(_BODY, _CT)
    repo = _Repo([{"id": "q1", "attempts": 0, **row}])
    recebidos = []

    def handler(request):
        recebidos.append(request)
        return httpx.Response(200, text="OK")

    _run_cron(monkeypatch, repo, handler)
    assert recebidos[0].method == "POST"
    assert recebidos[0].content == _BODY
    assert recebidos[0].headers["content-type"] == _CT
    assert repo.sent == ["q1"] and repo.failed == []


def test_cron_sem_ok_marca_falha(monkeypatch):
    repo = _Repo([{"id": "q1", "attempts": 2, **sales_bound_queue_row(_BODY, _CT)}])
    _run_cron(monkeypatch, repo, lambda r: httpx.Response(200, text="invalid"))
    assert repo.sent == []
    assert repo.failed == [("q1", 2, "HTTP 200: invalid")]


def test_cron_sem_url_nao_envia(monkeypatch):
    repo = _Repo([{"id": "q1", "attempts": 0, **sales_bound_queue_row(_BODY, _CT)}])

    def handler(request):
        raise AssertionError("não devia chamar a SalesBound")

    _run_cron(monkeypatch, repo, handler, url="")
    assert repo.sent == [] and repo.failed == []
