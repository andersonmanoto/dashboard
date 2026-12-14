import asyncio
import logging
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial
from typing import Awaitable, Callable, Optional
import requests
import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberFormat

from app.config import Settings
from app.models.enums import NetworkType
from app.repositories.database import DatabaseRepository
from app.services.slicktext_accounts import (
    ACCOUNT_ERROR_STATUSES,
    active_list_targets,
    credentials_by_account,
    deactivation_fields,
    retry_transport,
    send_with_account_check,
)
from app.services.slicktext_errors import (
    ERR_ABSTRACT,
    ERR_ABSTRACT_API,
    ERR_EMPTY_PHONE,
    ERR_INVALID_PHONE,
    ERR_LIST_NOT_MAPPED,
    ERR_NO_ACTIVE_ACCOUNT,
    ERR_OPTED_OUT,
    ERR_REGION,
    SLICKTEXT_REGION_ERROR,
    is_empty_phone,
    is_opted_out,
    is_supported_region,
    phone_region,
)
from app.utils.formatters import country_to_alpha2

logger = logging.getLogger(__name__)

# Escopo de SMS de carrinho abandonado: só EUA e Canadá por enquanto.
SMS_ALLOWED_COUNTRIES = {"US", "CA"}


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


def validate_phone_abstract(formatted_phone: str, api_key: str) -> Optional[bool]:
    if not api_key:
        logger.error("ABSTRACT_API_KEY não configurada.")
        return None

    try:
        response = requests.get(
            "https://phoneintelligence.abstractapi.com/v1/",
            params={"api_key": api_key, "phone": formatted_phone},
            timeout=10,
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
        line_type = str(data.get("phone_carrier", {}).get("line_type", "")).lower()
        is_mobile = line_type == "mobile"

        # A AbstractAPI não identifica a operadora de número canadense (linha
        # sempre volta "unknown", mesmo pra celular de verdade -- confirmado
        # comparando com número de UK, que sempre retorna "mobile" certo;
        # provável lacuna deles pro NANP/CA). Sem esse relaxamento, 100% dos
        # números do Canadá são reprovados aqui independente de serem
        # celular ou não.
        country_code = str(data.get("phone_location", {}).get("country_code", "")).upper()
        if country_code == "CA" and line_type == "unknown":
            is_mobile = True

        if is_mobile and is_valid and is_active:
            return True

        logger.warning(f"Telefone {formatted_phone} rejeitado pela AbstractAPI.")
        return False
    except requests.RequestException as exc:
        logger.error(f"Erro AbstractAPI: {exc}")
        if exc.response is not None:
            logger.error(f"Resposta de erro da AbstractAPI: {exc.response.text}")
        return None


class SendResult(Enum):
    SUCCESS = auto()
    FAILED = auto()
    ACCOUNT_ERROR = auto()  # 401/404: a conta pode ter caído (ver slicktext_accounts.py)
    UNSUPPORTED_REGION = auto()  # SlickText recusou o país do telefone
    OPTED_OUT = auto()  # contato já existe e está unsubscribed (mandou STOP)


def _failure(response: Optional[requests.Response]) -> SendResult:
    if response is not None and response.status_code in ACCOUNT_ERROR_STATUSES:
        return SendResult.ACCOUNT_ERROR
    return SendResult.FAILED


def _deactivate_account(db_repo: DatabaseRepository, account_id: str) -> bool:
    """Inativa só se ainda estiver active; True se mudou a linha."""
    res = (
        db_repo.client.table("slicktext_accounts")
        .update(deactivation_fields())
        .eq("id", account_id)
        .eq("status", "active")
        .execute()
    )
    return bool(res.data)


def _sync_to_slicktext(
    payload: dict,
    customer: str,
    target_list_id: int,
    *,
    api_key: str,
    brand_id: str,
    api_url: str,
) -> SendResult:
    if not api_key or not brand_id:
        logger.error("[SlickText] Credenciais não configuradas. Abortando.")
        return SendResult.FAILED

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    base_url = f"{api_url}/brands/{brand_id}"
    contact_id = None
    mobile_number = payload.get("mobile_number")

    logger.info(
        f"--- [SlickText START] Sincronizando '{customer}' ({mobile_number}) para a Lista {target_list_id} ---"
    )

    try:
        # Passo 1: Tentar Criar
        logger.info(
            f"[SlickText] Passo 1: Disparando POST /contacts para criação. Payload: {payload}"
        )
        resp_create = requests.post(
            f"{base_url}/contacts",
            json=payload,
            headers=headers,
            timeout=10,
        )
        resp_create.raise_for_status()
        contact_id = resp_create.json().get("contact_id")
        logger.info(
            f"[SlickText] SUCESSO: Contato INÉDITO criado. ID retornado: {contact_id}"
        )

    except requests.exceptions.HTTPError as exc:
        status = exc.response.status_code
        error_msg = exc.response.text.lower()
        logger.warning(
            f"[SlickText] O POST retornou HTTP {status}. Resposta da API: {exc.response.text}"
        )

        # Passo 1.1: Tratar duplicidade APENAS se o erro for 409 ou se (400, 422) mencionar "exists" ou "already".
        is_duplicate = status == 409 or (
            status in (400, 422) and ("exists" in error_msg or "already" in error_msg)
        )

        if is_duplicate:
            logger.info(
                f"[SlickText] Passo 1.1: O contato {mobile_number} já existe. Buscando ID numérico para atualização..."
            )

            try:
                search_params = {"mobile_number": mobile_number}

                resp_search = requests.get(
                    f"{base_url}/contacts",
                    params=search_params,
                    headers=headers,
                    timeout=10,
                )
                resp_search.raise_for_status()

                search_data = resp_search.json()
                contacts_list = search_data.get("data", [])

                logger.info(
                    f"[SlickText] Busca retornou {len(contacts_list)} contato(s) para {mobile_number}."
                )

                for contact in contacts_list:
                    if contact.get("mobile_number") == mobile_number:
                        if is_opted_out(contact):
                            logger.info(
                                f"[SlickText] {mobile_number} está unsubscribed nesta "
                                "conta (pediu pra sair). Não reinscreve."
                            )
                            return SendResult.OPTED_OUT
                        contact_id = contact.get("contact_id")
                        break

                if contact_id:
                    logger.info(
                        f"[SlickText] MATCH ENCONTRADO! ID do contato: {contact_id}"
                    )

                    resp_put = requests.put(
                        f"{base_url}/contacts/{contact_id}",
                        json=payload,
                        headers=headers,
                        timeout=10,
                    )
                    resp_put.raise_for_status()

                    logger.info(
                        f"[SlickText] SUCESSO: Dados do contato {contact_id} atualizados!"
                    )
                else:
                    logger.error(
                        f"[SlickText] ERRO FATAL: O telefone {mobile_number} não foi encontrado na busca de duplicados. "
                        f"Resposta bruta: {search_data}"
                    )
                    return SendResult.FAILED

            except requests.RequestException as update_exc:
                logger.error(
                    f"[SlickText] ERRO DE REDE ao buscar/atualizar contato: {update_exc}"
                )
                if update_exc.response is not None:
                    logger.error(
                        f"[SlickText] Detalhes do erro: {update_exc.response.text}"
                    )
                return _failure(update_exc.response)
            except Exception as unexpected_exc:
                # Pega qualquer coisa que não seja erro de rede (JSON malformado, chave
                # faltando, etc.) pra nunca mais morrer em silêncio sem logar nada.
                logger.exception(
                    f"[SlickText] ERRO INESPERADO ao buscar/atualizar contato {mobile_number}: {unexpected_exc}"
                )
                return SendResult.FAILED
        else:
            if SLICKTEXT_REGION_ERROR in error_msg:
                logger.warning(
                    f"[SlickText] Região do telefone {mobile_number} recusada pela SlickText."
                )
                return SendResult.UNSUPPORTED_REGION
            logger.error("[SlickText] Erro na criação (não é duplicidade). Abortando.")
            return _failure(exc.response)

    except requests.RequestException as exc:
        logger.error(f"[SlickText] ERRO DE REDE ao criar contato: {exc}")
        return SendResult.FAILED

    # Validação de segurança antes de adicionar na lista
    if not contact_id:
        logger.error("[SlickText] Falha na obtenção do contact_id. Abortando Passo 2.")
        return SendResult.FAILED

    # Passo 2: Adicionar à Lista
    try:
        logger.info(
            f"[SlickText] Passo 2: Vinculando contato ID {contact_id} à Lista {target_list_id}..."
        )
        resp_list = requests.post(
            f"{base_url}/lists/contacts",
            json=[{"contact_id": contact_id, "lists": [target_list_id]}],
            headers=headers,
            timeout=10,
        )
        resp_list.raise_for_status()
        logger.info(
            f"--- [SlickText END] '{customer}' adicionado com sucesso na lista {target_list_id}. ---"
        )
        return SendResult.SUCCESS

    except requests.RequestException as exc:
        logger.error(f"[SlickText] ERRO ao adicionar na lista: {exc}")
        if exc.response is not None:
            logger.error(f"[SlickText] Resposta de erro da lista: {exc.response.text}")
        return _failure(exc.response)


AssignTargets = Callable[[list[tuple[str, dict]]], Awaitable[list[tuple[str, dict]]]]


@dataclass(frozen=True)
class AbandonOutcome:
    """Resultado do envio de um abandono, gravado na slicktext_sync_queue."""

    status: str  # "synced" | "skipped" | "retry" | "discard" (apaga a linha)
    reason: Optional[str] = None

    @classmethod
    def synced(cls) -> "AbandonOutcome":
        return cls("synced")

    @classmethod
    def skipped(cls, reason: str) -> "AbandonOutcome":
        return cls("skipped", reason)

    @classmethod
    def retry(cls, reason: str) -> "AbandonOutcome":
        return cls("retry", reason)

    @classmethod
    def discard(cls, reason: str) -> "AbandonOutcome":
        return cls("discard", reason)


async def process_slicktext_sync_task(
    payload: dict,
    settings: Settings,
    db_repo: DatabaseRepository,
    platform: str = NetworkType.BUYGOODS.value,
    list_id: Optional[str] = None,
    assign_targets: Optional[AssignTargets] = None,
) -> AbandonOutcome:
    """
    Envia um carrinho abandonado pro SlickText (SMS). Chamado pelo cron da
    slicktext_sync_queue (worker.py), que grava o resultado devolvido.

    `platform` é a rede de origem do carrinho abandonado (valor de
    NetworkType) -- vai pro custom field `plataforma` do contato e decide
    como montar a url_abandonada.

    `list_id` vem da linha já dividida da fila: envia só pra essa lista e não
    valida o telefone de novo. `assign_targets` divide a linha do lead depois
    da validação e devolve as listas que esta chamada deve enviar. Sem os dois
    (backfill), envia pra todas as listas do produto.

    Devolve AbandonOutcome: synced, skipped (descarte de propósito, com o
    motivo) ou retry (erro temporário -- o cron tenta de novo).
    """
    customer_name = payload.get("name", "")
    raw_phone = payload.get("phone", "")
    product_codename = payload.get("product_codename", "")
    country = payload.get("country", "US")

    # 1. Busca nome real do produto, URL, quantity, aff_id_sms e o mapeamento
    # de lista/conta SlickText (slicktext_product_lists -> slicktext_accounts)
    # no Supabase
    # client do Supabase aqui é síncrono: roda em thread pra não travar o
    # event loop, com retry em falha de transporte
    def fetch_checkout():
        return (
            db_repo.client.table("checkouts")
            .select(
                "url, quantity, products(name, aff_id_sms, "
                "slicktext_product_lists(abandoned_list_id, "
                "slicktext_accounts(id)))"
            )
            .eq("checkout_code", product_codename)
            .limit(1)
            .execute()
        )

    try:
        res = await retry_transport(
            partial(asyncio.to_thread, fetch_checkout),
            f"buscar checkout '{product_codename}'",
        )

        if not res.data:
            logger.warning(
                f"Checkout não encontrado para o codename: {product_codename}"
            )
            return AbandonOutcome.skipped(f"checkout não encontrado: {product_codename}")

        checkout_data = res.data[0]
        checkout_url = checkout_data.get("url", "")
        bottles_quantity = checkout_data.get("quantity", "")

        if not checkout_data.get("products"):
            logger.warning(
                f"Produto não encontrado para o codename: {product_codename}"
            )
            return AbandonOutcome.skipped(f"produto não encontrado: {product_codename}")

        product_info = checkout_data["products"]
        product_name = product_info.get("name")
        aff_id_sms = product_info.get("aff_id_sms")

        # PagAmerican: checkouts.url é só o link puro do checkout
        # (https://pay.pagamerican.app/<offerCode>, sem query string), e o
        # aff_id_sms é um ID de afiliado da BuyGoods -- concatenar
        # "&aff_id=" ali gerava link quebrado. Vai a url bruta.
        # DigiStore24: aff_id_sms também é da BuyGoods; vai a url bruta, e
        # vazia se o checkout ainda não tiver url cadastrada.
        # JVZoo: checkouts.url é https://www.jvzoo.com/b/<conta>/<produto>/99,
        # sem query string, e o parâmetro de afiliado de lá é `aid` -- o
        # "&aff_id=" quebraria o link. Vai a url bruta também.
        if platform in (
            NetworkType.PAGAMERICAN.value,
            NetworkType.DIGISTORE24.value,
            NetworkType.JVZOO.value,
        ):
            url_abandonada_final = checkout_url or ""
        else:
            # BuyGoods: sem afiliado SMS cadastrado o lead vai mesmo assim,
            # com aff_id=0 (antes a linha era pulada).
            url_abandonada_final = f"{checkout_url}&aff_id={aff_id_sms or 0}"

    except Exception as e:
        logger.error(
            f"Erro ao buscar dados no banco para o codename '{product_codename}': {e}"
        )
        return AbandonOutcome.retry(f"erro ao buscar checkout: {e}")

    # 2. Pega as contas SlickText mapeadas pro produto (pode ser mais de uma
    # -- envia a MESMA informação pra cada conta active, cada qual com seu
    # próprio list_id; a api_key vem do Vault)
    raw_mappings = product_info.get("slicktext_product_lists") or []
    if isinstance(raw_mappings, dict):
        raw_mappings = [raw_mappings]

    mappings = [m for m in raw_mappings if m.get("abandoned_list_id")]
    if not mappings:
        logger.info(
            f"SlickText: '{product_name}' sem lista de abandono na "
            "slicktext_product_lists. Linha descartada."
        )
        return AbandonOutcome.discard(ERR_LIST_NOT_MAPPED)
    if list_id and str(list_id) not in {str(m["abandoned_list_id"]) for m in mappings}:
        logger.info(
            f"SlickText: lista {list_id} saiu da slicktext_product_lists "
            f"('{product_name}'). Linha descartada."
        )
        return AbandonOutcome.discard(ERR_LIST_NOT_MAPPED)

    try:
        credentials = credentials_by_account(
            (
                await retry_transport(
                    partial(
                        asyncio.to_thread,
                        lambda: db_repo.client.rpc("get_slicktext_credentials").execute(),
                    ),
                    "get_slicktext_credentials",
                )
            ).data
        )
    except Exception as e:
        logger.error(f"[SlickText] Erro ao buscar credenciais das contas: {e}")
        return AbandonOutcome.retry(f"erro ao buscar credenciais: {e}")

    targets = active_list_targets(mappings, "abandoned_list_id", credentials)
    if list_id:
        targets = [target for target in targets if str(target[0]) == str(list_id)]
    if not targets:
        logger.warning(
            f"SlickText: nenhuma conta active entre as {len(mappings)} com lista "
            f"mapeada para o produto '{product_name}'."
        )
        return AbandonOutcome.skipped(ERR_NO_ACTIVE_ACCOUNT)

    # 3. Valida telefone
    # BUG histórico: antes disso, qualquer país diferente de "US"/"united
    # states" passava o NOME cru (ex: "United Kingdom") pro phonenumbers,
    # que exige ISO alpha-2 -- number.parse() estourava NumberParseException
    # pra praticamente todo telefone em formato local (sem código de país),
    # descartando silenciosamente clientes fora dos EUA. Ver country_to_alpha2.
    country_code = country_to_alpha2(country) or "US"

    if country_code not in SMS_ALLOWED_COUNTRIES:
        logger.info(
            f"SlickText ignorado: país '{country}' ({country_code}) fora do "
            f"escopo {sorted(SMS_ALLOWED_COUNTRIES)} (codename: {product_codename})."
        )
        return AbandonOutcome.skipped(ERR_REGION)

    if is_empty_phone(raw_phone):
        logger.warning(
            f"SlickText: telefone VAZIO no carrinho abandonado ({product_codename}): "
            "o lead chegou sem telefone."
        )
        return AbandonOutcome.skipped(ERR_EMPTY_PHONE)

    formatted_phone = format_phone_local(raw_phone, country_code)
    if not formatted_phone:
        logger.warning(
            f"SlickText: telefone inválido no carrinho abandonado ({product_codename}, "
            f"{country_code}): {raw_phone!r}"
        )
        return AbandonOutcome.skipped(ERR_INVALID_PHONE)

    if not is_supported_region(formatted_phone):
        # país do checkout pode ser US e o número ser de Porto Rico (+1 787)
        logger.info(
            f"SlickText ignorado: telefone {formatted_phone} é de "
            f"{phone_region(formatted_phone)}, fora de EUA/Canadá ({product_codename})."
        )
        return AbandonOutcome.skipped(ERR_REGION)

    if not list_id:
        # requests é síncrono: roda em thread pra não travar o event loop
        phone_ok = await asyncio.to_thread(
            validate_phone_abstract, formatted_phone, settings.abstract_api_key
        )
        if phone_ok is None:
            return AbandonOutcome.retry(ERR_ABSTRACT_API)
        if not phone_ok:
            return AbandonOutcome.skipped(ERR_ABSTRACT)

    if assign_targets:
        targets = await assign_targets(targets)

    # 4. Envia para SlickText (Formato plano/flat)
    slicktext_payload = {
        "first_name": customer_name,
        "mobile_number": formatted_phone,
        "opt_in_status": "subscribed",
        "produto": product_name,
        "url_abandonada": url_abandonada_final,
        "bottles": str(bottles_quantity),
        "plataforma": platform,
    }

    failures = []
    opted_out = []
    for list_id, account in targets:
        # requests é síncrono: roda em thread pra não travar o event loop
        # durante as tentativas
        result = await send_with_account_check(
            partial(
                asyncio.to_thread,
                _sync_to_slicktext,
                slicktext_payload,
                customer_name,
                list_id,
                api_key=account["api_key"],
                brand_id=account["brand_id"],
                api_url=settings.slicktext_api_url,
            ),
            lambda result: result is SendResult.ACCOUNT_ERROR,
            account,
            api_url=settings.slicktext_api_url,
            deactivate=partial(asyncio.to_thread, _deactivate_account, db_repo),
        )
        if result is SendResult.UNSUPPORTED_REGION:
            # é do telefone, não da conta: nenhuma conta/tentativa resolve
            return AbandonOutcome.skipped(ERR_REGION)
        if result is SendResult.OPTED_OUT:
            # vale só pra esta conta; as outras seguem
            opted_out.append(account.get("name"))
            continue
        if result is not SendResult.SUCCESS:
            failures.append(f"{account.get('name')}: {result.name}")

    if failures:
        # Retry reenvia pra todas as contas; a que já recebeu só atualiza o
        # contato (POST duplicado -> 409 -> PUT).
        return AbandonOutcome.retry(
            f"falha em {len(failures)}/{len(targets)} conta(s): " + "; ".join(failures)
        )
    if opted_out and len(opted_out) == len(targets):
        return AbandonOutcome.skipped(ERR_OPTED_OUT)
    return AbandonOutcome.synced()
