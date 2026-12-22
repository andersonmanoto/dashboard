"""Cota da SlickText no input em lote: espera a janela e não gasta tentativa."""

import asyncio

import httpx
import pytest

from app.scripts import sync_approved_orders as sao
from app.scripts.sync_approved_orders import SyncResult
from app.services import slicktext_input_service as svc
from app.services import slicktext_rate_limit as rl


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1000.0, "slept": []}

    async def sleep(seconds):
        state["slept"].append(seconds)
        state["now"] += seconds

    monkeypatch.setattr(rl.time, "monotonic", lambda: state["now"])
    monkeypatch.setattr(rl.asyncio, "sleep", sleep)
    return state


def _resp(status=200, remaining=None, reset=None, body=None):
    headers = {}
    if remaining is not None:
        headers["x-ratelimit-remaining"] = str(remaining)
    if reset is not None:
        headers["x-ratelimit-reset"] = str(reset)
    return httpx.Response(status, headers=headers, json=body or {})


def _sender(responses):
    async def send():
        return responses.pop(0)

    return send


def test_espera_a_janela_quando_chega_na_reserva(clock):
    limiter = rl.RateLimiter("77")
    send = _sender([_resp(remaining=rl.RESERVE, reset=20), _resp(remaining=479, reset=60)])

    async def run():
        await limiter.request(send)
        assert clock["slept"] == []
        await limiter.request(send)

    asyncio.run(run())
    assert clock["slept"] == [20 + rl.RESET_MARGIN_SECONDS]
    assert limiter.remaining == 479


def test_com_cota_nao_espera(clock):
    limiter = rl.RateLimiter("77")
    send = _sender([_resp(remaining=300, reset=20), _resp(remaining=299, reset=20)])

    async def run():
        await limiter.request(send)
        await limiter.request(send)

    asyncio.run(run())
    assert clock["slept"] == []


def test_resposta_fora_de_ordem_nao_aumenta_a_cota(clock):
    limiter = rl.RateLimiter("77")
    limiter._observe(_resp(remaining=100, reset=20))
    limiter._observe(_resp(remaining=103, reset=20))
    assert limiter.remaining == 100


def test_429_sem_header_espera_o_padrao_e_repete(clock):
    limiter = rl.RateLimiter("77")
    resp = asyncio.run(limiter.request(_sender([_resp(429), _resp(200)])))
    assert resp.status_code == 200
    assert clock["slept"] == [rl.DEFAULT_RESET_SECONDS + rl.RESET_MARGIN_SECONDS]


def test_429_repetido_desiste(clock):
    with pytest.raises(rl.RateLimitedError):
        asyncio.run(rl.RateLimiter("77").request(_sender([_resp(429), _resp(429)])))


def _patch_api(monkeypatch, responses):
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path.rsplit("/", 1)[-1]))
        return responses.pop(0)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        sao.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    return calls


def _sync(limiter):
    return asyncio.run(
        sao.sync_contact_to_slicktext(
            {"mobile_number": "+12025550123"}, "x", 5,
            api_key="k", brand_id="77", limiter=limiter,
        )
    )


def test_429_na_lista_repete_so_a_lista(clock, monkeypatch):
    calls = _patch_api(
        monkeypatch, [_resp(body={"contact_id": 9}), _resp(429, reset=5), _resp()]
    )
    assert _sync(rl.RateLimiter("77")) is SyncResult.SUCCESS
    assert [m for m, _ in calls] == ["POST"] * 3
    assert clock["slept"] == [5 + rl.RESET_MARGIN_SECONDS]


def test_429_persistente_vira_rate_limited_e_sem_limiter_segue_api_error(clock, monkeypatch):
    _patch_api(monkeypatch, [_resp(429, reset=5), _resp(429, reset=5), _resp(429)])
    assert _sync(rl.RateLimiter("77")) is SyncResult.RATE_LIMITED
    assert _sync(None) is SyncResult.API_ERROR


def _dest():
    return svc.Destination(
        account={"id": "a", "name": "n", "brand_id": "77", "api_key": "k"}, list_id="5"
    )


def test_rate_limited_nao_gasta_tentativa(monkeypatch):
    saved = []

    async def send_row(*_a):
        return svc.RowOutcome("retry", svc.ERR_SLICKTEXT_API, count_attempt=False)

    async def update_row(_db, _row, outcome, attempts):
        saved.append((outcome.status, attempts))

    async def events(*_a):
        return {}

    async def refresh(*_a):
        return None

    monkeypatch.setattr(svc, "send_row", send_row)
    monkeypatch.setattr(svc, "_update_row", update_row)
    monkeypatch.setattr(svc, "_fetch_events", events)
    monkeypatch.setattr(svc, "_refresh_status", refresh)
    row = {"input_id": "i", "event_id": "e", "attempts": svc.MAX_ATTEMPTS - 1}
    asyncio.run(svc._send_batch(None, [row], {"i": _dest()}, set()))
    assert saved == [("retry", svc.MAX_ATTEMPTS - 1)]


def test_rodada_para_quando_a_cota_so_volta_depois_do_prazo(monkeypatch):
    monkeypatch.setattr(rl, "_limiters", {})
    claims = []

    async def db():
        return None

    async def claim(_db):
        claims.append(1)
        return [{"input_id": "i"}]

    async def send_batch(_db, _rows, destinations, _stopped):
        destinations["i"] = _dest()
        rl.limiter_for("77")._observe(_resp(429, reset=55))

    monkeypatch.setattr(svc, "get_supabase", db)
    monkeypatch.setattr(svc, "_claim", claim)
    monkeypatch.setattr(svc, "_send_batch", send_batch)
    assert asyncio.run(svc.send_pending_rows(time_budget_seconds=40)) == 1
    assert len(claims) == 1
