"""
Roteamento de leads por canal (channels + lead_channel_rules), contrato em
docs/lead-channel-routing-contrato-backend.md.
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from uuid import uuid4

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../app")))

import pytest  # noqa: E402
from app import worker  # noqa: E402
from models.enums import ActionType, NetworkType  # noqa: E402
from models.schemas import CheckoutInfo, NormalizedEvent  # noqa: E402
from services.event_processor import EventProcessor  # noqa: E402
from services.lead_routing import (  # noqa: E402
    LeadContext,
    LeadRouter,
    Rule,
    pick_rule,
)

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
NET = str(uuid4())
NICHE_X = str(uuid4())
PROD_Y = str(uuid4())
PROD_Z = str(uuid4())
CHECKOUT = str(uuid4())

CH = {slug: f"ch-{slug}" for slug in ("email", "sms", "nuyu", "salesbound")}


def rule(channel="email", lead_type="neworder", **kw) -> dict:
    row = {
        "id": kw.pop("id", str(uuid4())),
        "channel_id": CH[channel],
        "lead_type": lead_type,
        "created_at": kw.pop("created_at", "2026-11-01T00:00:00+00:00"),
    }
    row.update(kw)
    return row


def seed(*extra) -> list[dict]:
    """Seed de go-live: abandon + neworder catch-all em cada canal."""
    rows = [rule(c, t, id=f"{c}-{t}") for c in CH for t in ("neworder", "abandon")]
    return rows + list(extra)


def channels(*inactive) -> list[dict]:
    return [{"id": i, "slug": s, "is_active": s not in inactive} for s, i in CH.items()]


def router(rules, chans=None, enabled=True) -> LeadRouter:
    return LeadRouter(lambda: (chans or channels(), rules), enabled=enabled)


def ctx(lead_type="neworder", **kw) -> LeadContext:
    base = dict(
        network_id=NET, niche_id=NICHE_X, product_id=PROD_Y, quantity=3,
        ticket="high", language="EN",
    )
    base.update(kw)
    return LeadContext(lead_type=lead_type, **base)


def pick(rows, lead_ctx):
    return pick_rule([Rule.from_row(r) for r in rows], lead_ctx, now=NOW)


# --- Match / especificidade --------------------------------------------------------


def test_catch_all_casa_tudo():
    assert pick([rule()], ctx()).lead_type == "neworder"


def test_lead_type_nao_se_mistura():
    assert pick([rule(lead_type="abandon")], ctx("neworder")) is None
    assert pick([rule(lead_type="neworder")], ctx("abandon")) is None


def test_mais_especifica_vence():
    pai = rule(id="pai", niche_id=NICHE_X)
    filho = rule(id="filho", niche_id=NICHE_X, product_id=PROD_Y)
    todos = rule(id="todos")
    assert pick([todos, pai, filho], ctx()).id == "filho"
    assert pick([todos, pai, filho], ctx(product_id=PROD_Z)).id == "pai"
    assert pick([todos, pai, filho], ctx(niche_id=str(uuid4()))).id == "todos"


def test_irmas_nao_conflitam():
    a = rule(id="a", niche_id=NICHE_X, product_id=PROD_Y)
    b = rule(id="b", niche_id=NICHE_X, product_id=PROD_Z)
    assert pick([a, b], ctx()).id == "a"
    assert pick([a, b], ctx(product_id=PROD_Z)).id == "b"
    assert pick([a, b], ctx(product_id=str(uuid4()))) is None


def test_desempate_priority_depois_created_at():
    a = rule(id="a", product_id=PROD_Y, priority=1, created_at="2026-01-01T00:00:00Z")
    b = rule(id="b", product_id=PROD_Y, priority=0, created_at="2026-06-01T00:00:00Z")
    assert pick([a, b], ctx()).id == "a"
    c = rule(id="c", product_id=PROD_Y, priority=1, created_at="2026-02-01T00:00:00Z")
    assert pick([a, b, c], ctx()).id == "c"


def test_lead_sem_valor_so_casa_regra_null():
    # Abandono sem checkout_id: sem potes/ticket/idioma
    sem_checkout = ctx("abandon", quantity=None, ticket=None, language=None)
    assert pick([rule(lead_type="abandon", quantity=3)], sem_checkout) is None
    assert pick([rule(lead_type="abandon")], sem_checkout) is not None


def test_idioma_e_ticket_sem_diferenciar_maiusculas():
    # events.lang vem "en"; checkouts.language "EN"
    assert pick([rule(language="EN", ticket="high")], ctx(language="en", ticket="HIGH"))


def test_potes_e_ids_comparam_por_valor():
    assert pick([rule(quantity=3, product_id=PROD_Y.upper())], ctx(quantity="3"))
    assert pick([rule(quantity=6)], ctx(quantity=3)) is None


@pytest.mark.parametrize(
    "kw, casa",
    [
        ({"is_active": False}, False),
        ({"starts_at": "2026-12-02T00:00:00Z"}, False),
        ({"ends_at": "2026-12-01T12:00:00Z"}, False),  # ends_at é exclusivo
        ({"starts_at": "2026-11-01T00:00:00Z", "ends_at": "2026-12-31T00:00:00Z"}, True),
    ],
)
def test_vigencia(kw, casa):
    assert (pick([rule(**kw)], ctx()) is not None) is casa


# --- LeadRouter -----------------------------------------------------------------------


def test_desligado_deixa_tudo_passar_sem_ler_regras():
    def loader():
        raise AssertionError("não devia ler regras")

    r = LeadRouter(loader, enabled=False)
    assert r.decide("email", ctx()).allowed


def test_seed_de_go_live_mantem_tudo_igual():
    r = router(seed())
    for canal in CH:
        for lead_type in ("neworder", "abandon"):
            assert r.decide(canal, ctx(lead_type)).allowed


def test_sem_regra_neworder_compra_nao_entra():
    r = router([rule(c, "abandon") for c in CH])
    d = r.decide("email", ctx("neworder"))
    assert not d.allowed and d.reason == "sem_regra"
    assert r.decide("email", ctx("abandon")).allowed


def test_canais_sao_independentes():
    # Nuyu só nicho X; email catch-all
    rows = [rule("email"), rule("nuyu", niche_id=NICHE_X)]
    r = router(rows)
    outro = ctx(niche_id=str(uuid4()))
    assert r.decide("email", outro).allowed
    assert not r.decide("nuyu", outro).allowed
    assert r.decide("nuyu", ctx()).allowed


def test_canal_inativo_ou_inexistente_nao_recebe():
    r = router(seed(), chans=channels("sms"))
    assert r.decide("sms", ctx()).reason == "canal_inativo"
    assert not r.decide("whatsapp", ctx()).allowed


def test_regras_com_cache_e_fail_open():
    calls = {"n": 0, "boom": False}
    clock = {"t": 0.0}

    def loader():
        calls["n"] += 1
        if calls["boom"]:
            raise RuntimeError("supabase fora")
        return channels(), [rule("email", "abandon")]

    r = LeadRouter(loader, enabled=True, ttl_seconds=60, clock=lambda: clock["t"])
    assert not r.decide("email", ctx()).allowed
    r.decide("email", ctx())
    assert calls["n"] == 1  # cache
    clock["t"] = 61
    calls["boom"] = True
    # Falhou a releitura: continua com a última boa
    assert not r.decide("email", ctx()).allowed

    # Nunca leu nada (tabelas ainda não existem): deixa passar
    nunca = LeadRouter(lambda: (_ for _ in ()).throw(RuntimeError("PGRST205")), enabled=True)
    d = nunca.decide("email", ctx())
    assert d.allowed and d.reason == "regras_indisponiveis"


# --- EventProcessor: compra ----------------------------------------------------------


class FakeDB:
    def __init__(self, rpc_result=None):
        self.rpc_result = rpc_result or {"id": "ev-1", "inserted": True}
        self.nuyu, self.aweber, self.sms = [], [], []
        self.carts = []
        self.salesbound = []

    # roteamento
    def get_checkout_routing_dims(self, checkout_id):
        if str(checkout_id) == CHECKOUT:
            return {"quantity": 3, "ticket": "high", "language": "EN"}
        return {}

    def get_product_niche_id(self, product_id):
        return NICHE_X if product_id else None

    # canais
    def save_event_transaction(self, event, status):
        return self.rpc_result

    def get_product_name(self, product_id):
        return "Produto"

    def enqueue_nuyu_lead(self, payload, abandoned_cart_id=None, event_id=None):
        self.nuyu.append(payload.get("lead_type"))
        return {"id": "n"}

    def get_aweber_list_ids(self, product_id):
        return {"neworder_list_id": "l-new", "abandon_list_id": "l-ab"}

    def enqueue_aweber_lead(self, lead_type, list_id, subscriber, **kw):
        self.aweber.append(lead_type)
        return {"id": "a"}

    def has_slicktext_list(self, product_id, field):
        return True

    def enqueue_slicktext_order(self, event_id, network_id):
        self.sms.append("neworder")
        return True

    def enqueue_slicktext_abandon(self, cart_id, network, payload):
        self.sms.append("abandon")
        return True

    def enqueue_sales_bound_lead(self, row):
        self.salesbound.append(row)
        return {"id": "sb"}

    # carrinho
    def get_network_id(self, network):
        return NET

    def get_checkout_by_code(self, code, account_id=None):
        return CheckoutInfo(checkout_id=CHECKOUT, product_id=PROD_Y)

    def insert_abandoned_cart(self, cart_data):
        self.carts.append(cart_data)
        return {"id": "cart-1", **cart_data}


def _event(**kw) -> NormalizedEvent:
    data = {
        "network": NetworkType.PAGAMERICAN,
        "network_id": NET,
        "order_id": "ORD-1",
        "action_type": ActionType.NEWORDER,
        "product_id": PROD_Y,
        "checkout_id": CHECKOUT,
        "customer_email": "jane@example.com",
        "lang": "en",
        "funnel_stage": "Purchase",
    }
    data.update(kw)
    return NormalizedEvent(**data)


def _processor(db, lead_router=None) -> EventProcessor:
    p = EventProcessor(db, aweber_enabled=True, lead_router=lead_router)

    async def _noop(event):
        return None

    p._enrich_affiliate = _noop
    p._enrich_checkout = _noop
    p.enqueue_redtrack_conversion = lambda event, event_id: None
    return p


def test_compra_com_seed_vai_pra_todos_os_canais():
    db = FakeDB()
    assert asyncio.run(_processor(db, router(seed())).process_event(_event()))
    assert (db.nuyu, db.aweber, db.sms) == (["neworder"], ["neworder"], ["neworder"])


def test_upsell_nao_vai_pra_nenhum_canal():
    db = FakeDB()
    for stage in ("Up1", "Orderbump", None):
        asyncio.run(_processor(db, router(seed())).process_event(_event(funnel_stage=stage)))
    assert (db.nuyu, db.aweber, db.sms) == ([], [], [])


def test_compra_sem_roteamento_igual_a_antes():
    db = FakeDB()
    asyncio.run(_processor(db).process_event(_event()))
    assert (db.nuyu, db.aweber, db.sms) == (["neworder"], ["neworder"], ["neworder"])


def test_compra_bloqueada_por_regra_em_um_canal():
    # Nuyu só pra outro produto; email e sms catch-all
    rows = [rule("email"), rule("sms"), rule("nuyu", product_id=PROD_Z)]
    db = FakeDB()
    asyncio.run(_processor(db, router(rows)).process_event(_event()))
    assert db.nuyu == [] and db.aweber == ["neworder"] and db.sms == ["neworder"]


def test_contexto_da_compra_usa_checkout_e_idioma_da_events():
    rows = [rule("email", quantity=3, ticket="high", language="EN", niche_id=NICHE_X)]
    db = FakeDB()
    p = _processor(db, router(rows))
    asyncio.run(p.process_event(_event()))
    assert db.aweber == ["neworder"]
    # Sem checkout: não casa regra de potes
    db2 = FakeDB()
    asyncio.run(_processor(db2, router(rows)).process_event(_event(checkout_id=None)))
    assert db2.aweber == []


def test_venda_reprocessada_nao_reenvia_em_nenhum_canal():
    db = FakeDB({"id": "ev-1", "inserted": False})
    asyncio.run(_processor(db, router(seed())).process_event(_event()))
    assert (db.nuyu, db.aweber, db.sms) == ([], [], [])


def test_falha_no_roteamento_deixa_passar():
    class Quebrado(FakeDB):
        def get_product_niche_id(self, product_id):
            raise RuntimeError("supabase fora")

    db = Quebrado()
    asyncio.run(_processor(db, router([])).process_event(_event()))
    assert db.nuyu == ["neworder"]


# --- EventProcessor: carrinho --------------------------------------------------------

_BG_CART = {
    "emailaddress": "jane@example.com",
    "name": "Jane",
    "phone": "+15550100199",
    "product_codename": "prod_front",
    "country": "US",
}


def test_carrinho_grava_checkout_id():
    db = FakeDB()
    asyncio.run(_processor(db).process_buygoods_abandon_cart(dict(_BG_CART)))
    assert db.carts[0]["checkout_id"] == CHECKOUT
    assert db.carts[0]["product_id"] == PROD_Y


def test_carrinho_com_seed_vai_pra_todos_os_canais():
    db = FakeDB()
    p = _processor(db, router(seed()))
    p.slicktext_abandon_enabled = True
    asyncio.run(p.process_buygoods_abandon_cart(dict(_BG_CART)))
    assert (db.nuyu, db.aweber, db.sms) == (["abandon"], ["abandon"], ["abandon"])


def test_carrinho_respeita_regra_por_canal():
    # SMS de abandono só pra 6 potes; o carrinho é de 3
    rows = [rule("email", "abandon"), rule("nuyu", "abandon"), rule("sms", "abandon", quantity=6)]
    db = FakeDB()
    p = _processor(db, router(rows))
    p.slicktext_abandon_enabled = True
    asyncio.run(p.process_buygoods_abandon_cart(dict(_BG_CART)))
    assert db.nuyu == ["abandon"] and db.aweber == ["abandon"] and db.sms == []


# --- SalesBound: JVZoo e BuyGoods enfileirados pelo processor -----------------------

_JVZ_IPN = {
    "ccustname": "Jane Doe",
    "ccustemail": "jane@example.com",
    "cproditem": "412345",
    "ctransaction": "SALE",
    "ctransreceipt": "AP-1",
    "cverify": "ABCDEF12",
}
_SB = frozenset({"JVZoo", "BuyGoods", "DigiStore24"})


def _sb_processor(db, lead_router=None, networks=_SB) -> EventProcessor:
    p = _processor(db, lead_router)
    p.sales_bound_networks = networks
    return p


def test_jvzoo_front_vai_pra_salesbound_com_payload_original():
    from urllib.parse import parse_qsl

    db = FakeDB()
    ev = _event(network=NetworkType.JVZOO, order_id="AP-1", payload=dict(_JVZ_IPN))
    asyncio.run(_sb_processor(db, router(seed())).process_event(ev))
    [row] = db.salesbound
    assert row["network"] == "JVZoo" and row["lead_type"] == "neworder"
    assert row["event_id"] == "ev-1" and row["order_id"] == "AP-1"
    assert row["content_type"] == "application/x-www-form-urlencoded"
    assert dict(parse_qsl(row["raw_body"])) == _JVZ_IPN


def test_salesbound_pula_upsell_postback_s2s_e_rede_desligada():
    db = FakeDB()
    p = _sb_processor(db, router(seed()))
    # upsell
    asyncio.run(p.process_event(_event(network=NetworkType.JVZOO, payload=dict(_JVZ_IPN), funnel_stage="Up1")))
    # postback S2S (GET), sem cverify
    asyncio.run(p.process_event(_event(network=NetworkType.JVZOO, payload={"transaction_id": "X"})))
    # reprocessada
    db_re = FakeDB({"id": "ev-1", "inserted": False})
    asyncio.run(_sb_processor(db_re).process_event(_event(network=NetworkType.JVZOO, payload=dict(_JVZ_IPN))))
    # rede sem URL (processor padrão de backfill)
    asyncio.run(_processor(db).process_event(_event(network=NetworkType.JVZOO, payload=dict(_JVZ_IPN))))
    # DigiStore24 tem IPN próprio
    asyncio.run(p.process_event(_event(network=NetworkType.DIGISTORE24, payload={"order_id": "D"})))
    assert db.salesbound == [] and db_re.salesbound == []


def test_salesbound_respeita_regra_do_canal():
    rows = [rule("salesbound", product_id=PROD_Z)]
    db = FakeDB()
    asyncio.run(_sb_processor(db, router(rows)).process_event(
        _event(network=NetworkType.BUYGOODS, payload={"order_id": "B1"})
    ))
    assert db.salesbound == []


def test_carrinho_buygoods_vai_pra_salesbound_em_latin1():
    db = FakeDB()
    cart = dict(_BG_CART, name="José Müller")
    asyncio.run(_sb_processor(db, router(seed())).process_buygoods_abandon_cart(cart))
    [row] = db.salesbound
    assert row["network"] == "BuyGoods" and row["lead_type"] == "abandon"
    assert row["abandoned_cart_id"] == "cart-1" and "event_id" not in row
    # Mesmo charset da rota (/buygoods/abandon decodifica iso-8859-1)
    assert "name=Jos%E9+M%FCller" in row["raw_body"]


def test_carrinho_buygoods_sem_url_nao_vai():
    db = FakeDB()
    asyncio.run(_sb_processor(db, networks=frozenset({"JVZoo"})).process_buygoods_abandon_cart(dict(_BG_CART)))
    assert db.salesbound == []


_DS_CART = {
    "order_id": "CART-123",
    "email": "jane@example.com",
    "first_name": "Jane",
    "last_name": "Müller",
    "phone_no": "+15550100199",
    "product_id": "775529",
}


def test_carrinho_digistore_vai_pra_salesbound():
    from urllib.parse import parse_qsl

    db = FakeDB()
    asyncio.run(_sb_processor(db, router(seed())).process_digistore24_abandon_cart(dict(_DS_CART)))
    [row] = db.salesbound
    assert row["network"] == "DigiStore24" and row["lead_type"] == "abandon"
    assert row["abandoned_cart_id"] == "cart-1"
    assert dict(parse_qsl(row["raw_body"].encode("latin-1").decode("ascii"))) == _DS_CART


def test_carrinho_digistore_respeita_regra_e_url():
    db = FakeDB()
    rows = [rule("salesbound", "abandon", product_id=PROD_Z)]
    asyncio.run(_sb_processor(db, router(rows)).process_digistore24_abandon_cart(dict(_DS_CART)))
    asyncio.run(_sb_processor(db, networks=frozenset({"BuyGoods"})).process_digistore24_abandon_cart(dict(_DS_CART)))
    assert db.salesbound == []


_JVZ_CART = {
    "product_id": 458160,
    "email": "jane@example.com",
    "customer_name": "Jane Doe",
    "product_name": "MatchaGlide",
    "product_description": "x",
    "product_image_url": "https://jvz-prod-assets.s3.amazonaws.com/x.png",
    "phone_number": "+17189999990",
}


def test_carrinho_jvzoo_vai_pra_todos_os_canais_com_json_original():
    import json

    db = FakeDB()
    p = _sb_processor(db, router(seed()))
    p.slicktext_abandon_enabled = True
    raw = (json.dumps(_JVZ_CART), "application/json")
    assert asyncio.run(p.process_jvzoo_abandon_cart(dict(_JVZ_CART), raw=raw))
    cart = db.carts[0]
    assert cart["product_codename"] == "458160"
    assert cart["customer_phone"] == "+17189999990"
    assert cart["product_id"] == PROD_Y and cart["checkout_id"] == CHECKOUT
    assert (db.nuyu, db.aweber, db.sms) == (["abandon"], ["abandon"], ["abandon"])
    [row] = db.salesbound
    assert row["network"] == "JVZoo" and row["lead_type"] == "abandon"
    assert (row["raw_body"], row["content_type"]) == raw


def test_carrinho_jvzoo_sem_url_salesbound_so_nao_vai_pra_ela():
    db = FakeDB()
    p = _sb_processor(db, router(seed()), networks=frozenset({"BuyGoods"}))
    asyncio.run(p.process_jvzoo_abandon_cart(dict(_JVZ_CART)))
    assert db.salesbound == [] and db.nuyu == ["abandon"]


def test_route_sales_bound_deixa_jvzoo_buygoods_passar_direto():
    repo = SBRepo(event=None)
    rows = [
        {"id": "q1", "network": "BuyGoods", "lead_type": "abandon", "created_at": None},
        {"id": "q2", "network": "DigiStore24", "lead_type": "abandon", "created_at": None},
    ]
    sent = worker.route_sales_bound_leads(repo, router([]), rows, 60, NOW)
    assert sent == rows and repo.skipped == []


# --- SalesBound: regra na hora do envio ---------------------------------------------


class SBRepo:
    def __init__(self, event=None):
        self.event = event
        self.skipped = []

    def get_event_routing_fields(self, event_id):
        return self.event

    def get_checkout_routing_dims(self, checkout_id):
        return FakeDB().get_checkout_routing_dims(checkout_id)

    def get_product_niche_id(self, product_id):
        return NICHE_X if product_id else None

    def get_network_id(self, network):
        assert network == NetworkType.DIGISTORE24
        return NET

    def mark_sales_bound_lead_skipped(self, queue_id, reason):
        self.skipped.append((queue_id, reason))


_EV = {
    "network_id": NET,
    "product_id": PROD_Y,
    "checkout_id": CHECKOUT,
    "lang": None,
    "funnel_stage": "Purchase",
    "is_test": False,
}


def _row(event_id="ev-1", minutes_ago=5):
    created = NOW - timedelta(minutes=minutes_ago)
    return {"id": "q1", "order_id": "ABC", "event_id": event_id, "created_at": created.isoformat()}


def _route(repo, rows, rules):
    return worker.route_sales_bound_leads(repo, router(rules), rows, 60, now=NOW)


def test_salesbound_seed_envia():
    repo = SBRepo(_EV)
    assert _route(repo, [_row()], seed()) == [_row()]
    assert repo.skipped == []


def test_salesbound_sem_regra_marca_skipped():
    repo = SBRepo(_EV)
    assert _route(repo, [_row()], [rule("salesbound", product_id=PROD_Z)]) == []
    assert repo.skipped == [("q1", "roteamento: sem_regra")]


def test_salesbound_espera_a_venda_ser_ligada():
    repo = SBRepo(None)
    assert _route(repo, [_row(event_id=None)], [rule("salesbound", product_id=PROD_Z)]) == []
    assert repo.skipped == []  # continua pending


def test_salesbound_sem_venda_depois_do_prazo_marca_skipped():
    # Sem a venda não dá pra saber se é front: não envia
    repo = SBRepo(None)
    velho = _row(event_id=None, minutes_ago=90)
    assert _route(repo, [velho], seed()) == []
    assert repo.skipped == [("q1", "sem_venda_ligada")]


@pytest.mark.parametrize("stage", ["Up1", "Dw1", "Orderbump", None])
def test_salesbound_upsell_marca_skipped(stage):
    repo = SBRepo({**_EV, "funnel_stage": stage})
    assert _route(repo, [_row()], seed()) == []
    assert repo.skipped == [("q1", f"nao_e_front ({stage or 'sem etapa'})")]


def test_salesbound_venda_teste_marca_skipped():
    repo = SBRepo({**_EV, "is_test": True})
    assert _route(repo, [_row()], seed()) == []
    assert repo.skipped == [("q1", "venda_teste")]


def test_salesbound_idioma_cai_no_checkout():
    repo = SBRepo(_EV)
    assert _route(repo, [_row()], [rule("salesbound", language="EN")]) == [_row()]
