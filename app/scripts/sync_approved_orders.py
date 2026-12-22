"""
Pipeline isolada para Sincronização de Compras Aprovadas no SlickText.
100% Assíncrona: Utiliza create_async_client do Supabase e httpx para APIs externas,
evitando RemoteProtocolError (corrupção de sockets HTTP/2 em threads).
"""

from __future__ import annotations

import asyncio
import httpx
import phonenumbers
from enum import Enum, auto
from datetime import datetime, timezone
from functools import partial
from typing import Optional
from loguru import logger
from phonenumbers import NumberParseException, PhoneNumberFormat

# Importação do client ASSÍNCRONO do Supabase
from supabase import AsyncClient, create_async_client

from app.config import get_settings
from app.utils.formatters import country_to_alpha2
from app.services.slicktext_errors import (
    ERR_ABSTRACT,
    ERR_ABSTRACT_API,
    ERR_EMPTY_PHONE,
    ERR_INVALID_PHONE,
    ERR_LIST_NOT_MAPPED,
    ERR_NO_ACTIVE_ACCOUNT,
    ERR_OPTED_OUT,
    ERR_PRODUCT_UNKNOWN,
    ERR_REGION,
    ERR_WAITING_CART_PHONE,
    SLICKTEXT_REGION_ERROR,
    foreign_phone_region,
    is_empty_phone,
    is_opted_out,
    is_supported_region,
    phone_region,
)
from app.services.slicktext_accounts import (
    ACCOUNT_ERROR_STATUSES,
    active_list_targets,
    credentials_by_account,
    deactivation_fields,
    split_queue_rows,
    target_fields,
    retry_transport,
    send_with_account_check,
)
from app.services.slicktext_rate_limit import RateLimitedError, RateLimiter

SETTINGS = get_settings()

# Instância Singleton do cliente assíncrono para ser reaproveitado de forma segura no event loop
_supabase_async: Optional[AsyncClient] = None


async def get_supabase() -> AsyncClient:
    global _supabase_async
    if _supabase_async is None:
        _supabase_async = await create_async_client(
            SETTINGS.supabase_url, SETTINGS.supabase_key
        )
    return _supabase_async


MAX_ATTEMPTS = 3
SLICKTEXT_TIMEOUT = 10.0
ABSTRACT_TIMEOUT = 10.0
# Venda sem telefone (a DigiStore não manda telefone no postback) espera o
# telefone por até isso, contado do created_at da linha: primeiro o do webhook
# "Orders by customers" (digistore24_order_contacts, pelo order_id), depois o
# do carrinho do mesmo email. Os webhooks da DigiStore às vezes chegam uns
# minutos DEPOIS da venda; com o cron de 15 em 15 min, 30 dá pelo menos duas
# rodadas.
CART_PHONE_WAIT_MINUTES = 30


class SyncResult(Enum):
    SUCCESS = auto()
    MISSING_CREDENTIALS = auto()
    API_ERROR = auto()
    UNSUPPORTED_REGION = auto()
    OPTED_OUT = auto()  # contato já existe e está unsubscribed (mandou STOP)
    RATE_LIMITED = auto()  # 429 mesmo após esperar; só com `limiter` (input em lote)
    ACCOUNT_ERROR = auto()  # 401/404: a conta pode ter caído (ver slicktext_accounts.py)


def _status_error_result(exc: httpx.HTTPStatusError) -> SyncResult:
    if exc.response.status_code in ACCOUNT_ERROR_STATUSES:
        return SyncResult.ACCOUNT_ERROR
    return SyncResult.API_ERROR


async def _deactivate_account(account_id: str) -> bool:
    """Inativa só se ainda estiver active; True se mudou a linha."""
    db = await get_supabase()
    res = await (
        db.table("slicktext_accounts")
        .update(deactivation_fields())
        .eq("id", account_id)
        .eq("status", "active")
        .execute()
    )
    return bool(res.data)


async def _assign_targets(
    db: AsyncClient, item: dict, targets: list[tuple[str, dict]]
) -> None:
    """A linha do lead fica com a primeira lista; as outras viram linhas novas."""
    first, *others = targets
    if others:
        row = {"lead_type": "neworder", "event_id": item["event_id"]}
        await retry_transport(
            lambda: db.table("slicktext_sync_queue")
            .upsert(
                split_queue_rows(row, others),
                on_conflict="event_id,list_id",
                ignore_duplicates=True,
            )
            .execute(),
            "criar linhas por lista",
        )
    await retry_transport(
        lambda: db.table("slicktext_sync_queue")
        .update(target_fields(*first))
        .eq("id", item["id"])
        .execute(),
        "gravar lista na linha do lead",
    )


async def phone_from_cart(db: AsyncClient, email: Optional[str]) -> Optional[str]:
    """
    Telefone do carrinho abandonado mais recente com o mesmo email (qualquer
    rede). Usado quando a venda chega sem telefone: na DigiStore o postback de
    venda não tem placeholder de telefone, só o webhook de contato do checkout
    ("Input of contact details", que vira abandoned_carts) traz.
    """
    email = (email or "").strip()
    if not email:
        return None
    variants = list({email, email.lower()})
    res = await retry_transport(
        lambda: db.table("abandoned_carts")
        .select("customer_phone")
        .in_("customer_email", variants)
        .order("created_at", desc=True)
        .limit(10)
        .execute(),
        "buscar telefone no carrinho",
    )
    for row in res.data or []:
        if isinstance(row, dict) and not is_empty_phone(row.get("customer_phone")):
            return str(row["customer_phone"]).strip()
    return None


async def phone_from_order_contact(
    db: AsyncClient, order_id: Optional[str]
) -> Optional[str]:
    """
    Telefone gravado pelo webhook "Orders by customers" da DigiStore24
    (digistore24_order_contacts), pelo order_id da venda. Cobre o caso em que
    o webhook e o postback chegaram juntos e nenhum dos dois achou o outro.
    """
    order_id = (order_id or "").strip()
    if not order_id:
        return None
    res = await retry_transport(
        lambda: db.table("digistore24_order_contacts")
        .select("phone")
        .eq("order_id", order_id)
        .limit(1)
        .execute(),
        "buscar telefone do pedido DigiStore24",
    )
    for row in res.data or []:
        if isinstance(row, dict) and not is_empty_phone(row.get("phone")):
            return str(row["phone"]).strip()
    return None


async def _save_event_phone(db: AsyncClient, event_id: Optional[str], phone: str) -> None:
    """Grava na events o telefone achado no sync (não bloqueia o envio)."""
    if not event_id:
        return
    try:
        await (
            db.table("events")
            .update({"customer_phone": phone})
            .eq("id", event_id)
            .execute()
        )
    except Exception as exc:
        logger.warning(f"Não gravou o telefone na events ({event_id}): {exc}")


def _waiting_for_cart(created_at: Optional[str]) -> bool:
    """A linha ainda está dentro da janela de espera pelo carrinho?"""
    if not created_at:
        return False
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - created
    return age.total_seconds() < CART_PHONE_WAIT_MINUTES * 60


async def _mark_retry_safely(db: AsyncClient, queue_id: str, error: str) -> None:
    """Marca o item como retry; se nem isso der (Supabase fora), só loga --
    o item continua pending/retry e a próxima rodada pega de novo."""
    try:
        await (
            db.table("slicktext_sync_queue")
            .update({"status": "retry", "last_error": error})
            .eq("id", queue_id)
            .execute()
        )
    except Exception as exc:
        logger.error(f"Não consegui marcar {queue_id} como retry: {exc}")


def format_phone_local(
    raw_phone: Optional[str], country_code: str = "US"
) -> Optional[str]:
    if not raw_phone:
        return None
    try:
        parsed = phonenumbers.parse(raw_phone, country_code)
        if not phonenumbers.is_valid_number(parsed):
            return None
        return phonenumbers.format_number(parsed, PhoneNumberFormat.E164)
    except NumberParseException:
        return None


async def validate_phone_abstract(formatted_phone: str) -> Optional[bool]:
    if not SETTINGS.abstract_api_key:
        logger.error("ABSTRACT_API_KEY não configurada.")
        return None

    try:
        async with httpx.AsyncClient(timeout=ABSTRACT_TIMEOUT) as client:
            response = await client.get(
                "https://phoneintelligence.abstractapi.com/v1/",
                params={"api_key": SETTINGS.abstract_api_key, "phone": formatted_phone},
            )

        if response.status_code == 401:
            logger.error("AbstractAPI 401: Chave recusada.")
            return None

        response.raise_for_status()
        data = response.json()

        is_valid = data.get("phone_validation", {}).get("is_valid", False)
        is_active = (
            str(data.get("phone_validation", {}).get("line_status", "")).lower()
            == "active"
        )
        is_mobile = (
            str(data.get("phone_carrier", {}).get("line_type", "")).lower() == "mobile"
        )

        if is_mobile and is_valid and is_active:
            return True

        logger.warning(f"Telefone {formatted_phone} rejeitado pela AbstractAPI.")
        return False
    except httpx.RequestError as exc:
        logger.error(f"Erro na requisição da AbstractAPI: {exc}")
        return None
    except httpx.HTTPStatusError as exc:
        logger.error(f"Erro HTTP na AbstractAPI: {exc}")
        logger.error(f"Resposta de erro da AbstractAPI: {exc.response.text}")
        return None


async def sync_contact_to_slicktext(
    payload: dict,
    customer: str,
    target_list_id: int,
    *,
    api_key: str,
    brand_id: str,
    limiter: Optional[RateLimiter] = None,
) -> SyncResult:
    """
    Cria/atualiza o contato e põe na lista. Com `limiter`, cada requisição
    respeita a cota da SlickText e um 429 é repetido depois da espera.
    """
    if not api_key or not brand_id:
        logger.error("Credenciais do SlickText não configuradas.")
        return SyncResult.MISSING_CREDENTIALS

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    base_url = f"{SETTINGS.slicktext_api_url}/brands/{brand_id}"
    mobile_number = payload.get("mobile_number")
    contact_id = None

    async def _request(method, url: str, **kwargs) -> httpx.Response:
        if limiter is None:
            return await method(url, **kwargs)
        return await limiter.request(lambda: method(url, **kwargs))

    try:
        async with httpx.AsyncClient(
            headers=headers, timeout=SLICKTEXT_TIMEOUT
        ) as client:
            # 1. Criar
            try:
                resp_create = await _request(
                    client.post, f"{base_url}/contacts", json=payload
                )
                resp_create.raise_for_status()
                contact_id = resp_create.json().get("contact_id")
                logger.info(f"Contato {customer} criado com ID {contact_id}.")

            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                error_msg = exc.response.text.lower()
                is_duplicate = status == 409 or (
                    status in (400, 422)
                    and ("exists" in error_msg or "already" in error_msg)
                )

                if is_duplicate:
                    logger.info(f"Contato {mobile_number} já existe. Buscando ID...")
                    try:
                        resp_search = await _request(
                            client.get,
                            f"{base_url}/contacts",
                            params={"mobile_number": mobile_number},
                        )
                        resp_search.raise_for_status()

                        for contact in resp_search.json().get("data", []):
                            if contact.get("mobile_number") == mobile_number:
                                if is_opted_out(contact):
                                    logger.info(
                                        f"{mobile_number} está unsubscribed nesta conta "
                                        "(pediu pra sair). Não reinscreve."
                                    )
                                    return SyncResult.OPTED_OUT
                                contact_id = contact.get("contact_id")
                                break

                        if contact_id:
                            resp_update = await _request(
                                client.put,
                                f"{base_url}/contacts/{contact_id}",
                                json=payload,
                            )
                            resp_update.raise_for_status()
                            logger.info(f"Contato {contact_id} atualizado com sucesso!")
                        else:
                            logger.error(
                                f"Falha: {mobile_number} não encontrado na busca."
                            )
                            return SyncResult.API_ERROR

                    except httpx.RequestError as update_exc:
                        logger.error(
                            f"Erro ao buscar/atualizar contato existente: {update_exc}"
                        )
                        return SyncResult.API_ERROR
                    except httpx.HTTPStatusError as update_exc:
                        logger.error(
                            f"Erro HTTP ao buscar/atualizar contato existente: "
                            f"{update_exc.response.status_code} {update_exc.response.text}"
                        )
                        return _status_error_result(update_exc)
                else:
                    if SLICKTEXT_REGION_ERROR in error_msg:
                        logger.error(
                            f"SlickText rejeitou a região do telefone para {customer}."
                        )
                        return SyncResult.UNSUPPORTED_REGION
                    logger.error(f"Erro HTTP {status} na criação: {error_msg}")
                    return _status_error_result(exc)

            if not contact_id:
                return SyncResult.API_ERROR

            # 2. Lista
            try:
                resp_list = await _request(
                    client.post,
                    f"{base_url}/lists/contacts",
                    json=[{"contact_id": contact_id, "lists": [target_list_id]}],
                )
                resp_list.raise_for_status()
                logger.info(f"{customer} adicionado à lista {target_list_id}.")
                return SyncResult.SUCCESS
            except httpx.RequestError as exc:
                logger.error(f"Erro ao adicionar na lista: {exc}")
                return SyncResult.API_ERROR
            except httpx.HTTPStatusError as exc:
                logger.error(f"Erro HTTP ao adicionar na lista: {exc.response.text}")
                return _status_error_result(exc)

    except RateLimitedError:
        return SyncResult.RATE_LIMITED
    except httpx.RequestError as exc:
        logger.error(f"Erro de rede SlickText: {exc}")
        return SyncResult.API_ERROR


async def process_queue_item(item: dict) -> None:
    db = await get_supabase()
    queue_id = item["id"]
    attempts = item.get("attempts", 0)
    list_id = item.get("list_id")  # preenchido = telefone já validado

    event_data = item.get("events")
    if not event_data:
        await (
            db.table("slicktext_sync_queue")
            .update(
                {"status": "failed", "last_error": "Dados do evento não encontrados"}
            )
            .eq("id", queue_id)
            .execute()
        )
        return

    customer = event_data.get("customer_name", "Desconhecido")

    if attempts >= MAX_ATTEMPTS:
        logger.error(f"{customer} atingiu o limite de tentativas.")
        await (
            db.table("slicktext_sync_queue")
            .update({"status": "failed", "last_error": "max_attempts"})
            .eq("id", queue_id)
            .execute()
        )
        return

    # Aumenta tentativa
    await (
        db.table("slicktext_sync_queue")
        .update(
            {
                "attempts": attempts + 1,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        .eq("id", queue_id)
        .execute()
    )

    # Extração
    raw_phone = event_data.get("customer_phone")
    products_data = event_data.get("products") or {}
    product_name = products_data.get("name")
    checkouts_data = event_data.get("checkouts") or {}
    quantity = checkouts_data.get("quantity")

    # Pega as contas SlickText mapeadas pro produto (pode ser mais de uma --
    # cada conta active recebe a MESMA informação na sua lista, numa linha
    # própria da fila; a api_key vem do Vault)
    raw_mappings = products_data.get("slicktext_product_lists") or []
    if isinstance(raw_mappings, dict):
        raw_mappings = [raw_mappings]

    if not event_data.get("products"):
        logger.warning(f"[SlickText] Venda sem produto identificado (fila {queue_id}).")
        await (
            db.table("slicktext_sync_queue")
            .update({"status": "failed", "last_error": ERR_PRODUCT_UNKNOWN})
            .eq("id", queue_id)
            .execute()
        )
        return

    # SMS só pras listas da slicktext_product_lists: produto sem lista (ou
    # lista que saiu da tabela depois de enfileirar) não é dessa fila. O
    # trigger já barra a maioria; isto cobre o que entrou antes.
    mappings = [m for m in raw_mappings if m.get("approved_list_id")]
    mapped_ids = {str(m["approved_list_id"]) for m in mappings}
    if (list_id and str(list_id) not in mapped_ids) or not mappings:
        logger.info(
            f"[SlickText] {product_name}: lista {list_id or ''} fora da "
            f"slicktext_product_lists ({ERR_LIST_NOT_MAPPED}). Linha descartada."
        )
        await db.table("slicktext_sync_queue").delete().eq("id", queue_id).execute()
        return

    try:
        credentials = credentials_by_account(
            (
                await retry_transport(
                    lambda: db.rpc("get_slicktext_credentials").execute(),
                    "get_slicktext_credentials",
                )
            ).data
        )
    except Exception as exc:
        # attempts já foi incrementado: volta pra retry e a próxima rodada tenta
        logger.error(f"Erro ao buscar credenciais SlickText ({queue_id}): {exc}")
        await _mark_retry_safely(db, queue_id, "credenciais_indisponiveis")
        return
    if list_id:
        account = credentials.get(item.get("slick_account_id"))
        if not account:
            logger.warning(f"Conta da lista {list_id} não está mais active.")
            await (
                db.table("slicktext_sync_queue")
                .update({"status": "skipped", "last_error": "conta_inativa"})
                .eq("id", queue_id)
                .execute()
            )
            return
        targets = [(list_id, account)]
    else:
        targets = active_list_targets(mappings, "approved_list_id", credentials)
    if not targets:
        logger.warning(
            f"Nenhuma conta active entre as {len(mappings)} com lista mapeada "
            f"para o produto: {product_name}"
        )
        await (
            db.table("slicktext_sync_queue")
            .update({"status": "failed", "last_error": ERR_NO_ACTIVE_ACCOUNT})
            .eq("id", queue_id)
            .execute()
        )
        return

    # Validação
    # linha de lista (list_id) também busca: o telefone do carrinho não fica
    # gravado no evento, só na linha que achou
    if is_empty_phone(raw_phone):
        try:
            raw_phone = await phone_from_order_contact(db, event_data.get("order_id"))
            if raw_phone:
                logger.info(
                    f"[SlickText] Venda sem telefone (fila {queue_id}, produto "
                    f"{product_name}): usando o telefone do webhook do pedido."
                )
                await _save_event_phone(db, item.get("event_id"), raw_phone)
            else:
                raw_phone = await phone_from_cart(db, event_data.get("customer_email"))
        except Exception as exc:
            logger.error(f"Erro ao buscar telefone no carrinho ({queue_id}): {exc}")
            await _mark_retry_safely(db, queue_id, "erro_ao_buscar_carrinho")
            return
        if raw_phone:
            logger.info(
                f"[SlickText] Venda sem telefone (fila {queue_id}, produto "
                f"{product_name}): usando o telefone do carrinho do mesmo email."
            )
        elif _waiting_for_cart(item.get("created_at")):
            # carrinho pode chegar depois da venda: volta pra fila sem gastar
            # tentativa (a snapshot só conta linha final, retry não entra)
            await (
                db.table("slicktext_sync_queue")
                .update(
                    {
                        "status": "retry",
                        "last_error": ERR_WAITING_CART_PHONE,
                        "attempts": attempts,
                    }
                )
                .eq("id", queue_id)
                .execute()
            )
            return

    if is_empty_phone(raw_phone):
        logger.warning(
            f"[SlickText] Telefone VAZIO no evento (fila {queue_id}, produto "
            f"{product_name}): o lead chegou sem telefone."
        )
        await (
            db.table("slicktext_sync_queue")
            .update({"status": "failed", "last_error": ERR_EMPTY_PHONE})
            .eq("id", queue_id)
            .execute()
        )
        return

    formatted_phone = format_phone_local(raw_phone)
    if not formatted_phone:
        # venda de fora (AU, GB...) com telefone em formato local não fecha
        # como EUA: é fora de EUA/Canadá, não telefone inválido
        country = country_to_alpha2(
            (event_data.get("shipping_details") or {}).get("country")
        )
        foreign = foreign_phone_region(raw_phone, country)
        if foreign:
            logger.info(
                f"[SlickText] Telefone {raw_phone!r} é de {foreign}, fora de "
                f"EUA/Canadá (fila {queue_id}, produto {product_name})."
            )
        else:
            logger.warning(
                f"[SlickText] Telefone inválido (fila {queue_id}, produto "
                f"{product_name}): {raw_phone!r}"
            )
        await (
            db.table("slicktext_sync_queue")
            .update(
                {
                    "status": "failed",
                    "last_error": ERR_REGION if foreign else ERR_INVALID_PHONE,
                }
            )
            .eq("id", queue_id)
            .execute()
        )
        return

    if not is_supported_region(formatted_phone):
        logger.info(
            f"[SlickText] Telefone {formatted_phone} é de {phone_region(formatted_phone)}, "
            f"fora de EUA/Canadá (fila {queue_id}, produto {product_name})."
        )
        await (
            db.table("slicktext_sync_queue")
            .update({"status": "failed", "last_error": ERR_REGION})
            .eq("id", queue_id)
            .execute()
        )
        return

    if not list_id:
        abstract_valid = await validate_phone_abstract(formatted_phone)
        if abstract_valid is None:
            await (
                db.table("slicktext_sync_queue")
                .update({"status": "retry", "last_error": ERR_ABSTRACT_API})
                .eq("id", queue_id)
                .execute()
            )
            return
        if abstract_valid is False:
            await (
                db.table("slicktext_sync_queue")
                .update({"status": "failed", "last_error": ERR_ABSTRACT})
                .eq("id", queue_id)
                .execute()
            )
            return

        try:
            await _assign_targets(db, item, targets)
        except Exception as exc:
            logger.error(f"Erro ao dividir {queue_id} por lista: {exc}")
            await _mark_retry_safely(db, queue_id, "erro_ao_dividir_listas")
            return

    # Payload
    payload = {
        "first_name": customer,
        "mobile_number": formatted_phone,
        "opt_in_status": "subscribed",
        "produto": product_name,
        "bottles": str(quantity),
    }

    # Sincronização: esta linha envia só pra primeira lista; as outras têm
    # linha própria e saem na rodada seguinte
    list_id, account = targets[0]
    result = await send_with_account_check(
        partial(
            sync_contact_to_slicktext,
            payload,
            customer,
            list_id,
            api_key=account["api_key"],
            brand_id=account["brand_id"],
        ),
        lambda r: r is SyncResult.ACCOUNT_ERROR,
        account,
        api_url=SETTINGS.slicktext_api_url,
        deactivate=_deactivate_account,
    )

    # Região não suportada é uma característica do telefone, então nenhuma
    # tentativa nova resolve. Erro de conta vai pra retry: se a conta foi
    # inativada, a próxima rodada marca a linha como skipped.
    if result is SyncResult.API_ERROR:
        await (
            db.table("slicktext_sync_queue")
            .update({"status": "retry", "last_error": "slicktext_api_error"})
            .eq("id", queue_id)
            .execute()
        )
    elif result is SyncResult.ACCOUNT_ERROR:
        await (
            db.table("slicktext_sync_queue")
            .update({"status": "retry", "last_error": "slicktext_account_error"})
            .eq("id", queue_id)
            .execute()
        )
    elif result is SyncResult.UNSUPPORTED_REGION:
        await (
            db.table("slicktext_sync_queue")
            .update({"status": "failed", "last_error": ERR_REGION})
            .eq("id", queue_id)
            .execute()
        )
    elif result is SyncResult.OPTED_OUT:
        await (
            db.table("slicktext_sync_queue")
            .update({"status": "skipped", "last_error": ERR_OPTED_OUT})
            .eq("id", queue_id)
            .execute()
        )
    elif result is SyncResult.MISSING_CREDENTIALS:
        await (
            db.table("slicktext_sync_queue")
            .update({"status": "synced", "last_error": "missing_credentials_simulacao"})
            .eq("id", queue_id)
            .execute()
        )
    else:
        await (
            db.table("slicktext_sync_queue")
            .update(
                {
                    "status": "synced",
                    "last_error": None,
                    "sent_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            .eq("id", queue_id)
            .execute()
        )


async def fetch_pending_ids(limit: int = 15, max_retries: int = 2) -> list[str]:
    import time

    db = await get_supabase()

    for attempt in range(1, max_retries + 1):
        start = time.monotonic()
        try:
            res = await (
                db.table("slicktext_sync_queue")
                .select("id")
                .eq("lead_type", "neworder")
                .in_("status", ["pending", "retry"])
                .lt("attempts", MAX_ATTEMPTS)
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            logger.info(
                f"fetch_pending_ids: concluída em {time.monotonic() - start:.2f}s"
            )
            return [row["id"] for row in (res.data or [])]

        except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError) as exc:
            wait = 2**attempt
            logger.warning(
                f"fetch_pending_ids: tentativa {attempt}/{max_retries} falhou "
                f"após {time.monotonic() - start:.2f}s ({type(exc).__name__}). "
                f"Retentando em {wait}s..."
            )
            if attempt == max_retries:
                logger.error(f"fetch_pending_ids: esgotou {max_retries} tentativas.")
                raise
            await asyncio.sleep(wait)


async def process_single_item(queue_id: str) -> None:
    db = await get_supabase()
    res = await retry_transport(
        lambda: db.table("slicktext_sync_queue")
        .select(
            "id, event_id, attempts, list_id, slick_account_id, created_at, "
            "events(order_id, customer_name, customer_email, customer_phone, shipping_details, "
            "products(name, slicktext_product_lists(approved_list_id, "
            "slicktext_accounts(id))), checkouts(quantity))"
        )
        .eq("id", queue_id)
        .single()
        .execute(),
        f"buscar item {queue_id} da fila",
    )

    item = res.data
    if not item:
        logger.warning(f"Item {queue_id} não encontrado na fila (já processado?).")
        return

    await process_queue_item(item)


async def run_pipeline() -> None:
    logger.info("Buscando aprovações pendentes para o SlickText...")

    pending_ids = await fetch_pending_ids(limit=15)
    if not pending_ids:
        logger.info("Nada pendente na fila de Compras Aprovadas.")
        return

    logger.info(f"Processando {len(pending_ids)} compra(s) aprovada(s)...")

    for queue_id in pending_ids:
        # um item com erro não derruba o resto da rodada (no worker cada item
        # já é um job separado; isso aqui é pra rodar o script na mão)
        try:
            await process_single_item(queue_id)
        except Exception:
            logger.exception(f"Falha ao processar item {queue_id}")

    logger.info("Rodada concluída.")


if __name__ == "__main__":
    asyncio.run(run_pipeline())
