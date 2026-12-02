"""
Venda do SMS enfileirada pelo backend (EventProcessor), no lugar do antigo
trigger trg_enqueue_slicktext da events.
"""

import os
import sys
from types import SimpleNamespace
from uuid import uuid4

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../app")))

import pytest  # noqa: E402
from models.enums import ActionType, NetworkType  # noqa: E402
from models.schemas import NormalizedEvent  # noqa: E402
from repositories.database import DatabaseRepository  # noqa: E402
from services.event_processor import EventProcessor  # noqa: E402

PRODUCT_COM_LISTA = uuid4()
PRODUCT_SEM_LISTA = uuid4()
NETWORK_ID = uuid4()


def _event(**kw) -> NormalizedEvent:
    data = {
        "network": NetworkType.BUYGOODS,
        "network_id": NETWORK_ID,
        "order_id": "ORD-1",
        "action_type": ActionType.NEWORDER,
        "product_id": PRODUCT_COM_LISTA,
        "funnel_stage": "Purchase",
    }
    data.update(kw)
    return NormalizedEvent(**data)


# --- Critério: só venda front (mesmo de todos os canais) -----------------------


@pytest.mark.parametrize(
    "kw, entra",
    [
        ({}, True),
        ({"is_test": True}, False),
        ({"action_type": ActionType.REFUND}, False),
        # upsell/downsell/orderbump é o mesmo lead do front
        ({"funnel_stage": "Up1"}, False),
        ({"funnel_stage": "Orderbump"}, False),
        # vale o funnel_stage do checkout, não a flag de upsell da rede
        ({"funnel_stage": "Up1", "is_upsell": False}, False),
        # checkout não cadastrado: sem etapa, não manda
        ({"funnel_stage": None}, False),
    ],
)
def test_so_venda_front(kw, entra):
    assert EventProcessor._is_front_sale(_event(**kw)) is entra


# --- Gate de lista + enqueue ------------------------------------------------------


class FakeDB:
    def __init__(self):
        self.queued = []

    def has_slicktext_list(self, product_id, list_field):
        assert list_field == "approved_list_id"
        return product_id == PRODUCT_COM_LISTA

    def enqueue_slicktext_order(self, event_id, network_id):
        self.queued.append((event_id, network_id))
        return True


@pytest.mark.parametrize(
    "product_id, queued",
    [(PRODUCT_COM_LISTA, 1), (PRODUCT_SEM_LISTA, 0), (None, 1)],
)
def test_so_enfileira_produto_com_lista_de_venda(product_id, queued):
    db = FakeDB()
    EventProcessor(db, nuyu_lead_enabled=False)._enqueue_slicktext_order(
        _event(product_id=product_id), "ev-1"
    )
    assert len(db.queued) == queued
    if queued:
        assert db.queued[0] == ("ev-1", str(NETWORK_ID))


def test_sem_event_id_nao_enfileira():
    db = FakeDB()
    EventProcessor(db, nuyu_lead_enabled=False)._enqueue_slicktext_order(_event(), None)
    assert db.queued == []


def test_falha_no_enqueue_nao_derruba_a_venda():
    class Quebrado(FakeDB):
        def enqueue_slicktext_order(self, event_id, network_id):
            raise RuntimeError("supabase fora")

    EventProcessor(Quebrado(), nuyu_lead_enabled=False)._enqueue_slicktext_order(
        _event(), "ev-1"
    )


# --- DatabaseRepository.enqueue_slicktext_order -----------------------------------


class FakeQuery:
    def __init__(self, client, op=None, row=None):
        self.client, self.op, self.row = client, op, row

    def select(self, *_):
        return FakeQuery(self.client, "select")

    def insert(self, row):
        return FakeQuery(self.client, "insert", row)

    def eq(self, *_):
        return self

    def limit(self, *_):
        return self

    def execute(self):
        if self.op == "select":
            return SimpleNamespace(data=self.client.existing)
        if self.client.insert_error:
            raise self.client.insert_error
        self.client.inserted.append(self.row)
        return SimpleNamespace(data=[self.row])


class FakeClient:
    def __init__(self, existing=None, insert_error=None):
        self.existing = existing or []
        self.insert_error = insert_error
        self.inserted = []

    def table(self, name):
        assert name == "slicktext_sync_queue"
        return FakeQuery(self)


def _repo(client):
    repo = DatabaseRepository.__new__(DatabaseRepository)
    repo.client = client
    return repo


def test_insere_venda_nova():
    client = FakeClient()
    assert _repo(client).enqueue_slicktext_order("ev-1", "net-1")
    assert client.inserted == [
        {"lead_type": "neworder", "event_id": "ev-1", "network_id": "net-1"}
    ]


def test_venda_ja_na_fila_nao_duplica():
    # O cron troca o list_id da linha original: o unique parcial não segura
    client = FakeClient(existing=[{"id": "q-1"}])
    assert _repo(client).enqueue_slicktext_order("ev-1", "net-1")
    assert client.inserted == []


def test_conflito_de_unique_conta_como_enfileirada():
    # Durante o deploy o trigger antigo pode ter inserido antes
    erro = Exception("duplicate key")
    erro.code = "23505"
    assert _repo(FakeClient(insert_error=erro)).enqueue_slicktext_order("ev-1")


def test_outro_erro_retorna_false():
    assert not _repo(FakeClient(insert_error=Exception("boom"))).enqueue_slicktext_order(
        "ev-1"
    )


# --- process_event: só venda inserida (o trigger antigo era AFTER INSERT) ---------


class ProcessDB(FakeDB):
    def __init__(self, rpc_result):
        super().__init__()
        self.rpc_result = rpc_result

    def save_event_transaction(self, event, status):
        return self.rpc_result


@pytest.mark.parametrize(
    "rpc_result, queued",
    [
        ({"id": "ev-1", "inserted": True}, 1),
        ({"id": "ev-1", "inserted": False}, 0),  # reprocessamento: caiu no upsert
        ({"id": "ev-1"}, 1),  # RPC antiga, antes da migration
    ],
)
def test_process_event_so_enfileira_venda_inserida(rpc_result, queued):
    import asyncio

    db = ProcessDB(rpc_result)
    processor = EventProcessor(db, nuyu_lead_enabled=False)

    async def _noop(event):
        return None

    processor._enrich_affiliate = _noop
    processor._enrich_checkout = _noop
    processor.enqueue_redtrack_conversion = lambda event, event_id: None
    assert asyncio.run(processor.process_event(_event(is_test=True)))  # sem sales_status
    assert db.queued == []  # teste nunca entra

    assert asyncio.run(processor.process_event(_event()))
    assert len(db.queued) == queued
