import asyncio
import json
from datetime import datetime, timedelta
from functools import partial, wraps
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from arq.connections import RedisSettings
from arq import cron, func
from loguru import logger
from concurrent.futures import ThreadPoolExecutor

from app.config import get_settings
from app.models.enums import PAGAMERICAN_ABANDON_EVENT, NetworkType
from app.repositories.database import DatabaseRepository
from app.services.event_processor import EventProcessor
from app.services.jvzoo_ipn import cverify as jvzoo_cverify
from app.services.lead_routing import (
    CHANNEL_SALESBOUND,
    LEAD_ABANDON,
    LEAD_NEWORDER,
    LeadContext,
    LeadRouter,
)
from app.services.aweber_service import AWeberAPI, AWeberAPIError
from app.services.normalizer import PayloadNormalizer
from app.services.redtrack_creative_service import RedTrackCreativeSync
from app.services.redtrack_service import RedTrackAPI, RedTrackAPIError
from app.services.slack_service import SlackService
from app.services.slicktext_service import (
    AbandonOutcome,
    process_slicktext_sync_task,
)

from app.scripts.sync_approved_orders import fetch_pending_ids, process_single_item
from app.services import slicktext_input_service


async def task_process_webhook(
    ctx, network_str: str, payload: dict, inbox_id: str | None = None
):
    logger.info(f"Job iniciado | Network={network_str} | Inbox={inbox_id}")

    db_repo: DatabaseRepository = ctx["db_repo"]
    processor: EventProcessor = ctx["processor"]
    normalizer: PayloadNormalizer = ctx["normalizer"]

    try:
        if inbox_id:
            db_repo.update_inbox_status(inbox_id, "processing")

        # Converte string → Enum
        try:
            network = NetworkType(network_str)
        except ValueError:
            raise ValueError(f"Rede desconhecida: {network_str}")

        # Checkout abandonado da PagAmerican não é uma transação financeira
        # (sem action_type/order_id nossos) -- desvia do normalize()/
        # process_event() antes de chegar lá, igual ao fluxo de abandono da
        # BuyGoods (que tem rota própria em vez de passar pelo normalizer).
        if (
            network == NetworkType.PAGAMERICAN
            and payload.get("_pa_event") == PAGAMERICAN_ABANDON_EVENT
        ):
            # SMS (SlickText): o processor enfileira o carrinho na
            # slicktext_sync_queue; cron_send_slicktext_abandons envia.
            success = await processor.process_pagamerican_abandon_cart(payload)
            log_id = payload.get("abandonedSaleUcode", "")
        else:
            normalized_event = normalizer.normalize(network, payload)
            success = await processor.process_event(normalized_event)
            log_id = normalized_event.order_id

        if inbox_id:
            status = "processed" if success else "processed_with_ignored"
            msg = None if success else "Ignored/Duplicate/Cancel"
            db_repo.update_inbox_status(inbox_id, status, msg)

        logger.info(f"Job finalizado | Order={log_id}")

    except ValueError as e:
        logger.warning(
            f"Job abortado (Dados Inválidos) | Inbox={inbox_id} | Motivo: {e}"
        )

        if inbox_id:
            db_repo.update_inbox_status(inbox_id, "failed", str(e))

        return

    except Exception as e:
        logger.exception(f"Falha Crítica no Job | Inbox={inbox_id}")

        if inbox_id:
            db_repo.update_inbox_status(inbox_id, "failed", str(e))

        raise


# Ritmo dos crons de lead: carrinho abandonado sai todo minuto, compra
# aprovada (neworder) a cada 5 minutos. Nuyu, AWeber e SalesBound têm uma
# fila só pros dois tipos, então o cron delas roda todo minuto e só inclui
# venda quando passou o intervalo (marca no Redis, ver neworder_due).
NEWORDER_INTERVAL_SECONDS = 5 * 60
EVERY_MINUTE = set(range(60))
EVERY_5_MINUTES = set(range(0, 60, 5))


def single_run(name: str, ttl: int):
    """
    Impede que um cron atropele a rodada anterior dele mesmo: o cron() do
    ARQ (unique) só evita duplicar o MESMO horário, não que a rodada das
    10:01 ainda esteja rodando quando chega a das 10:02. Lock no Redis com
    SET NX + EX: se a anterior ainda segura, esta rodada é pulada (a
    próxima pega). O ttl cobre o timeout do cron, então um worker morto no
    meio não trava o canal pra sempre. Sem redis no ctx (testes), roda direto.
    """

    def decorator(fn):
        @wraps(fn)
        async def wrapper(ctx, *args, **kwargs):
            redis = ctx.get("redis")
            if redis is None:
                return await fn(ctx, *args, **kwargs)
            key = f"cron:lock:{name}"
            token = uuid4().hex
            if not await redis.set(key, token, nx=True, ex=ttl):
                logger.info(f"Cron {name}: rodada anterior ainda em andamento, pulando.")
                return None
            try:
                return await fn(ctx, *args, **kwargs)
            finally:
                try:
                    if await redis.get(key) in (token, token.encode()):
                        await redis.delete(key)
                except Exception:
                    logger.warning(f"Cron {name}: falha ao soltar o lock (expira sozinho).")

        return wrapper

    return decorator


async def neworder_due(ctx, channel: str) -> bool:
    """
    Se esta rodada também envia compra aprovada. Marca no Redis com
    validade de 4min30s: com os crons disparando no segundo 0, a venda sai
    de 5 em 5 minutos, e se uma rodada for pulada (lock) a seguinte pega a
    venda em vez de esperar mais 5 minutos. Sem redis (testes): sempre.
    """
    redis = ctx.get("redis")
    if redis is None:
        return True
    key = f"cron:neworder_sent:{channel}"
    return bool(await redis.set(key, "1", nx=True, ex=NEWORDER_INTERVAL_SECONDS - 30))


def _lead_types(include_neworder: bool) -> list[str] | None:
    """None = venda e abandono; senão só abandono."""
    return None if include_neworder else [LEAD_ABANDON]


async def task_sync_slicktext_item(ctx, queue_id: str):
    """
    Job individual: processa UM item da fila de sincronização com o SlickText.
    Roda isolado com o timeout padrão do worker (job_timeout), então um item
    lento ou com erro não derruba o lote inteiro nem os outros itens.
    """
    logger.info(f"Sincronizando item da fila SlickText | queue_id={queue_id}")
    try:
        # 👉 A chamada foi corrigida para usar o await diretamente
        await process_single_item(queue_id)
        logger.info(f"Item {queue_id} processado.")
    except Exception:
        logger.exception(f"Falha ao processar item {queue_id} da fila SlickText")
        raise


async def startup(ctx):
    logger.info("Inicializando Worker ARQ...")
    settings = get_settings()

    executor = ThreadPoolExecutor(max_workers=40, thread_name_prefix="worker-io")
    asyncio.get_event_loop().set_default_executor(executor)
    ctx["executor"] = executor  # guarda pra fechar no shutdown

    db_repo = DatabaseRepository(settings)
    slack = SlackService(settings, db_repo)
    db_repo.load_networks_cache()

    ctx["db_repo"] = db_repo
    ctx["normalizer"] = PayloadNormalizer()
    lead_router = LeadRouter(
        db_repo.fetch_lead_routing_config,
        enabled=settings.lead_routing_enabled,
    )
    ctx["lead_router"] = lead_router
    ctx["processor"] = EventProcessor(
        db_repo,
        slack_service=slack,
        redtrack_send_from=settings.redtrack_conversions_send_from,
        redtrack_excluded_product_ids=settings.redtrack_conversions_excluded_product_id_set,
        redtrack_networks=settings.redtrack_conversions_network_set,
        aweber_enabled=settings.aweber_enabled,
        slicktext_abandon_enabled=True,
        lead_router=lead_router,
        sales_bound_networks=settings.sales_bound_enqueue_networks,
        abandon_webhook_enabled=True,
        helpgrid_abandon_url=settings.helpgrid_abandon_url,
        helpgrid_sale_url=settings.helpgrid_sale_queue_url,
    )

    logger.info("Worker pronto e conectado ao Redis.")


async def shutdown(ctx):
    logger.info("Desligando Worker...")

    executor = ctx.get("executor")
    if executor:
        executor.shutdown(wait=False)

    try:
        redis = ctx.get("redis")
        if redis:
            await redis.close()
    except Exception:
        pass


async def cron_sync_slicktext_approved(ctx):
    """
    Executado automaticamente pelo ARQ cron.
    NÃO processa nada aqui — só busca os IDs pendentes e enfileira um job
    individual por item (task_sync_slicktext_item). Isso mantém o cron
    rápido (sem chamadas HTTP externas) e deixa o ARQ paralelizar o
    processamento real respeitando max_jobs, com timeout por item.
    """
    redis = ctx["redis"]

    pending_ids = await fetch_pending_ids(limit=15)

    if not pending_ids:
        logger.info("Nada pendente na fila de Compras Aprovadas.")
        return

    for queue_id in pending_ids:
        await redis.enqueue_job("task_sync_slicktext_item", queue_id)

    logger.info(
        f"{len(pending_ids)} item(ns) enfileirado(s) para sincronização com o SlickText."
    )


@single_run("nuyu", ttl=90)
async def cron_send_nuyu_leads(ctx):
    """
    Lê a fila nuyu_lead_queue (leads de neworder/abandon já montados
    pelo EventProcessor) e faz o POST de verdade pra Nuyu (webhook do Zapier que repassa
    pra Nuyu). Mantém o
    caminho do webhook/carrinho rápido -- a chamada HTTP externa acontece
    só aqui, isolada, com retry via reprocessamento no próximo tick.
    """
    db_repo: DatabaseRepository = ctx["db_repo"]
    settings = get_settings()

    include_neworder = await neworder_due(ctx, "nuyu")
    pending = await asyncio.to_thread(
        db_repo.fetch_pending_nuyu_leads,
        limit=50,
        lead_types=_lead_types(include_neworder),
    )
    if not pending:
        return

    if not settings.nuyu_webhook_url:
        logger.warning(
            f"NUYU_WEBHOOK_URL vazio: {len(pending)} lead(s) parado(s) na nuyu_lead_queue."
        )
        return

    async with httpx.AsyncClient(timeout=15.0) as client:
        for row in pending:
            queue_id = row["id"]
            attempts = row.get("attempts", 0)
            try:
                response = await client.post(
                    settings.nuyu_webhook_url, json=row["payload"]
                )
                if response.status_code == 200:
                    await asyncio.to_thread(db_repo.mark_nuyu_lead_sent, queue_id)
                    payload = row.get("payload") or {}
                    logger.info(
                        f"Lead enviado à Nuyu | lead_type={payload.get('lead_type')} "
                        f"| order_id={payload.get('order_id') or 'N/A'} "
                        f"| email={payload.get('email')} | queue_id={queue_id}"
                    )
                else:
                    error = f"HTTP {response.status_code}: {response.text[:200]}"
                    logger.warning(f"Nuyu (Zapier) recusou o lead {queue_id}: {error}")
                    await asyncio.to_thread(
                        db_repo.mark_nuyu_lead_failed, queue_id, attempts, error
                    )
            except httpx.RequestError as exc:
                logger.warning(f"Erro de rede ao enviar lead da Nuyu {queue_id}: {exc}")
                await asyncio.to_thread(
                    db_repo.mark_nuyu_lead_failed, queue_id, attempts, str(exc)
                )

    logger.info(f"{len(pending)} lead(s) processado(s) pra Nuyu.")


def abandon_webhook_headers(settings) -> dict:
    """Headers da Edge Function do Douglas; os vazios não vão."""
    headers = {}
    supabase_key = (settings.abandon_webhook_supabase_key or "").strip()
    if supabase_key:
        headers["Authorization"] = f"Bearer {supabase_key}"
        headers["apikey"] = supabase_key
    api_key = (settings.abandon_webhook_api_key or "").strip()
    if api_key:
        headers["X-API-Key"] = api_key
    origin = (settings.abandon_webhook_origin or "").strip()
    if origin:
        headers["Origin"] = origin
    return headers


@single_run("abandon_webhook", ttl=120)
async def cron_send_abandon_webhooks(ctx):
    """
    Lê a abandon_webhook_queue (todo carrinho abandonado, JSON padronizado)
    e faz o POST pro webhook do Douglas. 2xx = enviado; o resto volta pra
    fila até 5 tentativas. Sem URL a fila só acumula.
    """
    settings = get_settings()
    url = (settings.abandon_webhook_url or "").strip()
    db_repo: DatabaseRepository = ctx["db_repo"]

    pending = await asyncio.to_thread(db_repo.fetch_pending_abandon_webhooks, limit=100)
    if not pending:
        return
    if not url:
        logger.info(
            f"ABANDON_WEBHOOK_URL vazio: {len(pending)}+ carrinho(s) parado(s) na "
            "abandon_webhook_queue."
        )
        return

    headers = abandon_webhook_headers(settings)
    async with httpx.AsyncClient(timeout=15.0) as client:
        for row in pending:
            queue_id = row["id"]
            attempts = row.get("attempts", 0)
            payload = row.get("payload") or {}
            try:
                response = await client.post(url, json=payload, headers=headers)
                if 200 <= response.status_code < 300:
                    await asyncio.to_thread(db_repo.mark_abandon_webhook_sent, queue_id)
                    logger.info(
                        f"Abandono enviado ao webhook | {payload.get('network')} "
                        f"| email={payload.get('email')} | queue_id={queue_id}"
                    )
                else:
                    error = f"HTTP {response.status_code}: {response.text[:200]}"
                    logger.warning(f"Webhook de abandono recusou {queue_id}: {error}")
                    await asyncio.to_thread(
                        db_repo.mark_abandon_webhook_failed, queue_id, attempts, error
                    )
            except httpx.RequestError as exc:
                logger.warning(f"Erro de rede no webhook de abandono {queue_id}: {exc}")
                await asyncio.to_thread(
                    db_repo.mark_abandon_webhook_failed, queue_id, attempts, str(exc)
                )

    logger.info(f"{len(pending)} carrinho(s) processado(s) pro webhook de abandono.")


def helpgrid_delivered(status_code: int, text: str) -> bool:
    """
    A HelpGrid responde 200 até pra payload inválido ({"message":"Invalid
    data"}); só {"message":"OK"} é entrega de verdade.
    """
    if not 200 <= status_code < 300:
        return False
    try:
        return str(json.loads(text).get("message", "")).strip().upper() == "OK"
    except (ValueError, AttributeError):
        return False


def helpgrid_sale_form(payload: dict, secret_key: str) -> dict:
    """
    Venda pra HelpGrid: o JVZIPN cru em form (como a JVZoo manda), com o
    cverify refeito com a secret key da HelpGrid. Testado em 10/12: assinado
    assim volta {"message":"OK"}; sem assinatura certa, 403 "Verification
    failed". Valor não-texto vai como JSON (ex.: transactionPayouts).
    """
    form = {
        key: json.dumps(value) if isinstance(value, (dict, list)) else ("" if value is None else str(value))
        for key, value in payload.items()
        if key != "cverify"
    }
    form["cverify"] = jvzoo_cverify(form, secret_key)
    return form


@single_run("helpgrid_leads", ttl=120)
async def cron_send_helpgrid_leads(ctx):
    """
    Lê a helpgrid_lead_queue (só JVZoo) e faz o POST na URL gravada na linha:
    abandono = JSON cru da JVZoo; venda (neworder) = JVZIPN em form, assinado
    com a secret da HelpGrid. Só {"message":"OK"} conta como enviado; o resto
    volta pra fila até 5 tentativas.
    """
    db_repo: DatabaseRepository = ctx["db_repo"]
    secret_key = get_settings().helpgrid_secret_key.strip()
    pending = await asyncio.to_thread(db_repo.fetch_pending_helpgrid_leads, limit=100)
    if not pending:
        return

    async with httpx.AsyncClient(timeout=15.0) as client:
        for row in pending:
            queue_id = row["id"]
            attempts = row.get("attempts", 0)
            try:
                payload = row.get("payload") or {}
                if row.get("lead_type") == "neworder":
                    if not secret_key:
                        await asyncio.to_thread(
                            db_repo.mark_helpgrid_lead_failed,
                            queue_id,
                            attempts,
                            "HELPGRID_SECRET_KEY não configurada",
                        )
                        continue
                    response = await client.post(
                        row["url"], data=helpgrid_sale_form(payload, secret_key)
                    )
                else:
                    response = await client.post(row["url"], json=payload)
                if helpgrid_delivered(response.status_code, response.text):
                    await asyncio.to_thread(db_repo.mark_helpgrid_lead_sent, queue_id)
                    logger.info(
                        f"Lead enviado pra HelpGrid | email={row.get('email')} "
                        f"| queue_id={queue_id}"
                    )
                else:
                    error = f"HTTP {response.status_code}: {response.text[:200]}"
                    logger.warning(f"HelpGrid recusou {queue_id}: {error}")
                    await asyncio.to_thread(
                        db_repo.mark_helpgrid_lead_failed, queue_id, attempts, error
                    )
            except httpx.RequestError as exc:
                logger.warning(f"Erro de rede na HelpGrid {queue_id}: {exc}")
                await asyncio.to_thread(
                    db_repo.mark_helpgrid_lead_failed, queue_id, attempts, str(exc)
                )

    logger.info(f"{len(pending)} lead(s) processado(s) pra HelpGrid.")


def sales_bound_delivered(status_code: int, text: str, network: str = "DigiStore24") -> bool:
    """
    DigiStore24: mesmo critério do IPN dela, 2xx e o texto "OK". JVZoo e
    BuyGoods não esperam texto nenhum (a JVZoo nem faz retry): basta 2xx.
    """
    if not 200 <= status_code < 300:
        return False
    if network == "DigiStore24":
        return text.strip().upper() == "OK"
    return True


def _parse_created_at(value) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=ZoneInfo("UTC"))


def sales_bound_context(
    db_repo: DatabaseRepository, row: dict, wait_minutes: int, now: datetime
) -> LeadContext | str | None:
    """
    Contexto de roteamento do IPN da SalesBound. Devolve:
      - None: ainda espera a venda (IPN cru pode chegar antes do postback;
        enquanto a linha não tem event_id, ligado por trigger, espera até
        `wait_minutes`);
      - str: motivo pra pular (sem venda depois do prazo, venda que não é
        front -- upsell é o mesmo lead -- ou teste);
      - LeadContext: venda front, segue pras regras do canal.
    """
    event = db_repo.get_event_routing_fields(row["event_id"]) if row.get("event_id") else None
    if not event:
        created_at = _parse_created_at(row.get("created_at"))
        if created_at and now - created_at < timedelta(minutes=wait_minutes):
            return None
        return "sem_venda_ligada"
    if event.get("is_test"):
        return "venda_teste"
    if event.get("funnel_stage") != "Purchase":
        return f"nao_e_front ({event.get('funnel_stage') or 'sem etapa'})"
    dims = db_repo.get_checkout_routing_dims(event.get("checkout_id"))
    return LeadContext(
        lead_type=LEAD_NEWORDER,
        network_id=event.get("network_id"),
        niche_id=db_repo.get_product_niche_id(event.get("product_id")),
        product_id=event.get("product_id"),
        quantity=dims.get("quantity"),
        ticket=dims.get("ticket"),
        language=(event.get("lang") or "").strip() or dims.get("language"),
    )


def route_sales_bound_leads(
    db_repo: DatabaseRepository,
    lead_router: LeadRouter,
    pending: list[dict],
    wait_minutes: int,
    now: datetime | None = None,
) -> list[dict]:
    """
    Decide na hora do envio quais IPNs vão pra SalesBound: só venda front
    (mesmo critério dos outros canais) e que case com as regras do canal
    salesbound. As que não vão viram status 'skipped' (motivo em
    last_error); as que esperam a venda ficam pending pro próximo tick.
    Falha de infra no roteamento deixa passar (nunca segura lead por erro).
    """
    now = now or datetime.now(ZoneInfo("UTC"))
    to_send = []
    for row in pending:
        queue_id = row["id"]
        if (row.get("network") or "DigiStore24") != "DigiStore24" or (
            row.get("lead_type") == "abandon"
        ):
            # JVZoo/BuyGoods e carrinho da DigiStore24: enfileirados pelo
            # EventProcessor, front e regras já decididos lá
            to_send.append(row)
            continue
        try:
            lead_ctx = sales_bound_context(db_repo, row, wait_minutes, now)
            if lead_ctx is None:
                continue
            if isinstance(lead_ctx, str):
                logger.info(
                    f"SalesBound: lead {queue_id} pulado ({lead_ctx}) "
                    f"| order_id={row.get('order_id')}"
                )
                db_repo.mark_sales_bound_lead_skipped(queue_id, lead_ctx)
                continue
            decision = lead_router.decide(CHANNEL_SALESBOUND, lead_ctx)
        except Exception:
            logger.exception(f"Falha no roteamento do lead da SalesBound {queue_id}")
            to_send.append(row)
            continue
        if decision.allowed:
            to_send.append(row)
            continue
        logger.info(
            f"SalesBound: lead {queue_id} pulado por regra ({decision.reason}) "
            f"| order_id={row.get('order_id')}"
        )
        db_repo.mark_sales_bound_lead_skipped(queue_id, f"roteamento: {decision.reason}")
    return to_send


@single_run("sales_bound", ttl=90)
async def cron_send_sales_bound_leads(ctx):
    """
    Lê a sales_bound_lead_queue e reenvia o MESMO corpo, com o mesmo
    content-type, pro endpoint da SalesBound da rede da linha:
      - DigiStore24: IPN de venda gravado cru pelo /digistore24/salesbound;
      - JVZoo/BuyGoods: payload original da rede, enfileirado pelo
        EventProcessor (venda front; BuyGoods também carrinho).
    Rede sem URL configurada não é lida: a fila dela só acumula.

    Carrinho todo minuto, venda de 5 em 5 minutos (neworder_due). O teto
    de max_per_tick (firewall da SalesBound: 5/min) vale pros dois juntos;
    na rodada de venda ela tem prioridade e o carrinho completa o lote.
    """
    db_repo: DatabaseRepository = ctx["db_repo"]
    settings = get_settings()

    urls = settings.sales_bound_url_by_network
    if not urls:
        return

    max_per_tick = max(1, int(getattr(settings, "sales_bound_max_per_tick", 5)))
    interval = float(getattr(settings, "sales_bound_send_interval_seconds", 2.0))
    networks = sorted(urls)
    pending = []
    if await neworder_due(ctx, "sales_bound"):
        pending = await asyncio.to_thread(
            db_repo.fetch_pending_sales_bound_leads,
            networks,
            max_per_tick,
            lead_types=[LEAD_NEWORDER],
        )
    room = max_per_tick - len(pending)
    if room > 0:
        pending += await asyncio.to_thread(
            db_repo.fetch_pending_sales_bound_leads,
            networks,
            room,
            lead_types=[LEAD_ABANDON],
        )
    if not pending:
        return

    lead_router = ctx.get("lead_router")
    if lead_router is not None and lead_router.enabled:
        pending = await asyncio.to_thread(
            route_sales_bound_leads,
            db_repo,
            lead_router,
            pending,
            settings.sales_bound_routing_wait_minutes,
        )
        if not pending:
            return

    async with httpx.AsyncClient(timeout=15.0) as client:
        for index, row in enumerate(pending):
            if index and interval > 0:
                await asyncio.sleep(interval)
            queue_id = row["id"]
            attempts = row.get("attempts", 0)
            network = row.get("network") or "DigiStore24"
            headers = {"Content-Type": row.get("content_type") or "application/x-www-form-urlencoded"}
            try:
                response = await client.post(
                    urls[network],
                    content=row["raw_body"].encode("latin-1"),
                    headers=headers,
                )
                if sales_bound_delivered(response.status_code, response.text, network):
                    await asyncio.to_thread(db_repo.mark_sales_bound_lead_sent, queue_id)
                    logger.info(
                        f"Lead enviado à SalesBound ({network}) | "
                        f"lead_type={row.get('lead_type')} | order_id={row.get('order_id')} "
                        f"| queue_id={queue_id}"
                    )
                else:
                    error = f"HTTP {response.status_code}: {response.text[:200]}"
                    logger.warning(f"SalesBound recusou o lead {queue_id}: {error}")
                    await asyncio.to_thread(
                        db_repo.mark_sales_bound_lead_failed, queue_id, attempts, error
                    )
                    if response.status_code in (403, 429):
                        # Firewall/limite: insistir agora só estende o bloqueio
                        # e gasta tentativa das outras. Retoma no próximo tick.
                        logger.warning("SalesBound bloqueou (403/429): lote interrompido.")
                        break
            except httpx.RequestError as exc:
                logger.warning(f"Erro de rede ao enviar lead da SalesBound {queue_id}: {exc}")
                await asyncio.to_thread(
                    db_repo.mark_sales_bound_lead_failed, queue_id, attempts, str(exc)
                )

    logger.info(f"{len(pending)} lead(s) processado(s) pra SalesBound.")


async def cron_send_redtrack_conversions(ctx):
    """
    Lê a fila redtrack_conversion_queue (Purchases já montados pelo
    EventProcessor) e envia ao RedTrack: POST /conversions, ou o postback pras
    vendas com product das redes de REDTRACK_POSTBACK_NETWORKS (nunca os dois). Mesmo esquema da
    Nuyu: o caminho do webhook só insere na fila, a chamada externa
    acontece só aqui, com retry no próximo tick (até 5 tentativas -> failed).
    """
    db_repo: DatabaseRepository = ctx["db_repo"]
    settings = get_settings()

    if not settings.redtrack_conversions_send_from:
        return

    pending = await asyncio.to_thread(
        db_repo.fetch_pending_redtrack_conversions, limit=50
    )
    if not pending:
        return

    try:
        redtrack = RedTrackAPI(settings)
    except RedTrackAPIError as exc:
        logger.error(f"Envio de conversões RedTrack desligado: {exc}")
        return

    async with httpx.AsyncClient(timeout=15.0) as client:
        for row in pending:
            queue_id = row["id"]
            attempts = row.get("attempts", 0)
            conversion = row["payload"]
            try:
                # Sem product o postback não ganha nada e perde o created_at:
                # essas vendas continuam pela API.
                via_postback = bool(conversion.get("product")) and (
                    row.get("network") in settings.redtrack_postback_network_set
                )
                if via_postback:
                    response = await redtrack.send_postback(
                        client, settings.redtrack_postback_url, conversion
                    )
                    accepted = redtrack.postback_accepted(response)
                else:
                    response = await redtrack.upload_conversion(client, conversion)
                    accepted = response.status_code in (200, 201)
                if accepted:
                    await asyncio.to_thread(
                        db_repo.mark_redtrack_conversion_sent, queue_id, response.text
                    )
                    logger.info(
                        f"Conversão enviada ao RedTrack "
                        f"({'postback' if via_postback else 'API'}) "
                        f"| order_id={row.get('bg_order_id')} "
                        f"| clickid={conversion.get('clickid')} "
                        f"| payout={conversion.get('payout')} | queue_id={queue_id}"
                    )
                else:
                    error = f"HTTP {response.status_code}: {response.text[:200]}"
                    logger.warning(f"RedTrack recusou conversão {queue_id}: {error}")
                    await asyncio.to_thread(
                        db_repo.mark_redtrack_conversion_failed, queue_id, attempts, error
                    )
            except httpx.RequestError as exc:
                logger.warning(
                    f"Erro de rede ao enviar conversão RedTrack {queue_id}: {exc}"
                )
                await asyncio.to_thread(
                    db_repo.mark_redtrack_conversion_failed, queue_id, attempts, str(exc)
                )

    logger.info(f"{len(pending)} conversão(ões) processada(s) pro RedTrack.")


async def cron_sync_redtrack_creatives(ctx):
    """
    Espelha o RedTrack em redtrack_events + redtrack_cost_daily e recalcula a
    snapshot_daily_redtrack (ranking de criativos). Hoje e ontem, no fuso da
    conta do RedTrack: o custo do Facebook de ontem ainda pode ser ajustado de
    madrugada. Dias mais antigos: app/scripts/sync_redtrack_creatives.py.
    """
    settings = get_settings()
    try:
        redtrack = RedTrackAPI(settings)
    except RedTrackAPIError as exc:
        logger.error(f"Coleta de criativos RedTrack desligada: {exc}")
        return

    today = datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    try:
        await RedTrackCreativeSync(redtrack, ctx["db_repo"]).sync(
            [today - timedelta(days=1), today]
        )
    except Exception:
        logger.exception("Falha na coleta de criativos do RedTrack")


@single_run("aweber", ttl=90)
async def cron_send_aweber_leads(ctx):
    """
    Lê a fila aweber_lead_queue (leads de venda/abandono de todas as redes já
    montados pelo EventProcessor) e faz o POST /subscribers no AWeber.
    Mesmo esquema da Nuyu, com retry no próximo tick (até 5 -> failed).
    Problema de OAuth (sem token, refresh recusado) não conta tentativa: os
    leads ficam pending até o token ser corrigido.
    """
    db_repo: DatabaseRepository = ctx["db_repo"]
    settings = get_settings()

    if not settings.aweber_enabled:
        return

    include_neworder = await neworder_due(ctx, "aweber")
    pending = await asyncio.to_thread(
        db_repo.fetch_pending_aweber_leads,
        limit=50,
        lead_types=_lead_types(include_neworder),
    )
    if not pending:
        return

    aweber = AWeberAPI(settings, db_repo)

    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            access_token = await aweber.get_access_token(client)
        except (AWeberAPIError, httpx.RequestError) as exc:
            logger.error(f"AWeber: sem access token, envio adiado: {exc}")
            return

        for row in pending:
            queue_id = row["id"]
            attempts = row.get("attempts", 0)
            try:
                response, access_token = await aweber.add_subscriber(
                    client, row["list_id"], row["payload"], access_token
                )
                if response.status_code in (200, 201):
                    await asyncio.to_thread(db_repo.mark_aweber_lead_sent, queue_id)
                    logger.info(
                        f"Lead enviado ao AWeber | lead_type={row.get('lead_type')} "
                        f"| list_id={row.get('list_id')} "
                        f"| email={row.get('email')} | queue_id={queue_id}"
                    )
                else:
                    error = f"HTTP {response.status_code}: {response.text[:200]}"
                    logger.warning(f"AWeber recusou lead {queue_id}: {error}")
                    await asyncio.to_thread(
                        db_repo.mark_aweber_lead_failed, queue_id, attempts, error
                    )
            except AWeberAPIError as exc:
                logger.error(f"AWeber: falha no refresh do token, envio adiado: {exc}")
                return
            except httpx.RequestError as exc:
                logger.warning(f"Erro de rede ao enviar lead AWeber {queue_id}: {exc}")
                await asyncio.to_thread(
                    db_repo.mark_aweber_lead_failed, queue_id, attempts, str(exc)
                )

    logger.info(f"{len(pending)} lead(s) processado(s) pro AWeber.")


@single_run("slicktext_abandon", ttl=270)
async def cron_send_slicktext_abandons(ctx):
    """
    Lê os abandonos da slicktext_sync_queue (carrinhos das 3 redes, já
    salvos em abandoned_carts) e envia o SMS pro SlickText. Grava o
    resultado de cada um: synced, skipped (descarte de propósito, com motivo)
    ou retry (erro temporário -> pending de novo, até 3 -> failed).
    Sequencial: cada item faz até ~3 chamadas externas (AbstractAPI +
    SlickText por conta), e o lote é pequeno pra caber no timeout do cron.
    """
    db_repo: DatabaseRepository = ctx["db_repo"]
    settings = get_settings()

    pending = await asyncio.to_thread(
        db_repo.fetch_pending_slicktext_abandons, limit=15
    )
    if not pending:
        return

    for row in pending:
        queue_id = row["id"]
        attempts = row.get("attempts", 0)
        network = row["networks"]["name"]
        list_id = row.get("list_id")
        assign_targets = (
            None
            if list_id
            else partial(
                asyncio.to_thread, db_repo.assign_slicktext_abandon_targets, row
            )
        )
        try:
            outcome = await process_slicktext_sync_task(
                row["payload"],
                settings,
                db_repo,
                platform=network,
                list_id=list_id,
                assign_targets=assign_targets,
            )
        except Exception as exc:
            logger.exception(f"Erro ao enviar abandono SlickText {queue_id}")
            outcome = AbandonOutcome.retry(f"{type(exc).__name__}: {exc}")
        await asyncio.to_thread(
            db_repo.mark_slicktext_abandon,
            queue_id,
            outcome.status,
            attempts,
            outcome.reason,
        )
        logger.info(
            f"Abandono SlickText {outcome.status} | network={network} "
            f"| queue_id={queue_id} | {outcome.reason or ''}"
        )

    logger.info(f"{len(pending)} abandono(s) processado(s) pro SlickText.")


async def task_slicktext_input_start(ctx, input_id: str):
    """
    Input de leads (POST /slicktext/inputs): resolve conta/lista e chama
    sms_input_leads. O envio é do cron_send_slicktext_inputs.
    """
    logger.info(f"Input de leads SlickText | input_id={input_id}")
    await slicktext_input_service.start_input(input_id)


async def cron_send_slicktext_inputs(ctx):
    """
    Envia a fila slicktext_input_queue em lotes reservados (lease), terminando
    em ~40s por rodada. Um input grande leva várias rodadas. O timeout do cron
    (240s) é folga pra um lote que espera a cota da SlickText zerar; se uma rodada invadir o minuto seguinte,
    o lease impede as duas de pegarem a mesma linha.
    """
    try:
        await slicktext_input_service.send_pending_rows(time_budget_seconds=40)
    except Exception:
        logger.exception("Falha no envio da fila de input de leads SlickText")


async def cron_sweep_slicktext_inputs(ctx):
    """Rede de segurança: input pending antigo volta pro job; processing ganha refresh."""
    redis = ctx["redis"]
    stale = await slicktext_input_service.sweep_inputs()
    for input_id in stale:
        logger.warning(f"Input SlickText {input_id} parado em pending; reenfileirando.")
        await redis.enqueue_job("task_slicktext_input_start", input_id)


class WorkerSettings:
    settings = get_settings()

    redis_settings = RedisSettings(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password,
    )

    on_startup = startup
    on_shutdown = shutdown
    functions = [
        task_process_webhook,
        task_sync_slicktext_item,
        # sms_input_leads pode demorar com período longo
        func(task_slicktext_input_start, timeout=300, max_tries=1),
    ]

    # AGENDAMENTO DO CRON: só enfileira, timeout curto é suficiente
    # Carrinho abandonado: todo minuto. Compra aprovada: a cada 5 minutos
    # (nos crons que misturam os dois, quem decide é o neworder_due). Os de
    # todo minuto têm @single_run pra uma rodada não atropelar a anterior.
    cron_jobs = [
        # Compra aprovada (SlickText): só enfileira os itens, a cada 5 min
        cron(cron_sync_slicktext_approved, minute=EVERY_5_MINUTES, timeout=35),
        cron(cron_send_nuyu_leads, minute=EVERY_MINUTE, timeout=60),
        # Sem nenhuma URL da SalesBound a função sai sem consultar nada.
        cron(cron_send_sales_bound_leads, minute=EVERY_MINUTE, timeout=60),
        cron(
            cron_send_redtrack_conversions,
            minute={2, 7, 12, 17, 22, 27, 32, 37, 42, 47, 52, 57},
            timeout=60,
        ),
        cron(
            cron_sync_redtrack_creatives,
            minute={1, 16, 31, 46},
            timeout=240,
        ),
        cron(cron_send_slicktext_abandons, minute=EVERY_MINUTE, timeout=240),
        cron(cron_send_slicktext_inputs, minute=set(range(60)), timeout=240),
        cron(
            cron_sweep_slicktext_inputs,
            minute={6, 16, 26, 36, 46, 56},
            timeout=60,
        ),
        cron(cron_send_abandon_webhooks, minute=EVERY_MINUTE, timeout=90),
        cron(cron_send_helpgrid_leads, minute=EVERY_MINUTE, timeout=90),
        cron(cron_send_aweber_leads, minute=EVERY_MINUTE, timeout=60),
    ]

    max_jobs = 20  # quantos jobs (incluindo os de sync) rodam em paralelo
    job_timeout = (
        60  # timeout por job individual — cobre com folga o pior caso (~40s) de um item
    )
    retry_jobs = True
    max_tries = 3
