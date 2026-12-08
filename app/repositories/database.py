from functools import lru_cache
import time
import httpx
from datetime import datetime, timezone
from typing import Dict, Optional, Union
from uuid import UUID

from config import Settings
from loguru import logger
from models.enums import NetworkType
from services.slicktext_accounts import split_queue_rows, target_fields
from models.schemas import (
    Affiliate,
    CheckoutInfo,
    MissingCodename,
    NormalizedEvent,
    SalesStatus,
)
from supabase import create_client, ClientOptions


class DatabaseRepository:
    """
    Repositório central para operações no Supabase.

    Gerencia afiliados, checkouts, logs de erro, networks normalizadas
    e o ciclo de vida dos eventos na 'Inbox'.
    """

    def __init__(self, settings: Settings):
        if not settings.supabase_url or not settings.supabase_key:
            raise ValueError("Credenciais do Supabase não configuradas")

        self.client = create_client(
            settings.supabase_url,
            settings.supabase_key,
            options=ClientOptions(postgrest_client_timeout=30),
        )

        # Substitui session com pool configurado e keepalive curto
        self.client.postgrest.session = httpx.Client(
            timeout=httpx.Timeout(30.0, connect=10.0),
            limits=httpx.Limits(
                max_connections=20,
                max_keepalive_connections=10,
                keepalive_expiry=20.0,  # descarta idle antes do Supabase fechar (~30s)
            ),
            headers=self.client.postgrest.session.headers,
        )

        # Caches de instância
        self._networks_cache: Dict[str, str] = {}
        self._checkout_cache: Dict[str, CheckoutInfo] = {}
        self._product_name_cache: Dict[str, str] = {}
        # Dimensões do roteamento de leads (checkouts editáveis no painel:
        # cache com validade, não pra sempre como os de cima)
        self._routing_dims_cache: Dict[str, tuple[float, dict]] = {}

    def load_networks_cache(self) -> None:
        """
        Carrega todas as redes do banco para a memória na inicialização.
        Chamado pelo lifespan no main.py.
        """
        try:
            response = self.client.table("networks").select("id, name").execute()

            if response.data:
                self._networks_cache.clear()
                for row in response.data:
                    self._networks_cache[row["name"]] = row["id"]

                logger.info(
                    f"Cache de Networks carregado: {len(self._networks_cache)} redes."
                )
        except Exception as e:
            logger.error(f"Erro ao carregar cache de networks: {e}")

    def get_network_id(self, network_name: Union[str, NetworkType]) -> Optional[str]:
        """
        Busca o UUID da rede. Se não existir no cache/banco, CRIA automaticamente.
        """
        name = (
            network_name.value
            if isinstance(network_name, NetworkType)
            else str(network_name)
        )

        if name in self._networks_cache:
            return self._networks_cache[name]

        try:
            logger.warning(f"Rede nova detectada: '{name}'. Criando registro...")

            response = (
                self.client.table("networks")
                .upsert({"name": name}, on_conflict="name")
                .execute()
            )

            if response.data:
                new_id = response.data[0]["id"]
                self._networks_cache[name] = new_id
                return new_id

            # Fallback: busca o ID se upsert não retornou dados
            response = (
                self.client.table("networks")
                .select("id")
                .eq("name", name)
                .single()
                .execute()
            )

            if response.data:
                existing_id = response.data["id"]
                self._networks_cache[name] = existing_id
                return existing_id

            return None

        except Exception as e:
            logger.error(f"Erro crítico ao resolver network_id para '{name}': {e}")
            return None

    @lru_cache(maxsize=1)
    def get_default_tear_id(self) -> Optional[UUID]:
        """
        Busca o ID do Tear padrão (Number 0).
        """
        try:
            response = (
                self.client.table("tears")
                .select("id")
                .eq("tear_number", 0)
                .limit(1)
                .execute()
            )

            if response.data:
                return UUID(response.data[0]["id"])

            logger.warning("ALERTA: Tear Number 0 não encontrado no banco!")
            return None

        except Exception as e:
            logger.error(f"Erro ao buscar default tear id: {e}")
            return None

    def get_affiliate_by_external_id(
        self,
        network: Union[NetworkType, str],
        aff_id: str,
        account_id: Optional[str] = None,
    ) -> Optional[Affiliate]:
        """
        Busca um afiliado pelo seu ID na plataforma de origem e, se fornecido, pelo account_id.
        """
        network_value = network.value if isinstance(network, NetworkType) else network

        try:
            net_id_str = self.get_network_id(network)

            # Monta a query base
            query = (
                self.client.table("affiliates")
                .select("*")
                .eq("aff_id", aff_id)
                .eq("network_id", net_id_str)
            )

            # Adiciona o filtro de account_id dinamicamente se ele existir
            if account_id:
                query = query.eq("account_id", str(account_id))

            response = query.limit(1).execute()

            if response.data:
                row_data = response.data[0]
                row_data["network"] = network_value
                return Affiliate(**row_data)

            return None

        except Exception as e:
            logger.error(
                f"Erro ao buscar afiliado {aff_id} (network={network_value}, account={account_id}): {e}"
            )
            return None

    def get_affiliate_by_name(
        self,
        network: Union[NetworkType, str],
        aff_name: str,
        account_id: Optional[str] = None,
    ) -> Optional[Affiliate]:
        """
        Busca um afiliado pelo nome exato (mesmo network/account_id).

        Fallback usado quando a mesma plataforma expõe o mesmo afiliado real
        com esquemas de ID diferentes em endpoints diferentes (ex: a
        PagAmerican usa `affiliateId` numérico no REST e `affiliation.code`
        alfanumérico no webhook, pro mesmo afiliado) -- sem isso, cada
        esquema criaria sua própria linha duplicada em `affiliates` pro
        mesmo afiliado. Escopado por account_id igual `get_affiliate_by_external_id`
        de propósito: BuyGoods depende de manter contas diferentes com o
        mesmo aff_name ("Tiger Offers") como linhas separadas, e isso só
        funciona porque cada uma tem seu próprio account_id.
        """
        network_value = network.value if isinstance(network, NetworkType) else network

        try:
            net_id_str = self.get_network_id(network)

            query = (
                self.client.table("affiliates")
                .select("*")
                .eq("aff_name", aff_name)
                .eq("network_id", net_id_str)
            )

            if account_id:
                query = query.eq("account_id", str(account_id))

            response = query.limit(1).execute()

            if response.data:
                row_data = response.data[0]
                row_data["network"] = network_value
                return Affiliate(**row_data)

            return None

        except Exception as e:
            logger.error(
                f"Erro ao buscar afiliado por nome '{aff_name}' "
                f"(network={network_value}, account={account_id}): {e}"
            )
            return None

    def create_affiliate(self, affiliate: Affiliate) -> Optional[Affiliate]:
        """
        Cadastra um novo afiliado no banco de dados.
        """
        try:
            net_id_str = self.get_network_id(affiliate.network)
            if net_id_str:
                affiliate.network_id = UUID(net_id_str)

            data = affiliate.model_dump(
                mode="json",
                exclude={"id", "network"},
                exclude_none=True,
            )

            # Atenção: a regra de on_conflict agora inclui account_id
            response = (
                self.client.table("affiliates")
                .upsert(data, on_conflict="aff_id, network_id, account_id")
                .execute()
            )

            if response.data:
                row_data = response.data[0]
                row_data["network"] = affiliate.network
                return Affiliate(**row_data)

            return None

        except Exception as e:
            logger.error(f"Erro ao criar/atualizar afiliado: {e}")
            return None

    def get_checkout_by_code(
        self, code: str, account_id: Optional[str] = None
    ) -> Optional[CheckoutInfo]:
        """
        Busca informações de checkout baseadas no código do produto (codename).
        """
        cache_key = f"{code}:{account_id}"

        if cache_key in self._checkout_cache:
            return self._checkout_cache[cache_key]

        try:
            query = (
                self.client.table("checkouts")
                .select("id, product_id, funnel_stage, funnel_number, account_id")
                .eq("checkout_code", code)
            )

            if account_id:
                query = query.eq("account_id", str(account_id))

            response = query.limit(1).execute()

            if not response.data:
                return None

            row = response.data[0]
            result = CheckoutInfo(
                checkout_id=row["id"],
                product_id=row["product_id"],
                funnel_stage=row.get("funnel_stage"),
                funnel_number=row.get("funnel_number"),
            )

            self._checkout_cache[cache_key] = result
            return result

        except Exception:
            logger.exception(
                "Erro ao buscar checkout %s (Account %s)",
                code,
                account_id,
            )
            return None

    def find_checkout_by_product_name(
        self, product_name: str
    ) -> Optional[CheckoutInfo]:
        """
        Busca fallback por nome do produto (Partial Match).
        """
        if not product_name:
            return None

        try:
            clean_input = product_name.lower().replace(" ", "")

            products_response = (
                self.client.table("products").select("id, name").execute()
            )

            if not products_response.data:
                return None

            products = sorted(
                products_response.data,
                key=lambda x: len(x.get("name", "")),
                reverse=True,
            )

            for product in products:
                db_name = product.get("name", "").lower().replace(" ", "")
                if db_name and db_name in clean_input:
                    logger.info(
                        f"Match por nome: '{product_name}' -> '{product['name']}'"
                    )
                    return self._get_checkout_by_product_id(product["id"])

            return None

        except Exception as e:
            logger.error(f"Erro na busca por nome de produto: {e}")
            return None

    def get_product_name(self, product_id) -> Optional[str]:
        """
        Resolve o nome oficial do produto (products.name) a partir do
        product_id. Usado pro lead da Nuyu, que precisa do nome canônico
        do produto, não do nome/variante que a rede manda no payload.
        """
        if not product_id:
            return None

        cache_key = str(product_id)
        if cache_key in self._product_name_cache:
            return self._product_name_cache[cache_key]

        try:
            response = (
                self.client.table("products")
                .select("name")
                .eq("id", cache_key)
                .limit(1)
                .execute()
            )
            if not response.data:
                return None

            name = response.data[0].get("name")
            if name:
                self._product_name_cache[cache_key] = name
            return name

        except Exception as e:
            logger.error(f"Erro ao buscar nome do produto {product_id}: {e}")
            return None

    # --- Roteamento de leads por canal -------------------------------------

    ROUTING_DIMS_TTL = 600.0

    def fetch_lead_routing_config(self) -> tuple[list[dict], list[dict]]:
        """
        channels + lead_channel_rules ativas (loader do LeadRouter). Erro
        propaga: o LeadRouter decide o que fazer (última leitura boa ou
        deixa passar).
        """
        channels = (
            self.client.table("channels")
            .select("id, slug, is_active")
            .execute()
        ).data or []
        rules = (
            self.client.table("lead_channel_rules")
            .select(
                "id, channel_id, lead_type, network_id, niche_id, product_id, "
                "quantity, ticket, language, priority, is_active, starts_at, "
                "ends_at, created_at"
            )
            .eq("is_active", True)
            .execute()
        ).data or []
        return channels, rules

    def _cached_routing_dims(self, key: str, fetch) -> dict:
        now = time.monotonic()
        cached = self._routing_dims_cache.get(key)
        if cached and now - cached[0] < self.ROUTING_DIMS_TTL:
            return cached[1]
        try:
            value = fetch() or {}
        except Exception as e:
            logger.error(f"Erro ao buscar dimensões de roteamento ({key}): {e}")
            return cached[1] if cached else {}
        self._routing_dims_cache[key] = (now, value)
        return value

    def get_checkout_routing_dims(self, checkout_id) -> dict:
        """{quantity, ticket, language} do checkout ({} se não achar)."""
        if not checkout_id:
            return {}
        key = f"checkout:{checkout_id}"

        def fetch():
            rows = (
                self.client.table("checkouts")
                .select("quantity, ticket, language")
                .eq("id", str(checkout_id))
                .limit(1)
                .execute()
            ).data
            return rows[0] if rows else {}

        return self._cached_routing_dims(key, fetch)

    def get_product_niche_id(self, product_id) -> Optional[str]:
        if not product_id:
            return None
        key = f"product:{product_id}"

        def fetch():
            rows = (
                self.client.table("products")
                .select("niche_id")
                .eq("id", str(product_id))
                .limit(1)
                .execute()
            ).data
            return rows[0] if rows else {}

        return self._cached_routing_dims(key, fetch).get("niche_id")

    def get_event_routing_fields(self, event_id) -> Optional[dict]:
        """Campos da events usados no contexto de compra (SalesBound)."""
        try:
            rows = (
                self.client.table("events")
                .select("id, network_id, product_id, checkout_id, lang, funnel_stage, is_test")
                .eq("id", str(event_id))
                .limit(1)
                .execute()
            ).data
            return rows[0] if rows else None
        except Exception as e:
            logger.error(f"Erro ao buscar evento {event_id} pro roteamento: {e}")
            return None

    def _get_checkout_by_product_id(self, product_id: UUID) -> Optional[CheckoutInfo]:
        try:
            response = (
                self.client.table("checkouts")
                .select("id, product_id, funnel_stage, funnel_number")
                .eq("product_id", str(product_id))
                .limit(1)
                .execute()
            )

            if response.data:
                row = response.data[0]
                return CheckoutInfo(
                    checkout_id=row["id"],
                    product_id=row["product_id"],
                    funnel_stage=row.get("funnel_stage"),
                    funnel_number=row.get("funnel_number"),
                )

            return None

        except Exception as e:
            logger.error(f"Erro ao buscar checkout por product_id: {e}")
            return None

    def save_event_transaction(
        self, event: NormalizedEvent, status: Optional[SalesStatus] = None
    ) -> Optional[dict]:
        """
        Persiste o Evento e o Status Financeiro atomicamente.
        """
        try:
            net_id_str = self.get_network_id(event.network)
            if net_id_str:
                event.network_id = UUID(net_id_str)

            if status:
                status.network_id = event.network_id

            event_json = event.model_dump(mode="json", exclude_none=True)

            status_json = None
            if status:
                status_json = status.model_dump(
                    mode="json", exclude={"event_id"}, exclude_none=True
                )

            response = self.client.rpc(
                "save_event_transaction",
                {"event_data": event_json, "status_data": status_json},
            ).execute()

            if response.data:
                saved_data = response.data
                event_id = (
                    saved_data.get("id") if isinstance(saved_data, dict) else "N/A"
                )
                logger.info(
                    f"Transação OK | Order: {event.order_id} |"
                    f"NetID: {event.network_id} | DB_ID: {event_id}"
                )
                return saved_data

            return None

        except Exception as e:
            logger.error(f"Erro na transação RPC: {e}")
            raise e

    def event_exists(self, order_id: str, action_type: str) -> bool:
        """
        Verifica se já existe um evento com esse order_id + action_type.

        Usado pela importação retroativa de planilhas (SpreadsheetRetro), que
        não tem rastro no webhook_inbox pra detectar reprocessamento de uma
        mesma linha/relatório.
        """
        response = (
            self.client.table("events")
            .select("id")
            .eq("order_id", order_id)
            .eq("action_type", action_type)
            .limit(1)
            .execute()
        )
        return bool(response.data)

    def register_missing_codename(self, data: MissingCodename) -> None:
        """
        Registra falha na identificação de produto.
        """
        try:
            payload = data.model_dump(mode="json")

            response = (
                self.client.table("missing_codenames")
                .upsert(
                    payload,
                    on_conflict="order_id,codename,account_id",
                    ignore_duplicates=True,
                )
                .execute()
            )

            if response.data:
                saved_id = response.data[0].get("id")
                logger.info(f"Missing Codename salvo: {data.codename} | ID: {saved_id}")

        except Exception as e:
            logger.error(f"Erro ao salvar missing_codename: {e}")

    def get_missing_codenames(self, limit: int = 100) -> list[dict]:
        try:
            response = (
                self.client.table("missing_codenames")
                .select("*")
                .eq("is_resolved", False)
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            return response.data
        except Exception as e:
            logger.error(f"Erro ao buscar missing_codenames: {e}")
            return []

    def create_inbox_entry(self, network: str, payload: dict) -> str:
        """
        Registra um novo webhook cru na tabela Inbox.
        Retry automático em erros transientes de conexão.
        """
        data = {"network": network, "payload": payload, "status": "pending"}

        for attempt in range(3):
            try:
                response = self.client.table("webhook_inbox").insert(data).execute()
                if response.data:
                    return response.data[0]["id"]
                return None

            except (httpx.ConnectTimeout, httpx.RemoteProtocolError) as e:
                wait = 2**attempt
                logger.warning(
                    f"Supabase transient error (attempt={attempt + 1}): {e}, "
                    f"retrying in {wait}s"
                )
                time.sleep(wait)

            except Exception:
                logger.exception("Erro inesperado ao salvar inbox")
                raise

        raise Exception("Supabase indisponível após retries")

    def fetch_pending_webhooks(self, limit: int = 10) -> list[dict]:
        try:
            response = (
                self.client.table("webhook_inbox")
                .select("*")
                .eq("status", "pending")
                .order("created_at", desc=False)
                .limit(limit)
                .execute()
            )
            return response.data
        except Exception as e:
            logger.error(f"Erro ao buscar pendentes: {e}")
            return []

    def update_inbox_status(self, inbox_id: str, status: str, error_msg: str = None):
        try:
            data = {"status": status}
            if error_msg:
                data["error_log"] = error_msg

            self.client.table("webhook_inbox").update(data).eq("id", inbox_id).execute()
        except Exception as e:
            logger.error(f"Erro ao atualizar inbox {inbox_id}: {e}")

    def check_connection(self) -> bool:
        """
        Verifica se a conexão com o Supabase está ativa.
        """
        try:
            self.client.table("affiliates").select("id").limit(1).execute()
            return True
        except Exception as e:
            logger.error(f"Health Check DB falhou: {e}")
            return False

    def get_high_fee_transactions(self, filters: dict) -> list[dict]:
        try:
            period = filters.get("period", {})
            start_date = period.get("start_date")
            end_date = period.get("end_date")
            product_id = filters.get("product_id")
            network_id = filters.get("network_id")

            query = self.client.table("events").select(
                "*, affiliates(aff_name, aff_id), products(name), networks(tax)"
            )

            query = query.gte("event_date", start_date)
            query = query.lte("event_date", end_date)
            query = query.gt("merchant_commission_rate", 0.01)
            query = query.eq("is_test", False)
            query = query.in_("action_type", ["SALE", "neworder", "rebill"])

            if product_id:
                query = query.in_("product_id", product_id)
            if network_id:
                query = query.eq("network_id", network_id)

            query = query.order("merchant_commission_rate", desc=True)

            response = query.execute()
            return response.data if response.data else []

        except Exception as e:
            logger.error(f"Erro ao buscar transações de alta taxa: {e}")
            raise e

    def get_affiliates_without_recent_sales(self, days: int = 3) -> list[dict]:
        """Busca afiliados ativos sem vendas recentes nos últimos X dias."""
        try:
            response = self.client.rpc(
                "get_affiliates_without_recent_sales", {"days_limit": days}
            ).execute()
            return response.data if response.data else []
        except Exception as e:
            logger.error(f"Erro ao buscar afiliados sem vendas recentes: {e}")
            return []

    def get_chargebacks_last_30_days(self) -> list[dict]:
        """Busca afiliados com chargebacks nos últimos 30 dias."""
        try:
            response = self.client.rpc("get_affiliate_chargebacks_30_days").execute()
            return response.data if response.data else []
        except Exception as e:
            logger.error(f"Erro ao buscar chargebacks dos últimos 30 dias: {e}")
            return []

    def get_negative_net_revenue_last_30_days(self) -> list[dict]:
        """Busca afiliados com Net Revenue negativo nos últimos 30 dias."""
        try:
            response = self.client.rpc("get_negative_net_revenue_30_days").execute()
            return response.data if response.data else []
        except Exception as e:
            logger.error(f"Erro ao buscar Net Revenue negativo: {e}")
            return []

    def insert_abandoned_cart(
        self, cart_data: dict, max_retries: int = 3
    ) -> Optional[dict]:
        """
        Insere um registro de carrinho abandonado na tabela abandoned_carts.

        Retry com backoff exponencial em falhas de conexão (blip de rede/DNS,
        ou conexão presa no pool do httpx) — mesmo padrão de
        _fetch_all_paginated, já validado em produção pra esse tipo de erro.
        """
        for attempt in range(1, max_retries + 1):
            try:
                response = (
                    self.client.table("abandoned_carts").insert(cart_data).execute()
                )
                if response.data:
                    logger.info(
                        f"Carrinho abandonado salvo | Email: {cart_data.get('customer_email')}"
                    )
                    return response.data[0]
                return None
            except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError) as exc:
                if attempt == max_retries:
                    logger.error(
                        f"Erro ao inserir carrinho abandonado: esgotou {max_retries} "
                        f"tentativas ({type(exc).__name__}): {exc}"
                    )
                    return None
                wait = 2**attempt
                logger.warning(
                    f"Erro ao inserir carrinho abandonado: tentativa {attempt}/"
                    f"{max_retries} falhou ({type(exc).__name__}). "
                    f"Retentando em {wait}s..."
                )
                time.sleep(wait)
            except Exception as e:
                logger.error(f"Erro ao inserir carrinho abandonado: {e}")
                return None
        return None

    def enqueue_nuyu_lead(
        self,
        payload: dict,
        abandoned_cart_id: Optional[str] = None,
        event_id: Optional[str] = None,
        max_retries: int = 3,
    ) -> Optional[dict]:
        """
        Insere o JSON (já pronto pro formato da Nuyu) na fila
        nuyu_lead_queue. O envio HTTP de verdade é feito depois, pelo
        cron (worker.py) -- aqui é só um insert, pra não travar o
        processamento do webhook/carrinho.

        lead_type / abandoned_cart_id / event_id: mesmo padrão da
        aweber_lead_queue (origem do lead: abandoned_carts no abandono,
        events na venda).

        Mesmo padrão de retry de insert_abandoned_cart.
        """
        row = {"payload": payload, "lead_type": payload.get("lead_type")}
        if abandoned_cart_id:
            row["abandoned_cart_id"] = str(abandoned_cart_id)
        if event_id:
            row["event_id"] = str(event_id)
        for attempt in range(1, max_retries + 1):
            try:
                response = (
                    self.client.table("nuyu_lead_queue").insert(row).execute()
                )
                return response.data[0] if response.data else None
            except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError) as exc:
                if attempt == max_retries:
                    logger.error(
                        f"Erro ao enfileirar lead da Nuyu: esgotou {max_retries} "
                        f"tentativas ({type(exc).__name__}): {exc}"
                    )
                    return None
                wait = 2**attempt
                logger.warning(
                    f"Erro ao enfileirar lead da Nuyu: tentativa {attempt}/"
                    f"{max_retries} falhou ({type(exc).__name__}). "
                    f"Retentando em {wait}s..."
                )
                time.sleep(wait)
            except Exception as e:
                logger.error(f"Erro ao enfileirar lead da Nuyu: {e}")
                return None
        return None

    def fetch_pending_nuyu_leads(
        self, limit: int = 50, lead_types: Optional[list[str]] = None
    ) -> list[dict]:
        """Pendentes da Nuyu; lead_types=None traz venda e abandono."""
        try:
            query = (
                self.client.table("nuyu_lead_queue")
                .select("id, payload, attempts")
                .eq("status", "pending")
            )
            if lead_types is not None:
                query = query.in_("lead_type", list(lead_types))
            response = (
                query.order("created_at")
                .limit(limit)
                .execute()
            )
            return response.data or []
        except Exception as e:
            logger.error(f"Erro ao buscar fila de leads da Nuyu: {e}")
            return []

    def mark_nuyu_lead_sent(self, queue_id: str) -> None:
        try:
            now = datetime.now(timezone.utc).isoformat()
            (
                self.client.table("nuyu_lead_queue")
                .update({"status": "sent", "sent_at": now, "updated_at": now})
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar lead da Nuyu {queue_id} como enviado: {e}")

    def mark_nuyu_lead_failed(
        self, queue_id: str, attempts: int, error: str, max_attempts: int = 5
    ) -> None:
        try:
            new_attempts = attempts + 1
            status = "failed" if new_attempts >= max_attempts else "pending"
            (
                self.client.table("nuyu_lead_queue")
                .update(
                    {
                        "status": status,
                        "attempts": new_attempts,
                        "last_error": error[:500],
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar lead da Nuyu {queue_id} como falho: {e}")

    def enqueue_abandon_webhook(
        self,
        abandoned_cart_id,
        network: str,
        payload: dict,
        max_retries: int = 3,
    ) -> Optional[dict]:
        """
        Carrinho abandonado (JSON já montado por abandon_webhook_service) na
        abandon_webhook_queue. Unique em abandoned_cart_id: carrinho já
        enfileirado não duplica (devolve None). Mesmo retry da Nuyu.
        """
        row = {
            "abandoned_cart_id": str(abandoned_cart_id),
            "network": network,
            "email": payload.get("email") or None,
            "payload": payload,
        }
        for attempt in range(1, max_retries + 1):
            try:
                response = (
                    self.client.table("abandon_webhook_queue").insert(row).execute()
                )
                return response.data[0] if response.data else None
            except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError) as exc:
                if attempt == max_retries:
                    logger.error(
                        f"Erro ao enfileirar abandono no webhook: esgotou {max_retries} "
                        f"tentativas ({type(exc).__name__}): {exc}"
                    )
                    return None
                wait = 2**attempt
                logger.warning(
                    f"Erro ao enfileirar abandono no webhook: tentativa {attempt}/"
                    f"{max_retries} falhou ({type(exc).__name__}). "
                    f"Retentando em {wait}s..."
                )
                time.sleep(wait)
            except Exception as e:
                logger.error(f"Erro ao enfileirar abandono no webhook: {e}")
                return None
        return None

    def fetch_pending_abandon_webhooks(self, limit: int = 100) -> list[dict]:
        try:
            response = (
                self.client.table("abandon_webhook_queue")
                .select("id, payload, attempts")
                .eq("status", "pending")
                .order("created_at")
                .limit(limit)
                .execute()
            )
            return response.data or []
        except Exception as e:
            logger.error(f"Erro ao buscar a abandon_webhook_queue: {e}")
            return []

    def mark_abandon_webhook_sent(self, queue_id: str) -> None:
        try:
            now = datetime.now(timezone.utc).isoformat()
            (
                self.client.table("abandon_webhook_queue")
                .update(
                    {"status": "sent", "sent_at": now, "updated_at": now, "last_error": None}
                )
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar abandono {queue_id} como enviado: {e}")

    def mark_abandon_webhook_failed(
        self, queue_id: str, attempts: int, error: str, max_attempts: int = 5
    ) -> None:
        try:
            new_attempts = attempts + 1
            status = "failed" if new_attempts >= max_attempts else "pending"
            (
                self.client.table("abandon_webhook_queue")
                .update(
                    {
                        "status": status,
                        "attempts": new_attempts,
                        "last_error": error[:500],
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar abandono {queue_id} como falho: {e}")

    # --- HelpGrid ------------------------------------------------------------

    def get_helpgrid_account(self, product_id) -> Optional[dict]:
        """Conta HelpGrid active do produto (id, abandon_url) ou None."""
        response = (
            self.client.table("helpgrid_accounts")
            .select("id, name, abandon_url")
            .eq("product_id", str(product_id))
            .eq("status", "active")
            .limit(1)
            .execute()
        )
        return response.data[0] if response.data else None

    def enqueue_helpgrid_lead(self, row: dict, max_retries: int = 3) -> Optional[dict]:
        """
        Insere um lead na helpgrid_lead_queue. Unique em abandoned_cart_id:
        carrinho já enfileirado não duplica (devolve None). Retry só em erro
        de transporte (timeout/conexão com o Supabase).
        """
        for attempt in range(1, max_retries + 1):
            try:
                response = self.client.table("helpgrid_lead_queue").insert(row).execute()
                return response.data[0] if response.data else None
            except httpx.TransportError as exc:
                if attempt == max_retries:
                    logger.error(
                        f"Erro ao enfileirar lead HelpGrid: esgotou {max_retries} "
                        f"tentativas ({type(exc).__name__}): {exc}"
                    )
                    return None
                wait = 2**attempt
                logger.warning(
                    f"Erro ao enfileirar lead HelpGrid: tentativa {attempt}/{max_retries} "
                    f"falhou ({type(exc).__name__}). Retentando em {wait}s..."
                )
                time.sleep(wait)
            except Exception as e:
                logger.error(f"Erro ao enfileirar lead HelpGrid: {e}")
                return None
        return None

    def fetch_pending_helpgrid_leads(self, limit: int = 100) -> list[dict]:
        try:
            response = (
                self.client.table("helpgrid_lead_queue")
                .select("id, url, email, payload, attempts")
                .eq("status", "pending")
                .order("created_at")
                .limit(limit)
                .execute()
            )
            return response.data or []
        except Exception as e:
            logger.error(f"Erro ao buscar a helpgrid_lead_queue: {e}")
            return []

    def mark_helpgrid_lead_sent(self, queue_id: str) -> None:
        try:
            now = datetime.now(timezone.utc).isoformat()
            (
                self.client.table("helpgrid_lead_queue")
                .update(
                    {"status": "sent", "sent_at": now, "updated_at": now, "last_error": None}
                )
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar lead HelpGrid {queue_id} como enviado: {e}")

    def mark_helpgrid_lead_failed(
        self, queue_id: str, attempts: int, error: str, max_attempts: int = 5
    ) -> None:
        try:
            new_attempts = attempts + 1
            status = "failed" if new_attempts >= max_attempts else "pending"
            (
                self.client.table("helpgrid_lead_queue")
                .update(
                    {
                        "status": status,
                        "attempts": new_attempts,
                        "last_error": error[:500],
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar lead HelpGrid {queue_id} como falho: {e}")

    def enqueue_sales_bound_lead(self, row: dict, max_retries: int = 3) -> Optional[dict]:
        """
        Insere um lead de JVZoo/BuyGoods na sales_bound_lead_queue (linha já
        montada por services.sales_bound_service). Mesmo retry da Nuyu.
        """
        for attempt in range(1, max_retries + 1):
            try:
                response = (
                    self.client.table("sales_bound_lead_queue").insert(row).execute()
                )
                return response.data[0] if response.data else None
            except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError) as exc:
                if attempt == max_retries:
                    logger.error(
                        f"Erro ao enfileirar lead da SalesBound: esgotou {max_retries} "
                        f"tentativas ({type(exc).__name__}): {exc}"
                    )
                    return None
                wait = 2**attempt
                logger.warning(
                    f"Erro ao enfileirar lead da SalesBound: tentativa {attempt}/"
                    f"{max_retries} falhou ({type(exc).__name__}). "
                    f"Retentando em {wait}s..."
                )
                time.sleep(wait)
            except Exception as e:
                logger.error(f"Erro ao enfileirar lead da SalesBound: {e}")
                return None
        return None

    def fetch_pending_sales_bound_leads(
        self,
        networks: Optional[list[str]] = None,
        limit: int = 50,
        lead_types: Optional[list[str]] = None,
    ) -> list[dict]:
        """
        Pendentes da SalesBound, só das redes com URL configurada;
        lead_types=None traz venda e abandono.
        """
        if networks is not None and not networks:
            return []
        try:
            query = (
                self.client.table("sales_bound_lead_queue")
                .select(
                    "id, raw_body, content_type, order_id, attempts, event_id, "
                    "created_at, network, lead_type"
                )
                .eq("status", "pending")
            )
            if networks is not None:
                query = query.in_("network", list(networks))
            if lead_types is not None:
                query = query.in_("lead_type", list(lead_types))
            response = query.order("created_at").limit(limit).execute()
            return response.data or []
        except Exception as e:
            logger.error(f"Erro ao buscar fila de leads da SalesBound: {e}")
            return []

    def mark_sales_bound_lead_sent(self, queue_id: str) -> None:
        # Limpa last_error: falha de uma tentativa anterior (403, rede) não é
        # erro de lead que acabou enviado.
        try:
            now = datetime.now(timezone.utc).isoformat()
            (
                self.client.table("sales_bound_lead_queue")
                .update(
                    {"status": "sent", "sent_at": now, "updated_at": now, "last_error": None}
                )
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar lead da SalesBound {queue_id} como enviado: {e}")

    def mark_sales_bound_lead_skipped(self, queue_id: str, reason: str) -> None:
        """IPN que não casou com nenhuma regra do canal salesbound."""
        try:
            (
                self.client.table("sales_bound_lead_queue")
                .update(
                    {
                        "status": "skipped",
                        "last_error": reason[:500],
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar lead da SalesBound {queue_id} como pulado: {e}")

    def mark_sales_bound_lead_failed(
        self, queue_id: str, attempts: int, error: str, max_attempts: int = 5
    ) -> None:
        try:
            new_attempts = attempts + 1
            status = "failed" if new_attempts >= max_attempts else "pending"
            (
                self.client.table("sales_bound_lead_queue")
                .update(
                    {
                        "status": status,
                        "attempts": new_attempts,
                        "last_error": error[:500],
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar lead da SalesBound {queue_id} como falho: {e}")

    def get_aweber_list_ids(self, product_id) -> Optional[dict]:
        """
        Listas do AWeber do produto ({neworder_list_id, abandon_list_id}), ou
        None se o produto não estiver em aweber_product_lists (= não envia).
        Vale pra qualquer rede (PagAmerican, BuyGoods e DigiStore24).
        """
        response = (
            self.client.table("aweber_product_lists")
            .select("neworder_list_id, abandon_list_id")
            .eq("product_id", str(product_id))
            .limit(1)
            .execute()
        )
        return response.data[0] if response.data else None

    def get_digistore24_order_phone(self, order_id) -> Optional[str]:
        """
        Telefone do pedido DigiStore24 gravado pelo webhook "Orders by
        customers" (digistore24_order_contacts). O postback de venda não
        traz telefone; quando o webhook chega antes, a venda pega daqui.
        """
        if not order_id:
            return None
        response = (
            self.client.table("digistore24_order_contacts")
            .select("phone")
            .eq("order_id", str(order_id))
            .limit(1)
            .execute()
        )
        phone = (response.data[0].get("phone") if response.data else None) or ""
        return phone.strip() or None

    def save_digistore24_order_contact(
        self, order_id: str, email: Optional[str], phone: Optional[str], payload: dict
    ) -> int:
        """
        Grava o contato do webhook "Orders by customers" da DigiStore24 e
        aplica o telefone nas linhas da events desse pedido que estão sem
        telefone (caso o postback de venda tenha chegado antes). Devolve
        quantas linhas da events foram atualizadas.
        """
        phone = (phone or "").strip() or None
        self.client.table("digistore24_order_contacts").upsert(
            {
                "order_id": str(order_id),
                "email": (email or "").strip() or None,
                "phone": phone,
                "payload": payload,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            on_conflict="order_id",
        ).execute()

        if not phone:
            return 0
        network_id = self.get_network_id(NetworkType.DIGISTORE24)
        updated = 0
        # NULL e "" (o .or_ do PostgREST não combina com update de forma
        # confiável, então são dois updates)
        for apply_filter in (
            lambda q: q.is_("customer_phone", "null"),
            lambda q: q.eq("customer_phone", ""),
        ):
            query = (
                self.client.table("events")
                .update({"customer_phone": phone})
                .eq("network_id", network_id)
                .eq("order_id", str(order_id))
            )
            response = apply_filter(query).execute()
            updated += len(response.data or [])
        return updated

    def has_slicktext_list(self, product_id, list_field: str) -> bool:
        """
        True se o produto tem lista SlickText em slicktext_product_lists
        (`list_field`: approved_list_id ou abandoned_list_id). SMS só vai pras
        listas dessa tabela: produto fora dela não entra na fila.
        """
        response = (
            self.client.table("slicktext_product_lists")
            .select("product_id")
            .eq("product_id", str(product_id))
            .not_.is_(list_field, "null")
            .limit(1)
            .execute()
        )
        return bool(response.data)

    def enqueue_aweber_lead(
        self,
        lead_type: str,
        list_id: str,
        subscriber: dict,
        abandoned_cart_id: Optional[str] = None,
        event_id: Optional[str] = None,
        max_retries: int = 3,
    ) -> Optional[dict]:
        """
        Insere o subscriber (já pronto pro POST /subscribers do AWeber) na
        aweber_lead_queue. O envio HTTP é feito depois, pelo cron (worker.py).

        abandoned_cart_id / event_id: origem do lead (FK pra abandoned_carts
        no abandono, pra events na venda).

        Mesmo padrão de retry de enqueue_nuyu_lead.
        """
        row = {
            "lead_type": lead_type,
            "list_id": list_id,
            "email": subscriber["email"],
            "payload": subscriber,
        }
        if abandoned_cart_id:
            row["abandoned_cart_id"] = str(abandoned_cart_id)
        if event_id:
            row["event_id"] = str(event_id)
        for attempt in range(1, max_retries + 1):
            try:
                response = self.client.table("aweber_lead_queue").insert(row).execute()
                return response.data[0] if response.data else None
            except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError) as exc:
                if attempt == max_retries:
                    logger.error(
                        f"Erro ao enfileirar lead AWeber: esgotou {max_retries} "
                        f"tentativas ({type(exc).__name__}): {exc}"
                    )
                    return None
                wait = 2**attempt
                logger.warning(
                    f"Erro ao enfileirar lead AWeber: tentativa {attempt}/"
                    f"{max_retries} falhou ({type(exc).__name__}). "
                    f"Retentando em {wait}s..."
                )
                time.sleep(wait)
            except Exception as e:
                logger.error(f"Erro ao enfileirar lead AWeber: {e}")
                return None
        return None

    def fetch_pending_aweber_leads(
        self, limit: int = 50, lead_types: Optional[list[str]] = None
    ) -> list[dict]:
        """Pendentes do AWeber; lead_types=None traz venda e abandono."""
        try:
            query = (
                self.client.table("aweber_lead_queue")
                .select("id, lead_type, list_id, email, payload, attempts")
                .eq("status", "pending")
            )
            if lead_types is not None:
                query = query.in_("lead_type", list(lead_types))
            response = (
                query.order("created_at")
                .limit(limit)
                .execute()
            )
            return response.data or []
        except Exception as e:
            logger.error(f"Erro ao buscar fila de leads AWeber: {e}")
            return []

    def mark_aweber_lead_sent(self, queue_id: str) -> None:
        try:
            now = datetime.now(timezone.utc).isoformat()
            (
                self.client.table("aweber_lead_queue")
                .update({"status": "sent", "sent_at": now, "updated_at": now})
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar lead AWeber {queue_id} como enviado: {e}")

    def mark_aweber_lead_failed(
        self, queue_id: str, attempts: int, error: str, max_attempts: int = 5
    ) -> None:
        try:
            new_attempts = attempts + 1
            status = "failed" if new_attempts >= max_attempts else "pending"
            (
                self.client.table("aweber_lead_queue")
                .update(
                    {
                        "status": status,
                        "attempts": new_attempts,
                        "last_error": error[:500],
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar lead AWeber {queue_id} como falho: {e}")

    def enqueue_slicktext_abandon(
        self,
        abandoned_cart_id: Optional[str],
        network: str,
        payload: dict,
        max_retries: int = 3,
    ) -> Optional[dict]:
        """
        Insere o carrinho abandonado na slicktext_sync_queue (SMS). O envio
        é feito depois, pelo cron (worker.py). Mesmo padrão de retry de
        enqueue_aweber_lead.
        """
        row = {
            "lead_type": "abandon",
            "network_id": self.get_network_id(network),
            "phone": payload.get("phone") or None,
            "payload": payload,
        }
        if abandoned_cart_id:
            row["abandoned_cart_id"] = str(abandoned_cart_id)
        for attempt in range(1, max_retries + 1):
            try:
                response = (
                    self.client.table("slicktext_sync_queue").insert(row).execute()
                )
                return response.data[0] if response.data else None
            except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError) as exc:
                if attempt == max_retries:
                    logger.error(
                        f"Erro ao enfileirar abandono SlickText: esgotou {max_retries} "
                        f"tentativas ({type(exc).__name__}): {exc}"
                    )
                    return None
                wait = 2**attempt
                logger.warning(
                    f"Erro ao enfileirar abandono SlickText: tentativa {attempt}/"
                    f"{max_retries} falhou ({type(exc).__name__}). "
                    f"Retentando em {wait}s..."
                )
                time.sleep(wait)
            except Exception as e:
                logger.error(f"Erro ao enfileirar abandono SlickText: {e}")
                return None
        return None

    def enqueue_slicktext_order(
        self,
        event_id: str,
        network_id: Optional[str] = None,
        max_retries: int = 3,
    ) -> bool:
        """
        Insere a venda na slicktext_sync_queue (SMS). Substitui o trigger
        trg_enqueue_slicktext da events: só o event_id, o cron busca o resto
        pelo join com events.

        Venda que já tem linha na fila (de qualquer lista) não entra de novo:
        o cron troca o list_id da linha original, então o unique parcial
        (event_id where list_id is null) sozinho não segura um reprocessamento.
        True se a venda está na fila (nova ou já existente).
        """
        event_id = str(event_id)
        for attempt in range(1, max_retries + 1):
            try:
                existing = (
                    self.client.table("slicktext_sync_queue")
                    .select("id")
                    .eq("event_id", event_id)
                    .limit(1)
                    .execute()
                )
                if existing.data:
                    return True
                row = {"lead_type": "neworder", "event_id": event_id}
                if network_id:
                    row["network_id"] = str(network_id)
                self.client.table("slicktext_sync_queue").insert(row).execute()
                return True
            except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError) as exc:
                if attempt == max_retries:
                    logger.error(
                        f"Erro ao enfileirar venda SlickText: esgotou {max_retries} "
                        f"tentativas ({type(exc).__name__}): {exc}"
                    )
                    return False
                wait = 2**attempt
                logger.warning(
                    f"Erro ao enfileirar venda SlickText: tentativa {attempt}/"
                    f"{max_retries} falhou ({type(exc).__name__}). "
                    f"Retentando em {wait}s..."
                )
                time.sleep(wait)
            except Exception as e:
                # Unique (event_id where list_id is null): outra passagem já
                # enfileirou -- durante o deploy, o próprio trigger antigo.
                if getattr(e, "code", None) == "23505":
                    return True
                logger.error(f"Erro ao enfileirar venda SlickText: {e}")
                return False
        return False

    def fetch_pending_slicktext_abandons(self, limit: int = 15) -> list[dict]:
        try:
            response = (
                self.client.table("slicktext_sync_queue")
                .select(
                    "id, abandoned_cart_id, network_id, phone, payload, attempts, "
                    "list_id, networks(name)"
                )
                .eq("lead_type", "abandon")
                .eq("status", "pending")
                .not_.is_("network_id", "null")
                .order("created_at")
                .limit(limit)
                .execute()
            )
            return response.data or []
        except Exception as e:
            logger.error(f"Erro ao buscar fila de abandonos SlickText: {e}")
            return []

    def assign_slicktext_abandon_targets(
        self, row: dict, targets: list[tuple[str, dict]]
    ) -> list[tuple[str, dict]]:
        """
        A linha do abandono fica com a primeira lista; as outras viram linhas
        novas, que saem na rodada seguinte. Devolve o que esta rodada envia.
        """
        first, *others = targets
        if others:
            (
                self.client.table("slicktext_sync_queue")
                .upsert(
                    split_queue_rows({**row, "lead_type": "abandon"}, others),
                    on_conflict="abandoned_cart_id,list_id",
                    ignore_duplicates=True,
                )
                .execute()
            )
        (
            self.client.table("slicktext_sync_queue")
            .update(target_fields(*first))
            .eq("id", row["id"])
            .execute()
        )
        return [first]

    def mark_slicktext_abandon(
        self,
        queue_id: str,
        status: str,
        attempts: int,
        error: Optional[str] = None,
        max_attempts: int = 3,
    ) -> None:
        """
        Grava o resultado do envio. status: 'synced', 'skipped' ou 'retry'
        (erro temporário: volta pra 'pending', ou 'failed' ao esgotar as
        tentativas). 'discard' apaga a linha (produto sem lista). `attempts` é o valor lido da fila, antes desta tentativa.
        """
        if status == "discard":
            # produto saiu da slicktext_product_lists depois de enfileirar:
            # mesma regra do enqueue, o lead não é dessa fila
            try:
                (
                    self.client.table("slicktext_sync_queue")
                    .delete()
                    .eq("id", queue_id)
                    .execute()
                )
            except Exception as e:
                logger.error(f"Erro ao descartar abandono SlickText {queue_id}: {e}")
            return
        now = datetime.now(timezone.utc).isoformat()
        new_attempts = attempts + 1
        if status == "retry":
            status = "failed" if new_attempts >= max_attempts else "pending"
        fields = {
            "status": status,
            "attempts": new_attempts,
            "last_error": error[:500] if error else None,
            "updated_at": now,
        }
        if status == "synced":
            fields["sent_at"] = now
        try:
            (
                self.client.table("slicktext_sync_queue")
                .update(fields)
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar abandono SlickText {queue_id} ({status}): {e}")

    def get_aweber_tokens(self) -> Optional[dict]:
        """Tokens OAuth do AWeber (linha única de aweber_oauth_tokens), ou None."""
        response = (
            self.client.table("aweber_oauth_tokens")
            .select("access_token, refresh_token, expires_at")
            .eq("id", 1)
            .limit(1)
            .execute()
        )
        return response.data[0] if response.data else None

    def save_aweber_tokens(
        self, access_token: str, refresh_token: str, expires_at: datetime
    ) -> None:
        """Grava (ou substitui) os tokens OAuth do AWeber. Propaga erro: token
        renovado e não salvo = refresh token possivelmente perdido."""
        (
            self.client.table("aweber_oauth_tokens")
            .upsert(
                {
                    "id": 1,
                    "access_token": access_token,
                    "refresh_token": refresh_token,
                    "expires_at": expires_at.isoformat(),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            .execute()
        )

    def is_internal_aff(
        self, network: Union[NetworkType, str], product_id, aff_id: str
    ) -> bool:
        """
        True se o par (produto, aff_id) está cadastrado em internal_aff_ids.

        O aff_id da Tiger muda de conta vendor pra conta vendor (18 numa, 26
        noutra...) e o mesmo número pode ser um afiliado externo em outra
        conta -- por isso o filtro é pelo par, não só pelo aff_id.
        """
        response = (
            self.client.table("internal_aff_ids")
            .select("id")
            .eq("network_id", self.get_network_id(network))
            .eq("product_id", str(product_id))
            .eq("aff_id", str(aff_id))
            .limit(1)
            .execute()
        )
        return bool(response.data)

    def enqueue_redtrack_conversion(
        self, row: dict, max_retries: int = 3
    ) -> Optional[dict]:
        """
        Insere a conversão na redtrack_conversion_queue. Se o pedido já estiver
        na fila (mesmo network + event_order_id + conversion_type), não faz nada:
        IPN reenviado, reprocess_inbox e a reconciliação podem chamar isso
        várias vezes pro mesmo pedido sem duplicar o envio.

        Retorna a linha inserida, ou None se já existia / falhou.
        """
        for attempt in range(1, max_retries + 1):
            try:
                response = (
                    self.client.table("redtrack_conversion_queue")
                    .upsert(
                        row,
                        on_conflict="network,event_order_id,conversion_type",
                        ignore_duplicates=True,
                    )
                    .execute()
                )
                return response.data[0] if response.data else None
            except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError) as exc:
                if attempt == max_retries:
                    logger.error(
                        f"Erro ao enfileirar conversão RedTrack: esgotou {max_retries} "
                        f"tentativas ({type(exc).__name__}): {exc}"
                    )
                    return None
                wait = 2**attempt
                logger.warning(
                    f"Erro ao enfileirar conversão RedTrack: tentativa {attempt}/"
                    f"{max_retries} falhou ({type(exc).__name__}). "
                    f"Retentando em {wait}s..."
                )
                time.sleep(wait)
            except Exception as e:
                logger.error(f"Erro ao enfileirar conversão RedTrack: {e}")
                return None
        return None

    def fetch_pending_redtrack_conversions(self, limit: int = 50) -> list[dict]:
        try:
            response = (
                self.client.table("redtrack_conversion_queue")
                .select("id, bg_order_id, payload, attempts")
                .eq("status", "pending")
                .order("created_at")
                .limit(limit)
                .execute()
            )
            return response.data or []
        except Exception as e:
            logger.error(f"Erro ao buscar fila de conversões RedTrack: {e}")
            return []

    def mark_redtrack_conversion_sent(self, queue_id: str, response_text: str) -> None:
        try:
            now = datetime.now(timezone.utc).isoformat()
            (
                self.client.table("redtrack_conversion_queue")
                .update(
                    {
                        "status": "sent",
                        "sent_at": now,
                        "updated_at": now,
                        "response": response_text[:500],
                    }
                )
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar conversão RedTrack {queue_id} como enviada: {e}")

    def mark_redtrack_conversion_failed(
        self, queue_id: str, attempts: int, error: str, max_attempts: int = 5
    ) -> None:
        try:
            new_attempts = attempts + 1
            status = "failed" if new_attempts >= max_attempts else "pending"
            (
                self.client.table("redtrack_conversion_queue")
                .update(
                    {
                        "status": status,
                        "attempts": new_attempts,
                        "last_error": error[:500],
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                .eq("id", queue_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"Erro ao marcar conversão RedTrack {queue_id} como falha: {e}")

    def upsert_redtrack_events(self, rows: list[dict], chunk_size: int = 500) -> None:
        """
        Grava as conversões do RedTrack (redtrack_events), upsert pelo id da
        conversão lá: coletar o mesmo dia de novo atualiza, não duplica.
        Sem try/except de propósito: erro sobe pro cron, que tenta de novo no
        próximo tick (a coleta é idempotente).
        """
        for i in range(0, len(rows), chunk_size):
            (
                self.client.table("redtrack_events")
                .upsert(rows[i : i + chunk_size], on_conflict="rt_conversion_id")
                .execute()
            )

    def delete_redtrack_events_outside_landings(
        self, conversion_date: str, landing_ids: list[str]
    ) -> None:
        """Apaga as conversões do dia que não são das landers informadas."""
        query = (
            self.client.table("redtrack_events")
            .delete()
            .eq("conversion_date", conversion_date)
        )
        if landing_ids:
            query = query.not_.in_("landing_id", landing_ids)
        query.execute()

    def replace_redtrack_cost_daily(self, target_date: str, rows: list[dict]) -> None:
        """Substitui o dia inteiro da redtrack_cost_daily (RPC, transação única)."""
        self.client.rpc(
            "replace_redtrack_cost_daily",
            {"target_date": target_date, "rows": rows},
        ).execute()

    def update_snapshot_daily_redtrack(self, target_date: str) -> None:
        """Recalcula o dia da snapshot_daily_redtrack a partir da events + custo."""
        self.client.rpc(
            "update_snapshot_daily_redtrack", {"target_date": target_date}
        ).execute()

    def _fetch_all_paginated(
        self,
        table_name: str,
        build_query,
        page_size: int = 1000,
        select: str = "*",
        max_retries: int = 3,
    ) -> list[dict]:
        """
        Busca todas as linhas de uma tabela/view do Supabase, paginando em blocos
        de `page_size` (o PostgREST limita a 1000 linhas por requisição).

        Cada página tem retry com backoff exponencial em falhas de conexão
        (blips de rede/DNS), pra não perder as páginas já buscadas nem propagar
        um timeout transitório como falha do relatório inteiro.
        """
        rows: list[dict] = []
        start = 0

        while True:
            query = build_query(self.client.table(table_name).select(select))

            for attempt in range(1, max_retries + 1):
                try:
                    response = query.range(start, start + page_size - 1).execute()
                    break
                except (
                    httpx.ConnectTimeout,
                    httpx.ReadTimeout,
                    httpx.ConnectError,
                ) as exc:
                    if attempt == max_retries:
                        logger.error(
                            f"_fetch_all_paginated: esgotou {max_retries} tentativas em "
                            f"'{table_name}' (offset {start}): {exc}"
                        )
                        raise
                    wait = 2**attempt
                    logger.warning(
                        f"_fetch_all_paginated: tentativa {attempt}/{max_retries} falhou em "
                        f"'{table_name}' (offset {start}, {type(exc).__name__}). "
                        f"Retentando em {wait}s..."
                    )
                    time.sleep(wait)

            page = response.data or []
            rows.extend(page)

            if len(page) < page_size:
                break
            start += page_size

        return rows

    def get_affiliate_product_network_snapshot(
        self,
        start_date: str,
        end_date: str,
        network_id: Optional[list[str]] = None,
        product_id: Optional[list[str]] = None,
    ) -> list[dict]:
        """
        Snapshot diário Afiliado + Produto + Plataforma (Nível 1 do relatório).

        Não filtra por lista de affiliate_id aqui de propósito: um `.in_()`
        com centenas de UUIDs estoura o limite de tamanho de URL de proxies
        na frente do Supabase (erro '400 Bad Request' sem corpo JSON). Quando
        for necessário restringir por owner, filtre a lista retornada em
        Python (ver ReportService._fetch_affiliate_report_data).
        """

        def build(query):
            query = query.gte("snapshot_date", start_date).lte(
                "snapshot_date", end_date
            )
            if network_id:
                query = query.in_("network_id", network_id)
            if product_id:
                query = query.in_("product_id", product_id)
            return query

        try:
            return self._fetch_all_paginated(
                "snapshot_daily_affiliate_product_network", build
            )
        except Exception as e:
            logger.error(f"Erro ao buscar snapshot afiliado/produto/rede: {e}")
            raise e

    def get_affiliate_product_funnel_network_snapshot(
        self,
        start_date: str,
        end_date: str,
        network_id: Optional[list[str]] = None,
        product_id: Optional[list[str]] = None,
    ) -> list[dict]:
        """Snapshot diário Afiliado + Produto + Funil + Plataforma (Nível 2 do relatório)."""

        def build(query):
            query = query.gte("snapshot_date", start_date).lte(
                "snapshot_date", end_date
            )
            if network_id:
                query = query.in_("network_id", network_id)
            if product_id:
                query = query.in_("product_id", product_id)
            return query

        try:
            return self._fetch_all_paginated(
                "snapshot_daily_affiliate_product_funnel_network", build
            )
        except Exception as e:
            logger.error(f"Erro ao buscar snapshot de funil por afiliado: {e}")
            raise e

    def get_affiliate_quantity_snapshot(
        self,
        start_date: str,
        end_date: str,
        network_id: Optional[list[str]] = None,
        product_id: Optional[list[str]] = None,
    ) -> list[dict]:
        """
        Snapshot diário Afiliado + Produto + Funil + Pote/Quantidade (Nível 3 do relatório).

        Filtra `funnel_stage = "Purchase"`: a tabela tem uma linha por estágio
        (Purchase, Up1, Up2, Up3, Dw2, Orderbump), e upsell/downsell tem seu
        próprio "quantity" (pote). Sem esse filtro, vendas de upsell entram na
        contagem do pote da venda front (inflando potes existentes) e criam
        potes "fantasma" que nunca foram opção do checkout front.
        """

        def build(query):
            query = (
                query.gte("snapshot_date", start_date)
                .lte("snapshot_date", end_date)
                .eq("funnel_stage", "Purchase")
            )
            if network_id:
                query = query.in_("network_id", network_id)
            if product_id:
                query = query.in_("product_id", product_id)
            return query

        try:
            return self._fetch_all_paginated("snapshot_daily_affiliate_quantity", build)
        except Exception as e:
            logger.error(f"Erro ao buscar snapshot de potes por afiliado: {e}")
            raise e

    def get_profile(self, user_id: str) -> Optional[dict]:
        """Busca o perfil (role, owner_filter, nome) de um usuário pelo id."""
        try:
            response = (
                self.client.table("profiles")
                .select("id, name, role, owner_filter")
                .eq("id", user_id)
                .maybe_single()
                .execute()
            )
            return response.data if response else None
        except Exception as e:
            logger.error(f"Erro ao buscar profile '{user_id}': {e}")
            return None

    def get_affiliate_ids_by_owner(self, owner_id: str) -> list[str]:
        """Lista os ids de afiliados pertencentes a um owner (usuário) específico."""

        def build(query):
            return query.eq("owner", owner_id)

        try:
            rows = self._fetch_all_paginated("affiliates", build, select="id")
            return [row["id"] for row in rows]
        except Exception as e:
            logger.error(f"Erro ao buscar afiliados do owner '{owner_id}': {e}")
            return []

    def get_cogs_percentage(self) -> float:
        """Busca o percentual de COGS mais recente configurado no sistema."""
        try:
            response = (
                self.client.table("cogs")
                .select("percentage")
                .order("updated_at", desc=True)
                .limit(1)
                .execute()
            )
            if response.data:
                return float(response.data[0]["percentage"])
            return 0.0
        except Exception as e:
            logger.error(f"Erro ao buscar percentual de COGS: {e}")
            return 0.0

    def get_affiliates_lookup(self) -> Dict[str, dict]:
        """Mapa id -> {aff_name, aff_id} de todos os afiliados (paginado)."""
        try:
            rows = self._fetch_all_paginated(
                "affiliates", lambda q: q, select="id, aff_name, aff_id"
            )
            return {row["id"]: row for row in rows}
        except Exception as e:
            logger.error(f"Erro ao carregar afiliados: {e}")
            return {}

    def get_products_lookup(self) -> Dict[str, str]:
        """Mapa id -> nome do produto (paginado)."""
        try:
            rows = self._fetch_all_paginated(
                "products", lambda q: q, select="id, name"
            )
            return {row["id"]: row["name"] for row in rows}
        except Exception as e:
            logger.error(f"Erro ao carregar produtos: {e}")
            return {}

    def get_redtrack_snapshot(
        self,
        start_date: str,
        end_date: str,
        product_id: Optional[list[str]] = None,
        network_id: Optional[list[str]] = None,
    ) -> list[dict]:
        """
        snapshot_daily_redtrack no período (1 linha por dia + oferta + criativo
        + clickSub12).
        É a redtrack_events (conversões/IC) já somada ao custo da
        redtrack_cost_daily — mesma fonte da tela Ativos Validados.
        """

        def build(query):
            query = query.gte("snapshot_date", start_date).lte("snapshot_date", end_date)
            if product_id:
                query = query.in_("product_id", product_id)
            if network_id:
                query = query.in_("network_id", network_id)
            # ordem estável: sem ela a paginação por range pode pular/duplicar linhas
            return query.order("id")

        return self._fetch_all_paginated(
            "snapshot_daily_redtrack",
            build,
            select=(
                "snapshot_date, network_id, product_id, original_offer, "
                "current_offer, lead, microlead, rt_ad, click_sub_12, purchases"
            ),
        )

    def get_products_with_niche(self) -> Dict[str, dict]:
        """Mapa id -> {name, niche} (nome do nicho) de todos os produtos."""
        niches = {
            row["id"]: row["name"]
            for row in self._fetch_all_paginated("niches", lambda q: q, select="id, name")
        }
        rows = self._fetch_all_paginated(
            "products", lambda q: q, select="id, name, niche_id"
        )
        return {
            row["id"]: {"name": row["name"], "niche": niches.get(row.get("niche_id"))}
            for row in rows
        }

    def get_networks_lookup(self) -> Dict[str, str]:
        """Mapa id -> nome da plataforma/rede (paginado)."""
        try:
            rows = self._fetch_all_paginated(
                "networks", lambda q: q, select="id, name"
            )
            return {row["id"]: row["name"] for row in rows}
        except Exception as e:
            logger.error(f"Erro ao carregar plataformas: {e}")
            return {}
