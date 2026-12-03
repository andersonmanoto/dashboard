import asyncio
import hashlib
import hmac
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import PlainTextResponse
from starlette.requests import ClientDisconnect
from loguru import logger

from app.config import Settings, get_settings
from app.dependencies import (
    verify_secret_token,
    extract_payload,
    get_event_processor,
)
from app.models.enums import NetworkType
from app.services.event_processor import EventProcessor

# Importações para o cliente assíncrono do Supabase na Inbox
from supabase import AsyncClient, create_async_client

router = APIRouter(tags=["Webhooks"])

# Instância Singleton do cliente assíncrono dedicado para a inbox do webhook
_inbox_supabase_async: AsyncClient | None = None


async def get_inbox_supabase(settings: Settings) -> AsyncClient:
    global _inbox_supabase_async
    if _inbox_supabase_async is None:
        _inbox_supabase_async = await create_async_client(
            settings.supabase_url, settings.supabase_key
        )
    return _inbox_supabase_async


@router.post("/buygoods/{secret_token}")
async def webhook_buygoods(
    secret_token: str,
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    auth: None = Depends(verify_secret_token),
) -> dict:
    """Recebe Webhooks da BuyGoods."""
    try:
        payload = await extract_payload(request)
        inbox_id = None

        # 1. Tenta salvar na Inbox
        try:
            db_async = await get_inbox_supabase(settings)
            response = (
                await db_async.table("webhook_inbox")
                .insert(
                    {
                        "network": NetworkType.BUYGOODS.value,
                        "payload": payload,
                        "status": "pending",
                    }
                )
                .execute()
            )
            inbox_id = response.data[0]["id"] if response.data else None
        except Exception as db_err:
            # Se o Supabase der timeout ou erro de rede, não abortamos!
            logger.warning(
                f"Falha ao salvar na inbox (Supabase indisponível). Seguindo para o Redis... Erro: {db_err}"
            )

        # 2. Enfileira no Redis GARANTIDAMENTE
        await request.app.state.redis_pool.enqueue_job(
            "task_process_webhook",
            network_str=NetworkType.BUYGOODS.value,
            payload=payload,
            inbox_id=inbox_id,
        )

        return {"status": "queued", "inbox_id": inbox_id}

    except ClientDisconnect:
        logger.warning("BuyGoods: Cliente desconectou.")
        return {"status": "incomplete", "message": "Client disconnected"}
    except Exception as e:
        logger.exception(f"Erro BuyGoods: {e}")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR)


@router.post("/pagamerican/{secret_token}")
async def webhook_pagamerican(
    secret_token: str,
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    auth: None = Depends(verify_secret_token),
) -> dict:
    """Recebe Webhooks da PagAmerican."""
    try:
        raw_payload = await extract_payload(request)

        # A PagAmerican manda um ARRAY de eventos por chamada
        # (ex: [{"event": "order.purchase.created.v1", "body": {...}}]),
        # diferente da BuyGoods que manda um único objeto form-encoded.
        events = raw_payload if isinstance(raw_payload, list) else [raw_payload]

        inbox_ids = []
        for item in events:
            body = item.get("body") if isinstance(item, dict) else None
            if not isinstance(body, dict):
                logger.warning(
                    f"PagAmerican: item de payload inválido, ignorado: {item}"
                )
                continue

            # Injeta o nome do evento no payload achatado — o normalizer usa
            # isso pra decidir o action_type (a PagAmerican não manda um
            # campo tipo "action_type" como a BuyGoods, e sim o nome do
            # evento no envelope).
            payload = {**body, "_pa_event": item.get("event")}
            inbox_id = None

            # 1. Tenta salvar na Inbox
            try:
                db_async = await get_inbox_supabase(settings)
                response = (
                    await db_async.table("webhook_inbox")
                    .insert(
                        {
                            "network": NetworkType.PAGAMERICAN.value,
                            "payload": payload,
                            "status": "pending",
                        }
                    )
                    .execute()
                )
                inbox_id = response.data[0]["id"] if response.data else None
            except Exception as db_err:
                logger.warning(
                    f"Falha ao salvar na inbox (Supabase indisponível). Seguindo para o Redis... Erro: {db_err}"
                )

            # 2. Enfileira no Redis GARANTIDAMENTE
            await request.app.state.redis_pool.enqueue_job(
                "task_process_webhook",
                network_str=NetworkType.PAGAMERICAN.value,
                payload=payload,
                inbox_id=inbox_id,
            )
            inbox_ids.append(inbox_id)

        return {"status": "queued", "inbox_ids": inbox_ids}

    except ClientDisconnect:
        logger.warning("PagAmerican: Cliente desconectou.")
        return {"status": "incomplete", "message": "Client disconnected"}
    except Exception as e:
        logger.exception(f"Erro PagAmerican: {e}")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR)


def _jvzoo_cverify(payload: dict, secret_key: str) -> str:
    """
    Calcula o cverify do JVZIPN (SHA-1, primeiros 8 caracteres em maiúsculo).

    - v1 (tem `ctransreceipt` -- formato do Affiliate IPN): valores de TODOS
      os campos exceto `cverify`, em ordem alfabética do nome, cada um
      seguido de "|", + secret.
    - v2: "paykey|customer_email|product_name|transaction_type|date|" + secret.

    Os campos entram exatamente como vieram no POST (sem reformatar a data).
    """
    if "ctransreceipt" in payload:
        fields = sorted(k for k in payload if k != "cverify")
    else:
        fields = (
            "paykey",
            "customer_email",
            "product_name",
            "transaction_type",
            "date",
        )
    raw = "".join(f"{payload.get(f, '')}|" for f in fields) + secret_key
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8].upper()


async def _queue_jvzoo(payload: dict, request: Request, settings: Settings) -> dict:
    order_id = payload.get("transaction_id")
    inbox_id = None

    # 1. Tenta salvar na Inbox
    try:
        db_async = await get_inbox_supabase(settings)
        response = (
            await db_async.table("webhook_inbox")
            .insert(
                {
                    "network": NetworkType.JVZOO.value,
                    "payload": payload,
                    "status": "pending",
                }
            )
            .execute()
        )
        inbox_id = response.data[0]["id"] if response.data else None
    except Exception as db_err:
        logger.warning(
            f"Falha ao salvar na inbox (Supabase indisponível). Seguindo para o Redis... Erro: {db_err}"
        )

    # 2. Enfileira no Redis GARANTIDAMENTE
    await request.app.state.redis_pool.enqueue_job(
        "task_process_webhook",
        network_str=NetworkType.JVZOO.value,
        payload=payload,
        inbox_id=inbox_id,
    )

    return {"status": "queued", "id": order_id, "inbox_id": inbox_id}


@router.post("/jvzoo/{secret_token}")
async def webhook_jvzoo_ipn(
    secret_token: str,
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    auth: None = Depends(verify_secret_token),
) -> dict:
    """
    Recebe o JVZIPN da JVZoo (POST form-urlencoded).

    Dois formatos chegam aqui: o Affiliate IPN (formato v1, configurado na
    aba Integrations do produto, na área de afiliado -- nosso caso, somos
    afiliados com aid=3636247) e o JVZIPN v2 de vendor (Advanced Settings do
    produto). `_jvzoo_cverify` e o normalizer detectam o formato.
    A JVZoo NÃO faz retry: se a gente não responder 200, o evento se perde
    (só recupera via suporte deles ou API REST).
    """
    if not settings.jvzoo_secret_key:
        logger.critical("JVZOO_SECRET_KEY não configurado!")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Config Error")

    try:
        payload = await extract_payload(request)
    except ClientDisconnect:
        logger.warning("JVZoo IPN: Cliente desconectou.")
        return {"status": "incomplete", "message": "Client disconnected"}

    expected = _jvzoo_cverify(payload, settings.jvzoo_secret_key)
    if not hmac.compare_digest(expected, str(payload.get("cverify", ""))):
        # A JVZoo não faz retry -- guarda o payload como `rejected` (fora do
        # fluxo de reprocessamento, que só pega `pending`) pra não perder a
        # venda se o problema for do nosso lado (ex: secret key errada).
        logger.warning(
            f"JVZoo IPN: cverify inválido (transaction_id={payload.get('transaction_id')}) "
            f"payload={payload}"
        )
        try:
            db_async = await get_inbox_supabase(settings)
            await (
                db_async.table("webhook_inbox")
                .insert(
                    {
                        "network": NetworkType.JVZOO.value,
                        "payload": payload,
                        "status": "rejected",
                    }
                )
                .execute()
            )
        except Exception as db_err:
            logger.warning(f"JVZoo IPN: falha ao salvar payload rejeitado: {db_err}")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Verification failed")

    try:
        return await _queue_jvzoo(payload, request, settings)
    except Exception as e:
        logger.exception(f"Erro JVZoo IPN: {e}")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR)


@router.get("/jvzoo/{secret_token}")
async def webhook_jvzoo(
    secret_token: str,
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    auth: None = Depends(verify_secret_token),
) -> dict:
    """
    Recebe Postback S2S da JVZoo (área de afiliado).

    Baseado em macros na query string (GET) -- a URL é montada manualmente
    no painel deles com placeholders tipo {transaction_id}, que a plataforma
    substitui antes de disparar. Só dispara quando somos AFILIADO da venda;
    as vendas dos nossos produtos chegam pelo JVZIPN v2 (POST acima).
    """
    payload = dict(request.query_params)
    # Sem transaction_id não é postback (ex: URL aberta no browser ou ping de
    # validação da JVZoo) -- responde 200 sem enfileirar pra não sujar a inbox.
    if not payload.get("transaction_id"):
        logger.info(f"JVZoo postback sem transaction_id ignorado: {payload}")
        return {"status": "ignored", "reason": "missing transaction_id"}

    try:
        return await _queue_jvzoo(payload, request, settings)
    except Exception as e:
        logger.exception(f"Erro JVZoo: {e}")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR)


@router.api_route("/jvzoo/abandon/{secret_token}", methods=["GET", "POST"])
async def webhook_jvzoo_abandon(
    secret_token: str,
    request: Request,
    processor: Annotated[EventProcessor, Depends(get_event_processor)],
    settings: Annotated[Settings, Depends(get_settings)],
    auth: None = Depends(verify_secret_token),
) -> dict:
    """
    Postback de carrinho abandonado da JVZoo ("Self-Managed Abandoned Cart",
    em My Account > Account Details > Seller Settings; vale pra conta
    inteira, o product_id separa os produtos). A doc só mostra um JSON de
    exemplo, sem método nem assinatura: aceita GET (query), JSON e form.

    Sempre guarda o payload na webhook_inbox como 'abandon_captured' (fora do
    reprocess). Com email, vira carrinho (abandoned_carts + canais de lead).
    """
    import json
    from urllib.parse import parse_qsl

    try:
        raw_bytes = await request.body() if request.method == "POST" else b""
        content_type = request.headers.get("content-type") or ""
        payload: dict = dict(request.query_params)
        if raw_bytes:
            text = raw_bytes.decode("utf-8", "replace")
            try:
                loaded = json.loads(text)
                if isinstance(loaded, dict):
                    payload.update(loaded)
                    content_type = "application/json"
            except ValueError:
                payload.update(dict(parse_qsl(text, keep_blank_values=True)))
                content_type = content_type or "application/x-www-form-urlencoded"

        db_async = await get_inbox_supabase(settings)
        await (
            db_async.table("webhook_inbox")
            .insert(
                {
                    "network": NetworkType.JVZOO.value,
                    "payload": payload,
                    "status": "abandon_captured",
                }
            )
            .execute()
        )
        logger.info(
            f"JVZoo abandon capturado | product_id={payload.get('product_id')} "
            f"| email={payload.get('email')}"
        )

        if not str(payload.get("email") or "").strip():
            return {"status": "ignored", "reason": "missing email"}

        raw = (raw_bytes.decode("latin-1"), content_type) if raw_bytes else None
        if not await processor.process_jvzoo_abandon_cart(payload, raw=raw):
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR)
        return {"status": "success"}

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Erro JVZoo abandon: {e}")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR)


@router.get("/digistore24/{secret_token}")
async def webhook_digistore24(
    secret_token: str,
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    auth: None = Depends(verify_secret_token),
) -> dict:
    """Recebe Postbacks da DigiStore24."""
    try:
        payload = dict(request.query_params)
        order_id = payload.get("order_id")
        inbox_id = None

        # 1. Tenta salvar na Inbox
        try:
            db_async = await get_inbox_supabase(settings)
            response = (
                await db_async.table("webhook_inbox")
                .insert(
                    {
                        "network": NetworkType.DIGISTORE24.value,
                        "payload": payload,
                        "status": "pending",
                    }
                )
                .execute()
            )
            inbox_id = response.data[0]["id"] if response.data else None
        except Exception as db_err:
            logger.warning(
                f"Falha ao salvar na inbox (Supabase indisponível). Seguindo para o Redis... Erro: {db_err}"
            )

        # 2. Enfileira no Redis GARANTIDAMENTE
        await request.app.state.redis_pool.enqueue_job(
            "task_process_webhook",
            network_str=NetworkType.DIGISTORE24.value,
            payload=payload,
            inbox_id=inbox_id,
        )

        return {"status": "received", "id": order_id}

    except Exception as e:
        logger.exception(f"Erro DigiStore: {e}")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR)


@router.api_route("/digistore24/abandon/{secret_token}", methods=["GET", "POST"])
async def webhook_digistore24_abandon(
    secret_token: str,
    request: Request,
    processor: Annotated[EventProcessor, Depends(get_event_processor)],
    settings: Annotated[Settings, Depends(get_settings)],
    auth: None = Depends(verify_secret_token),
) -> PlainTextResponse:
    """
    Recebe o IPN (webhook) de carrinho abandonado da DigiStore24 -- "Custom
    forms" / "Input of contact details on order forms".

    Sempre grava o payload cru na webhook_inbox com status 'abandon_captured'
    (fora do 'pending', então o reprocess_inbox não pega). Só o que tem
    order_id "CART-<n>" é carrinho abandonado (o `event` vem vazio) -- esse
    vai pra abandoned_carts + Nuyu + SlickText; o resto (ex: custom form)
    fica só na inbox. Não pode cair no /digistore24 de vendas: o normalizer
    assume NEWORDER pra tipo desconhecido e criaria venda falsa na events.

    A DigiStore só considera entregue se a resposta for o texto "OK" -- sem
    isso ela retenta por ~10 dias.
    """
    try:
        payload = dict(request.query_params)
        if request.method == "POST":
            try:
                payload.update(await extract_payload(request))
            except Exception:
                payload["_raw_body"] = (await request.body()).decode("utf-8", "replace")

        db_async = await get_inbox_supabase(settings)
        await (
            db_async.table("webhook_inbox")
            .insert(
                {
                    "network": NetworkType.DIGISTORE24.value,
                    "payload": payload,
                    "status": "abandon_captured",
                }
            )
            .execute()
        )
        logger.info(
            f"DigiStore abandon capturado | order_id={payload.get('order_id')} "
            f"| email={payload.get('email')}"
        )

        if str(payload.get("order_id", "")).startswith("CART-"):
            success = await processor.process_digistore24_abandon_cart(payload)
            if not success:
                raise HTTPException(
                    status_code=500, detail="Error processing abandoned cart"
                )
            # SMS (SlickText): o processor já enfileirou o carrinho na
            # slicktext_sync_queue; o cron do worker envia.

        return PlainTextResponse("OK")

    except Exception as e:
        # Sem "OK" a DigiStore retenta -- melhor que perder o abandono
        logger.exception(f"Erro DigiStore abandon: {e}")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR)


@router.api_route("/digistore24/order-contact/{secret_token}", methods=["GET", "POST"])
async def webhook_digistore24_order_contact(
    secret_token: str,
    request: Request,
    processor: Annotated[EventProcessor, Depends(get_event_processor)],
    settings: Annotated[Settings, Depends(get_settings)],
    auth: None = Depends(verify_secret_token),
) -> PlainTextResponse:
    """
    Webhook "Orders by customers" da DigiStore24, só pra pegar o telefone
    (phone_no) da venda -- o S2S postback (/digistore24), que é a fonte da
    events, não tem placeholder de telefone. Não cria evento: grava o contato
    em digistore24_order_contacts e completa events.customer_phone pelo
    order_id. Funciona em qualquer ordem de chegada (ver
    EventProcessor._fill_digistore24_phone e o sync do SlickText).

    A DigiStore só considera entregue se a resposta for o texto "OK".
    """
    try:
        payload = dict(request.query_params)
        if request.method == "POST":
            try:
                payload.update(await extract_payload(request))
            except Exception:
                payload["_raw_body"] = (await request.body()).decode("utf-8", "replace")

        db_async = await get_inbox_supabase(settings)
        await (
            db_async.table("webhook_inbox")
            .insert(
                {
                    "network": NetworkType.DIGISTORE24.value,
                    "payload": payload,
                    "status": "order_contact_captured",
                }
            )
            .execute()
        )

        order_id = str(payload.get("order_id") or "").strip()
        if not order_id or order_id.startswith("CART-"):
            # carrinho é do /digistore24/abandon; aqui só pedido de verdade
            logger.info(f"DigiStore order-contact sem pedido ignorado | order_id={order_id!r}")
            return PlainTextResponse("OK")

        updated = await asyncio.to_thread(
            processor.db.save_digistore24_order_contact,
            order_id,
            payload.get("email"),
            payload.get("phone_no"),
            payload,
        )
        logger.info(
            f"DigiStore order-contact | order_id={order_id} "
            f"| phone={'sim' if (payload.get('phone_no') or '').strip() else 'não'} "
            f"| events atualizados={updated}"
        )
        return PlainTextResponse("OK")

    except Exception as e:
        # Sem "OK" a DigiStore retenta -- melhor que perder o telefone
        logger.exception(f"Erro DigiStore order-contact: {e}")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR)


def is_digistore24_upsell(payload: dict) -> bool:
    """
    Mesma regra do normalizer da DigiStore24: upsell se order_type for
    "upsell" ou upsell_no diferente de 0. Upsell é o mesmo lead do front.
    """
    return (
        str(payload.get("order_type") or "").strip().lower() == "upsell"
        or str(payload.get("upsell_no") or "0").strip() not in ("", "0")
    )


def sales_bound_queue_row(raw_body: bytes, content_type: str | None) -> dict:
    """
    Linha da sales_bound_lead_queue. raw_body é guardado byte a byte
    (latin-1 é 1:1 com bytes) pro cron reenviar idêntico; os campos
    separados são só pra consulta.
    """
    import json
    from urllib.parse import parse_qsl

    text = raw_body.decode("utf-8", "replace")
    payload: dict = {}
    if "json" in (content_type or "").lower():
        try:
            loaded = json.loads(text)
            payload = loaded if isinstance(loaded, dict) else {}
        except ValueError:
            payload = {}
    else:
        payload = dict(parse_qsl(text, keep_blank_values=True))

    def campo(*nomes):
        for nome in nomes:
            valor = str(payload.get(nome) or "").strip()
            if valor:
                return valor
        return None

    return {
        "raw_body": raw_body.decode("latin-1"),
        "content_type": content_type,
        "payload": payload,
        "order_id": campo("order_id"),
        "email": campo("email", "buyer_email"),
        "phone": campo(
            "phone_no",
            "buyer_phone_no",
            # IPN Generic 1.6 (SalesBound) manda o telefone nestes:
            "billing_phone_no",
            "address_phone_no",
            "buyer_address_phone_no",
            "billing_mobile_no",
            "address_mobile_no",
            "buyer_address_mobile_no",
        ),
        "event": campo("event"),
        "product_id": campo("product_id"),
        # Só venda passa por aqui. event_id é ligado no banco (trigger), pelo
        # order_id + produto, chegue o IPN antes ou depois do postback.
        "lead_type": "neworder",
    }


@router.post("/digistore24/salesbound/{secret_token}")
async def webhook_digistore24_salesbound(
    secret_token: str,
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    auth: None = Depends(verify_secret_token),
) -> PlainTextResponse:
    """
    IPN "Generic" da DigiStore24 que antes ia direto pra SalesBound
    (level7labs). Upsell é descartado aqui (só venda front entra). O resto
    só grava o corpo cru na sales_bound_lead_queue; o cron
    cron_send_sales_bound_leads reenvia idêntico pra SalesBound. Sem mapear
    campo: a SalesBound lê o formato da DigiStore, e o IPN não tem senha
    (sem sha_sign pra preservar).

    A DigiStore só considera entregue se a resposta for o texto "OK" -- sem
    gravar na fila, devolve 500 pra ela retentar (até 5x em 2 dias).
    """
    try:
        row = sales_bound_queue_row(
            await request.body(), request.headers.get("content-type")
        )
        if is_digistore24_upsell(row["payload"]):
            # Upsell nem entra na fila (mesmo padrão de JVZoo/BuyGoods). "OK"
            # pra DigiStore não retentar.
            logger.info(
                f"SalesBound: upsell ignorado | order_id={row['order_id']} "
                f"| upsell_no={row['payload'].get('upsell_no')}"
            )
            return PlainTextResponse("OK")
        db_async = await get_inbox_supabase(settings)
        await db_async.table("sales_bound_lead_queue").insert(row).execute()
        logger.info(
            f"SalesBound lead enfileirado | order_id={row['order_id']} "
            f"| event={row['event']} | email={row['email']}"
        )
        return PlainTextResponse("OK")

    except Exception as e:
        logger.exception(f"Erro DigiStore salesbound: {e}")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR)


@router.post("/buygoods/abandon/{secret_token}")
async def buygoods_abandon_webhook(
    secret_token: str,
    request: Request,
    processor: Annotated[EventProcessor, Depends(get_event_processor)],
    auth: None = Depends(verify_secret_token),
):
    """Recebe Webhooks de Carrinho Abandonado da BuyGoods."""
    try:
        raw_body = await request.body()
        decoded = raw_body.decode("iso-8859-1")

        # Parse manual do form urlencoded respeitando o charset correto
        from urllib.parse import parse_qs

        parsed = parse_qs(decoded, keep_blank_values=True)
        payload = {k: v[0] for k, v in parsed.items()}

        if not payload:
            raise HTTPException(status_code=400, detail="Empty payload")

        # Seu fluxo original que salva no Supabase continua intacto
        success = await processor.process_buygoods_abandon_cart(payload)
        if not success:
            raise HTTPException(
                status_code=500, detail="Error processing abandoned cart"
            )

        # SMS (SlickText): o processor já enfileirou o carrinho na
        # slicktext_sync_queue; o cron do worker envia.

        return {"status": "success"}

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Erro no webhook de abandon cart: {e}")
        raise HTTPException(status_code=500, detail="Internal Server Error")
