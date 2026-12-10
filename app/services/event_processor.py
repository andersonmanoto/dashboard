import asyncio
from typing import Optional
from uuid import UUID

from loguru import logger
from models.enums import (
    LOSS_ACTIONS,
    TRACKABLE_ACTIONS,
    ActionType,
    AffiliateStatus,
    NetworkType,
)
from models.schemas import Affiliate, CheckoutInfo, NormalizedEvent, SalesStatus
from repositories.database import DatabaseRepository
from services.slack_service import SlackService
from services.aweber_service import build_abandon_subscriber, build_order_subscriber
from services.redtrack_conversion_service import (
    REDTRACK_CONVERSION_TYPE,
    build_conversion_row,
    is_new_sale,
)
from services.nuyu_service import build_abandoned_cart_payload, build_order_payload
from services import abandon_webhook_service, sales_bound_service
from services.lead_routing import (
    ALLOW_ALL,
    CHANNEL_EMAIL,
    CHANNEL_NUYU,
    CHANNEL_SALESBOUND,
    CHANNEL_SMS,
    LEAD_ABANDON,
    LEAD_NEWORDER,
    LeadContext,
    LeadRouter,
)
from utils.date_utils import parse_date
from utils.formatters import safe_float


class EventProcessor:
    """
    Enriquece eventos normalizados com dados do sistema (Checkouts, Afiliados).

    Responsável por:
    1. Vincular o evento a um afiliado existente (ou criar um novo).
    2. Identificar a etapa do funil (Checkout) baseada no código do produto.
    3. Calcular impactos financeiros (Loss, Net Revenue).
    4. Persistir a transação final no banco de dados.
    """

    def __init__(
        self,
        db_repo: DatabaseRepository,
        slack_service: Optional[SlackService] = None,
        nuyu_lead_enabled: bool = True,
        redtrack_send_from: Optional[str] = None,
        redtrack_excluded_product_ids: Optional[frozenset[str]] = None,
        redtrack_networks: Optional[frozenset[str]] = None,
        aweber_enabled: bool = False,
        slicktext_abandon_enabled: bool = False,
        slicktext_order_enabled: bool = True,
        lead_router: Optional[LeadRouter] = None,
        sales_bound_networks: Optional[frozenset[str]] = None,
        abandon_webhook_enabled: bool = False,
        helpgrid_abandon_url: str = "",
        helpgrid_sale_url: str = "",
    ):
        """
        Inicializa o processador.

        Args:
            db_repo (DatabaseRepository): Repositório para persistência.
            slack_service (Optional[SlackService]): Serviço de notificações (pode ser
                None em scripts de importação retroativa).
            nuyu_lead_enabled (bool): Se True, enfileira neworder/abandon pra
                Nuyu. Scripts de backfill/retro devem passar False -- eles
                reprocessam eventos antigos, e o lead já foi (ou deveria ter sido)
                enviado quando o evento aconteceu de verdade.
            redtrack_send_from (Optional[str]): Data de corte (YYYY-MM-DD) pra
                enfileirar conversões pro RedTrack. None/vazio = desligado, que
                é o padrão de propósito: só o worker liga (via config), então
                scripts de retro/backfill nunca mandam venda antiga pro RedTrack.
            redtrack_excluded_product_ids (Optional[frozenset[str]]):
                products.id que não enviam conversões. None/vazio = todos os
                produtos de internal_aff_ids enviam.
            redtrack_networks (Optional[frozenset[str]]): redes
                (NetworkType.value) que enviam conversões. None = só BuyGoods.
            aweber_enabled (bool): Se True, enfileira leads da PagAmerican,
                BuyGoods e DigiStore24 (vendas e abandonos) pro AWeber. Desligado por padrão pelo
                mesmo motivo do RedTrack: só o worker liga (via config).
            slicktext_abandon_enabled (bool): Se True, enfileira o carrinho
                abandonado na slicktext_sync_queue (SMS). Desligado por
                padrão: só a API e o worker ligam, nunca backfill/retro.
            slicktext_order_enabled (bool): Se True, enfileira a venda na
                slicktext_sync_queue (SMS). Ligado por padrão porque substitui
                o trigger trg_enqueue_slicktext da events, que disparava em
                todo insert, inclusive de backfill/retro.
            lead_router (Optional[LeadRouter]): regras de canal
                (lead_channel_rules) aplicadas por cima do critério de cada
                canal. None = sem roteamento (tudo passa), o padrão de
                scripts de retro/backfill.
            sales_bound_networks (Optional[frozenset[str]]): redes
                (NetworkType.value) cujo payload original vai pra
                sales_bound_lead_queue (JVZoo: venda front; BuyGoods: venda
                front e carrinho; DigiStore24: só carrinho, a venda tem IPN
                próprio em /digistore24/salesbound). Vazio por padrão: só a
                API e o worker ligam, nunca backfill/retro.
            abandon_webhook_enabled (bool): Se True, todo carrinho abandonado
                (qualquer rede, sem roteamento) vai pra abandon_webhook_queue
                (webhook do Douglas). Desligado por padrão: só a API e o
                worker ligam, nunca backfill/retro.
            helpgrid_abandon_url (str): URL única de abandono da HelpGrid.
                Preenchida, todo carrinho JVZoo vai pra helpgrid_lead_queue
                (payload cru da JVZoo, qualquer produto).
            helpgrid_sale_url (str): URL única de venda da HelpGrid.
                Preenchida, venda front nova da JVZoo (JVZIPN) vai pra
                helpgrid_lead_queue; o worker assina na hora do envio.
                As duas vazias por padrão: só a API e o worker ligam, nunca
                backfill/retro.
        """
        self.db = db_repo
        self.slack = slack_service
        self.nuyu_lead_enabled = nuyu_lead_enabled
        self.redtrack_send_from = redtrack_send_from or None
        self.redtrack_excluded_product_ids = redtrack_excluded_product_ids or frozenset()
        self.redtrack_networks = (
            frozenset({NetworkType.BUYGOODS.value})
            if redtrack_networks is None
            else redtrack_networks
        )
        self.aweber_enabled = aweber_enabled
        self.slicktext_abandon_enabled = slicktext_abandon_enabled
        self.slicktext_order_enabled = slicktext_order_enabled
        self.router = lead_router or ALLOW_ALL
        self.sales_bound_networks = sales_bound_networks or frozenset()
        self.abandon_webhook_enabled = abandon_webhook_enabled
        self.helpgrid_abandon_url = (helpgrid_abandon_url or "").strip()
        self.helpgrid_sale_url = (helpgrid_sale_url or "").strip()

    # --- Roteamento por canal ---------------------------------------------

    def _order_context(self, event: NormalizedEvent) -> LeadContext:
        """
        Contexto da compra: rede/produto/checkout da events, nicho do
        produto, potes/ticket do checkout, idioma da events (fallback no
        checkout).
        """
        dims = self.db.get_checkout_routing_dims(event.checkout_id)
        return LeadContext(
            lead_type=LEAD_NEWORDER,
            network_id=self._normalize_uuid(event.network_id),
            niche_id=self.db.get_product_niche_id(event.product_id),
            product_id=self._normalize_uuid(event.product_id),
            quantity=dims.get("quantity"),
            ticket=dims.get("ticket"),
            language=(event.lang or "").strip() or dims.get("language"),
        )

    def _cart_context(self, cart_data: dict) -> LeadContext:
        """
        Contexto do carrinho: rede/produto/checkout de abandoned_carts.
        Sem checkout_id, potes/ticket/idioma ficam vazios e só casam regra
        NULL nessas dimensões.
        """
        dims = self.db.get_checkout_routing_dims(cart_data.get("checkout_id"))
        return LeadContext(
            lead_type=LEAD_ABANDON,
            network_id=cart_data.get("network_id"),
            niche_id=self.db.get_product_niche_id(cart_data.get("product_id")),
            product_id=cart_data.get("product_id"),
            quantity=dims.get("quantity"),
            ticket=dims.get("ticket"),
            language=dims.get("language"),
        )

    def _routed(self, channel: str, ctx_factory, context: str) -> bool:
        """
        True se o canal recebe o lead. Com o roteamento desligado não monta
        o contexto (sem consulta nenhuma). Falha aqui deixa passar: o
        roteamento nunca pode derrubar o lead por erro de infra.
        """
        if not self.router.enabled:
            return True
        try:
            return self.router.allows(channel, ctx_factory(), context)
        except Exception:
            logger.exception(f"Falha no roteamento do canal {channel} ({context})")
            return True

    @staticmethod
    def _is_front_sale(event: NormalizedEvent) -> bool:
        """
        Venda que vira lead em qualquer canal (AWeber, SMS, Nuyu; a SalesBound
        aplica o mesmo critério no envio): venda nova, não teste, do front
        (funnel_stage "Purchase", inclui os checkouts calls_* da BuyGoods).
        Upsell/downsell/orderbump é a mesma pessoa do front, não é lead novo.
        Checkout não cadastrado (sem funnel_stage) não manda até cadastrar.
        """
        return (
            event.action_type == ActionType.NEWORDER
            and not event.is_test
            and event.funnel_stage == "Purchase"
        )

    def _enqueue_slicktext_order(self, event: NormalizedEvent, event_id) -> None:
        """
        Venda pra slicktext_sync_queue (SMS). Produto sem approved_list_id na
        slicktext_product_lists não entra; venda sem product_id entra assim
        mesmo (o cron grava produto_nao_identificado, que é pra corrigir).
        Nunca deixa uma falha aqui derrubar o processamento da venda.
        """
        context = f"order {event.order_id}"
        if not event_id:
            logger.warning(f"Venda sem event_id: SMS não enfileirado ({context})")
            return
        try:
            product_id = event.product_id
            if product_id and not self.db.has_slicktext_list(
                product_id, "approved_list_id"
            ):
                logger.info(
                    f"Produto {product_id} sem lista de venda na "
                    f"slicktext_product_lists: SMS não enfileirado ({context})"
                )
                return
            network_id = self._normalize_uuid(event.network_id)
            if self.db.enqueue_slicktext_order(event_id, network_id):
                logger.info(f"Venda enfileirada pro SlickText | {context}")
            else:
                logger.warning(f"Venda NÃO enfileirada pro SlickText ({context})")
        except Exception:
            logger.exception(f"Falha ao enfileirar venda SlickText ({context})")

    def _enqueue_sales_bound_order(self, event: NormalizedEvent, event_id) -> None:
        """
        Venda pra sales_bound_lead_queue com o payload original da rede. Na
        JVZoo só o JVZIPN (o postback S2S é outro formato). Nunca derruba o
        processamento da venda.
        """
        context = f"order {event.order_id}"
        network = self._network_value(event.network)
        payload = event.payload or {}
        try:
            if not payload:
                logger.warning(f"Venda sem payload: SalesBound não enfileirada ({context})")
                return
            if network == NetworkType.JVZOO.value and not sales_bound_service.is_jvzoo_ipn(
                payload
            ):
                logger.info(f"JVZoo sem JVZIPN (postback S2S): SalesBound pula ({context})")
                return
            row = sales_bound_service.build_row(
                network=network,
                lead_type=LEAD_NEWORDER,
                payload=payload,
                event_id=self._normalize_uuid(event_id),
                order_id=event.order_id,
                email=event.customer_email,
                phone=event.customer_phone,
                product_id=event.order_details.external_product_id,
                event=self._network_value(event.action_type),
            )
            if self.db.enqueue_sales_bound_lead(row):
                logger.info(f"Venda enfileirada pra SalesBound ({network}) | {context}")
            else:
                logger.warning(f"Venda NÃO enfileirada pra SalesBound ({context})")
        except Exception:
            logger.exception(f"Falha ao enfileirar venda SalesBound ({context})")

    def _enqueue_sales_bound_abandon(
        self,
        cart_data: dict,
        cart: dict,
        network: NetworkType,
        payload: dict,
        encoding: str,
        raw: Optional[tuple[str, str]] = None,
    ) -> None:
        """Carrinho abandonado pra sales_bound_lead_queue (payload original)."""
        context = f"abandon {cart_data.get('customer_email')}"
        try:
            row = sales_bound_service.build_row(
                network=network.value,
                lead_type=LEAD_ABANDON,
                payload=payload,
                encoding=encoding,
                abandoned_cart_id=cart.get("id"),
                email=cart_data.get("customer_email"),
                phone=cart_data.get("customer_phone"),
                product_id=cart_data.get("product_codename"),
                event=cart_data.get("action_type"),
                raw=raw,
            )
            if self.db.enqueue_sales_bound_lead(row):
                logger.info(f"Abandono enfileirado pra SalesBound ({network.value}) | {context}")
            else:
                logger.warning(f"Abandono NÃO enfileirado pra SalesBound ({context})")
        except Exception:
            logger.exception(f"Falha ao enfileirar abandono SalesBound ({context})")

    def _enqueue_nuyu_lead(
        self,
        payload: dict,
        context: str,
        abandoned_cart_id: Optional[str] = None,
        event_id: Optional[str] = None,
    ) -> None:
        """
        Enfileira o lead pra Nuyu. Nunca deixa uma falha aqui derrubar o
        processamento do evento/carrinho -- é um efeito colateral opcional.
        """
        try:
            result = self.db.enqueue_nuyu_lead(
                payload, abandoned_cart_id=abandoned_cart_id, event_id=event_id
            )
            if result:
                logger.info(
                    f"Lead enfileirado pra Nuyu | lead_type={payload.get('lead_type')} "
                    f"| {context}"
                )
            else:
                logger.warning(f"Lead NÃO enfileirado pra Nuyu ({context})")
        except Exception:
            logger.exception(f"Falha ao enfileirar lead da Nuyu ({context})")

    def _enqueue_aweber_lead(
        self,
        lead_type: str,
        product_id,
        subscriber: Optional[dict],
        context: str,
        abandoned_cart_id: Optional[str] = None,
        event_id: Optional[str] = None,
    ) -> None:
        """
        Enfileira o lead na lista do AWeber do produto (New Order ou carrinho
        abandonado, conforme o lead_type). Produto fora de aweber_product_lists
        não manda lead, de nenhuma rede. Igual à Nuyu, nunca deixa uma falha
        aqui derrubar o processamento do evento/carrinho.

        abandoned_cart_id / event_id: linha de origem (abandoned_carts no
        abandono, events na venda), gravada na fila como FK.
        """
        if not subscriber:
            logger.info(f"Lead sem email válido, não enfileirado pro AWeber ({context})")
            return
        try:
            lists = self.db.get_aweber_list_ids(product_id) if product_id else None
            if not lists:
                return
            list_id = (
                lists["abandon_list_id"]
                if lead_type == "abandon"
                else lists["neworder_list_id"]
            )
            if self.db.enqueue_aweber_lead(
                lead_type,
                list_id,
                subscriber,
                abandoned_cart_id=abandoned_cart_id,
                event_id=event_id,
            ):
                logger.info(f"Lead enfileirado pro AWeber | lead_type={lead_type} | {context}")
            else:
                logger.warning(f"Lead NÃO enfileirado pro AWeber ({context})")
        except Exception:
            logger.exception(f"Falha ao enfileirar lead AWeber ({context})")

    def enqueue_redtrack_conversion(
        self, event: NormalizedEvent, event_id: Optional[str] = None
    ) -> None:
        """
        Enfileira o Purchase (só front) pro RedTrack, se a venda for de um par
        (produto, aff_id) de internal_aff_ids. Venda de afiliado externo não
        entra na fila. Igual à Nuyu, nunca deixa uma falha aqui derrubar o
        processamento do evento -- o que ficar de fora a reconciliação
        (scripts/reconcile_redtrack_conversions.py) enfileira depois.

        Precisa do evento já enriquecido (product_id e funnel_stage).
        """
        order_id = event.order_id
        try:
            if not self.redtrack_send_from:
                return
            if (
                self._network_value(event.network) not in self.redtrack_networks
                or not is_new_sale(event)
                or event.is_test
                or event.funnel_stage != REDTRACK_CONVERSION_TYPE
                or not event.event_date
                or event.event_date < self.redtrack_send_from
            ):
                return

            aff_id = event.order_details.external_affiliate_id
            if not event.product_id or not aff_id:
                return
            if str(event.product_id) in self.redtrack_excluded_product_ids:
                return
            if not self.db.is_internal_aff(event.network, event.product_id, aff_id):
                return

            row = build_conversion_row(event, event_id)
            result = self.db.enqueue_redtrack_conversion(row)
            if result:
                logger.info(
                    f"Conversão RedTrack enfileirada | status={row['status']} "
                    f"| skip_reason={row['skip_reason']} | order {order_id}"
                )
            else:
                logger.info(
                    f"Conversão RedTrack não enfileirada (já estava na fila ou "
                    f"falhou) | order {order_id}"
                )
        except Exception:
            logger.exception(f"Falha ao enfileirar conversão RedTrack (order {order_id})")

    def _resolve_product_name_by_codename(
        self, codename: str, account_id: Optional[str] = None
    ) -> Optional[str]:
        """
        Resolve products.name a partir do codename do checkout (usado pro
        lead de carrinho abandonado, que só tem o codename, não o product_id
        já vinculado como o evento de compra tem).
        """
        if not codename:
            return None

        checkout_info = self.db.get_checkout_by_code(codename, account_id)
        if not checkout_info:
            return None

        return self.db.get_product_name(checkout_info.product_id)

    @classmethod
    def _is_aweber_order(cls, event: NormalizedEvent) -> bool:
        """
        Venda que vira lead na lista New Order do AWeber: só o front
        (_is_front_sale), nas redes com AWeber (PagAmerican, BuyGoods,
        DigiStore24, JVZoo).
        """
        network = cls._network_value(event.network)
        if network not in (
            NetworkType.PAGAMERICAN.value,
            NetworkType.BUYGOODS.value,
            NetworkType.DIGISTORE24.value,
            NetworkType.JVZOO.value,
        ):
            return False
        return cls._is_front_sale(event)

    @staticmethod
    def _network_value(network):
        """Converte Enum de rede para string serializável."""
        return network.value if isinstance(network, NetworkType) else network

    @staticmethod
    def _normalize_uuid(value) -> Optional[str]:
        """Converte UUID para string, tratando Nones."""
        if not value:
            return None
        return str(value) if isinstance(value, UUID) else value

    async def process_event(self, event: NormalizedEvent) -> bool:
        """
        Executa o fluxo principal de processamento de um evento.

        Args:
            event (NormalizedEvent): O evento já normalizado.

        Returns:
            bool: True se processado e salvo com sucesso, False caso contrário.
        """
        try:
            order_id = event.order_id

            # 1. Ignora cancelamentos
            if event.action_type == ActionType.CANCEL:
                logger.info(f"action_type: CANCEL (Order: {order_id}).")
                return False

            # 2. Enriquecimento de Dados
            await self._enrich_affiliate(event)
            await self._enrich_checkout(event)

            # Ajustes de datas para Refund/Rebill
            self._adjust_event_by_action_type(event)

            # Telefone da DigiStore24 (o postback não traz; vem do webhook)
            self._fill_digistore24_phone(event)

            # 3. Preparação do Sales Status
            sales_status_obj = None

            # Eventos de TESTE não geram impacto financeiro (sales_status)
            if event.is_test:
                logger.info(
                    f"Evento de TESTE detectado (Order: {order_id}). "
                    f"Status financeiro será ignorado."
                )

            # Apenas ações rastreáveis geram sales_status
            elif event.action_type in TRACKABLE_ACTIONS:
                payload = event.payload or {}
                amount_affected = self._calculate_amount_affected(event)

                sales_status_obj = SalesStatus(
                    event_id=UUID("00000000-0000-0000-0000-000000000000"),
                    order_id=order_id,
                    affiliate_id=event.affiliate_id,
                    product_id=event.product_id,
                    network=self._network_value(event.network),
                    status_type=event.action_type,
                    status_reason=payload.get("comments"),
                    status_date=event.event_date,
                    status_time=event.event_time,
                    amount_affected=amount_affected,
                )

            # 4. Envia o Evento e o Status (se houver) para o banco via RPC
            result = self.db.save_event_transaction(event, sales_status_obj)

            if not result:
                return False

            event_id = result.get("id") if isinstance(result, dict) else None

            # Venda nova x reprocessada: a RPC devolve "inserted" (false =
            # caiu no upsert). Reprocessar não pode mandar o lead de novo em
            # nenhum canal. RPC antiga, sem "inserted": trata como nova.
            inserted = result.get("inserted", True) if isinstance(result, dict) else True
            order_ctx = f"order {order_id}"
            ctx_cache: list[LeadContext] = []

            def order_context() -> LeadContext:
                if not ctx_cache:
                    ctx_cache.append(self._order_context(event))
                return ctx_cache[0]

            # 5. Lead pra Nuyu: só venda front ao vivo (_is_front_sale), nunca
            # backfill/retro. Upsell/downsell/orderbump é a mesma pessoa e
            # duplicava o lead na Nuyu.
            if (
                self.nuyu_lead_enabled
                and inserted is not False
                and self._is_front_sale(event)
                and self._routed(CHANNEL_NUYU, order_context, order_ctx)
            ):
                product_name = self.db.get_product_name(event.product_id)
                self._enqueue_nuyu_lead(
                    build_order_payload(event, product_name=product_name),
                    context=f"order {order_id}",
                    event_id=event_id,
                )

            # 6. Lead pro AWeber: só venda nova ao vivo, nunca teste. Refund e
            # chargeback chegam como linhas "Purchase" com outro action_type,
            # então o filtro de NEWORDER já os deixa de fora.

            if (
                self.aweber_enabled
                and inserted is not False
                and self._is_aweber_order(event)
                and self._routed(CHANNEL_EMAIL, order_context, order_ctx)
            ):
                self._enqueue_aweber_lead(
                    "neworder",
                    event.product_id,
                    build_order_subscriber(event),
                    f"order {order_id}",
                    event_id=event_id,
                )

            # 7. SMS (SlickText): venda nova front, nunca teste. Só quando a
            # RPC inseriu a venda (o trigger antigo era AFTER INSERT): venda
            # reprocessada cai no upsert e não pode mandar SMS de novo depois
            # que a fila foi limpa. RPC antiga, sem "inserted": enfileira e o
            # enqueue_slicktext_order barra o que já está na fila.
            if (
                self.slicktext_order_enabled
                and inserted is not False
                and self._is_front_sale(event)
                and self._routed(CHANNEL_SMS, order_context, order_ctx)
            ):
                self._enqueue_slicktext_order(event, event_id)

            # 8. SalesBound (JVZoo/BuyGoods): payload original da rede, só
            # venda front nova, mesmo critério dos outros canais. A venda da
            # DigiStore24 tem IPN próprio (/digistore24/salesbound).
            if (
                self._network_value(event.network) in self.sales_bound_networks
                and self._network_value(event.network) != NetworkType.DIGISTORE24.value
                and inserted is not False
                and self._is_front_sale(event)
                and self._routed(CHANNEL_SALESBOUND, order_context, order_ctx)
            ):
                self._enqueue_sales_bound_order(event, event_id)

            # 9. HelpGrid (só JVZoo): venda front nova, JVZIPN cru. Fora do
            # roteamento por canal, como o abandono.
            if (
                self.helpgrid_sale_url
                and self._network_value(event.network) == NetworkType.JVZOO.value
                and inserted is not False
                and self._is_front_sale(event)
            ):
                self._enqueue_helpgrid_order(event, event_id)

            # 10. Purchase pro RedTrack (só front, só afiliado interno)
            self.enqueue_redtrack_conversion(event, event_id)

            return True

        except Exception as e:
            # Propaga em vez de engolir: erro de infra (ex: Supabase indisponível)
            # não pode virar "False" indistinguível de um skip legítimo (CANCEL) —
            # isso fazia o job em worker.py ser dado como concluído com sucesso,
            # sem retry do ARQ e sem marcar o inbox como "failed" (visto em
            # produção: pedidos reais perdidos silenciosamente numa instabilidade
            # do Supabase em 2026-08-14). Quem chama (task_process_webhook,
            # retro_service) já trata exceção corretamente.
            logger.exception(f"Erro fatal ao processar evento {event.order_id}: {e}")
            raise

    def _fill_digistore24_phone(self, event: NormalizedEvent) -> None:
        """
        O S2S postback de venda da DigiStore24 não tem placeholder de
        telefone. Quem traz é o webhook "Orders by customers"
        (/digistore24/order-contact), que grava em digistore24_order_contacts.
        Se ele chegou antes da venda, o telefone é aplicado aqui; se chegar
        depois, o próprio webhook faz o UPDATE na events. Falha na busca não
        derruba a venda.
        """
        if self._network_value(event.network) != NetworkType.DIGISTORE24.value:
            return
        if (event.customer_phone or "").strip():
            return
        try:
            phone = self.db.get_digistore24_order_phone(event.order_id)
        except Exception:
            logger.exception(
                f"Falha ao buscar telefone DigiStore24 (Order: {event.order_id})"
            )
            return
        if phone:
            event.customer_phone = phone

    async def _enrich_affiliate(self, event: NormalizedEvent) -> None:
        """
        Localiza ou cria o afiliado vinculado ao evento.

        Se o afiliado não existir no banco, ele é criado automaticamente
        (Auto-provisioning) para garantir integridade referencial.
        """
        external_aff_id = event.order_details.external_affiliate_id
        if not external_aff_id:
            return

        network = self._network_value(event.network)

        # 1. Extrai o account_id logo no começo
        account_id = event.payload.get("account_id") if event.payload else None

        # 2. Busca usando network, aff_id E account_id
        affiliate = self.db.get_affiliate_by_external_id(
            network=network, aff_id=external_aff_id, account_id=account_id
        )

        if not affiliate:
            aff_name = event.order_details.external_affiliate_name or "Tiger Offers"

            # 3. Fallback por nome (mesmo network/account_id) antes de criar --
            # cobre o caso de uma mesma plataforma expor o mesmo afiliado real
            # com esquemas de ID diferentes em endpoints diferentes (ex: a
            # PagAmerican usa `affiliateId` numérico no REST e
            # `affiliation.code` alfanumérico no webhook). Sem isso, cada
            # esquema criaria sua própria linha duplicada pro mesmo afiliado.
            # Não afeta a BuyGoods na prática: lá, contas diferentes com o
            # mesmo aff_name ("Tiger Offers") continuam em linhas separadas
            # porque o account_id (que aqui entra no mesmo filtro) já as
            # diferencia.
            affiliate = self.db.get_affiliate_by_name(
                network=network, aff_name=aff_name, account_id=account_id
            )

        if not affiliate:
            aff_name = event.order_details.external_affiliate_name or "Tiger Offers"

            # Busca o ID do Tear 0
            default_tear_id = self.db.get_default_tear_id()

            # Cria o objeto com o tear_id e account_id preenchidos
            new_affiliate = Affiliate(
                network=network,
                aff_id=external_aff_id,
                aff_name=aff_name,
                status=AffiliateStatus.ACTIVE,
                tear_id=default_tear_id,
                account_id=str(account_id) if account_id else None,
            )

            try:
                affiliate = self.db.create_affiliate(new_affiliate)
            except Exception:
                # Fallback em caso de race condition: busca usando os três parâmetros
                affiliate = self.db.get_affiliate_by_external_id(
                    network=network, aff_id=external_aff_id, account_id=account_id
                )

        if affiliate and affiliate.id:
            event.affiliate_id = affiliate.id

    async def _enrich_checkout(self, event: NormalizedEvent) -> None:
        """
        Enriquece o evento com dados de Checkout e Produto.

        Tenta vincular o código do checkout (codename) a um produto e etapa
        do funil. Se falhar, tenta buscar pelo nome do produto.
        Em último caso, loga o erro no Slack e assume valores padrão (Purchase/1).
        """
        checkout_code = event.order_details.external_checkout_code
        account_id = event.payload.get("account_id") if event.payload else None

        checkout_info: Optional[CheckoutInfo] = None
        is_exact_match = False

        # 1. Tentativa de busca pelo Código (Match Exato)
        if checkout_code:
            checkout_info = self.db.get_checkout_by_code(checkout_code, account_id)

            if checkout_info:
                is_exact_match = True
                logger.debug(
                    f"Checkout vinculado via código: {checkout_code} "
                    f"(Account: {account_id})"
                )
            else:
                logger.warning(
                    f"product_codename '{checkout_code}' "
                    f"(Account: {account_id}) não encontrado."
                )

                if self.slack:
                    # URL de Compra
                    buy_url = event.payload.get("buy_url") if event.payload else None

                    self.slack.notify_codename_not_found(
                        network=self._network_value(event.network),
                        order_id=event.order_id,
                        product=event.order_details.product_name or "N/A",
                        codename=checkout_code,
                        account_id=event.account_id,
                        buy_url=buy_url,
                        aff_id=event.order_details.external_affiliate_id,
                        aff_name=event.order_details.external_affiliate_name,
                    )

        # 2. Fallback por nome do produto
        if not checkout_info:
            product_name = event.order_details.product_name
            if product_name:
                checkout_info = self.db.find_checkout_by_product_name(product_name)

        # 3. Condições do checkout_code
        if checkout_info:
            event.product_id = checkout_info.product_id
            event.funnel_number = checkout_info.funnel_number

            if is_exact_match:
                event.checkout_id = checkout_info.checkout_id
                event.funnel_stage = checkout_info.funnel_stage
            else:
                # Fallback: Se não existir o checkout_code na checkouts:
                # funnel_stage: Purchase e funnel_number: 1
                event.checkout_id = None
                event.funnel_stage = "Purchase"
                event.funnel_number = 1

    def _adjust_event_by_action_type(self, event: NormalizedEvent) -> None:
        """
        Corrige datas e valores do evento baseado no tipo de ação.

        Refunds e Rebills muitas vezes trazem a data da transação original
        no campo principal. Este método move a data real do reembolso/recorrência
        para o campo `event_date`.
        """
        payload = event.payload or {}
        action_type = event.action_type

        if action_type == ActionType.REFUND:
            if event.network == NetworkType.BUYGOODS:
                refund_date_str = payload.get("date_refunded")
                if refund_date_str:
                    date, time = parse_date(refund_date_str, event.network)
                    if date:
                        event.event_date = date
                        event.event_time = time

                refund_amount = safe_float(payload.get("refund_amount"))
                if refund_amount > 0:
                    event.sale_total = refund_amount

        elif action_type == ActionType.REBILL:
            if event.network == NetworkType.BUYGOODS:
                trans_date_str = payload.get("transaction_date")
                if trans_date_str:
                    date, time = parse_date(trans_date_str, event.network)
                    if date:
                        event.event_date = date
                        event.event_time = time
                        logger.debug(f"Rebill data ajustada: {date} {time}")

    def _create_sales_status(self, event: NormalizedEvent, event_id: str) -> None:
        """
        (Legado/Auxiliar) Cria registro de status manualmente.

        Nota: Atualmente o método principal usa `save_event_transaction` (RPC)
        que faz isso atomicamente. Este método pode ser usado em contextos
        onde a RPC não é aplicável.
        """
        payload = event.payload or {}
        amount_affected = self._calculate_amount_affected(event)

        status = SalesStatus(
            event_id=event_id,
            order_id=event.order_id,
            affiliate_id=event.affiliate_id,
            product_id=event.product_id,
            network=self._network_value(event.network),
            status_type=event.action_type,
            status_reason=payload.get("comments"),
            status_date=event.event_date,
            status_time=event.event_time,
            amount_affected=amount_affected,
        )

        try:
            self.db.create_sales_status(status)
        except Exception as e:
            error_str = str(e).lower()
            if "23503" in error_str or "foreign key" in error_str:
                logger.info(
                    f"Status ignorado - evento pai não persistido: {event.order_id}"
                )
            else:
                raise

    def _calculate_amount_affected(self, event: NormalizedEvent) -> float:
        """
        Calcula o valor financeiro afetado pela ação.

        Para Vendas: É o valor total da venda.
        Para Refunds/Chargebacks: É o valor devolvido/disputado (negativo ou loss).
        """
        payload = event.payload or {}
        action_type = event.action_type

        if action_type in LOSS_ACTIONS:
            if event.network == NetworkType.BUYGOODS:
                if action_type == ActionType.REFUND:
                    amount = safe_float(payload.get("refund_amount"))
                    return amount or safe_float(payload.get("total_clean"))

                if action_type == ActionType.CHARGEBACK:
                    amount = safe_float(payload.get("total_amount_charged"))
                    return amount or safe_float(payload.get("total_clean"))

            if event.network == NetworkType.PAGAMERICAN:
                # `event.sale_total` já foi ajustado na normalização (refund
                # usa `refund.amountRefunded`, em dólares); pra ações de perda
                # ainda não mapeadas (ex: chargeback), cai no total do pedido.
                return event.sale_total

            amount = safe_float(payload.get("amount"))
            return abs(amount) if amount < 0 else amount

        return event.sale_total

    def _cart_refs(
        self,
        network: NetworkType,
        codename: Optional[str],
        account_id: Optional[str] = None,
    ) -> dict:
        """
        network_id, product_id e checkout_id do carrinho abandonado (colunas
        de abandoned_carts; checkout_id alimenta potes/ticket/idioma no
        roteamento por canal). O produto vem do checkout do codename; codename não
        cadastrado fica sem product_id. Falha aqui nunca impede de salvar o
        carrinho.
        """
        refs = {}
        try:
            network_id = self.db.get_network_id(network)
            if network_id:
                refs["network_id"] = str(network_id)
            checkout_info = (
                self.db.get_checkout_by_code(codename, account_id) if codename else None
            )
            if checkout_info:
                refs["product_id"] = str(checkout_info.product_id)
                refs["checkout_id"] = str(checkout_info.checkout_id)
        except Exception:
            logger.exception(f"Falha ao buscar produto/rede do carrinho {codename}")
        return refs

    def _routed_cart(self, channel: str, cart_data: dict) -> bool:
        """Gate de canal do carrinho (síncrono: só consultas com cache)."""
        return self._routed(
            channel,
            lambda: self._cart_context(cart_data),
            f"abandon {cart_data.get('product_codename')}",
        )

    def _enqueue_abandon_aweber(
        self, cart_data: dict, cart: dict, network: NetworkType
    ) -> None:
        """Lead de carrinho abandonado pra lista de abandono do produto."""
        self._enqueue_aweber_lead(
            "abandon",
            cart_data.get("product_id"),
            build_abandon_subscriber(cart_data, network.value),
            f"abandon {cart_data.get('customer_email')}",
            abandoned_cart_id=cart.get("id"),
        )

    def _enqueue_slicktext_abandon(
        self, cart_data: dict, cart: dict, network: NetworkType, country_fallback: str = "US"
    ) -> None:
        """
        Carrinho abandonado pra slicktext_sync_queue (SMS). O cron valida
        o telefone e envia; aqui só registra, com o id do carrinho. Nunca
        deixa uma falha aqui derrubar o processamento do carrinho.
        """
        location = cart_data.get("location") or {}
        payload = {
            "name": cart_data.get("customer_name", ""),
            "phone": cart_data.get("customer_phone", ""),
            "product_codename": cart_data.get("product_codename", ""),
            "country": location.get("country") or country_fallback,
        }
        context = f"abandon {cart_data.get('customer_email')}"
        try:
            # SMS só pras listas da slicktext_product_lists. Sem product_id
            # (checkout não achado) enfileira assim mesmo: o cron registra o
            # erro, que é pra corrigir.
            product_id = cart_data.get("product_id")
            if product_id and not self.db.has_slicktext_list(
                product_id, "abandoned_list_id"
            ):
                logger.info(
                    f"Produto {product_id} sem lista de abandono na "
                    f"slicktext_product_lists: SMS não enfileirado ({context})"
                )
                return
            if self.db.enqueue_slicktext_abandon(cart.get("id"), network.value, payload):
                logger.info(f"Abandono enfileirado pro SlickText | {context}")
            else:
                logger.warning(f"Abandono NÃO enfileirado pro SlickText ({context})")
        except Exception:
            logger.exception(f"Falha ao enfileirar abandono SlickText ({context})")

    def _enqueue_abandon_webhook(
        self, cart_data: dict, cart: dict, network: NetworkType
    ) -> None:
        """
        Todo carrinho abandonado pra abandon_webhook_queue (webhook do
        Douglas), em JSON padronizado. Sem roteamento nem filtro de produto.
        Nunca derruba o processamento do carrinho.
        """
        context = f"abandon {cart_data.get('customer_email')}"
        try:
            product_id = cart_data.get("product_id")
            product_name = self.db.get_product_name(product_id) if product_id else None
            payload = abandon_webhook_service.build_payload(
                cart_data, cart, network.value, product_name=product_name
            )
            if self.db.enqueue_abandon_webhook(cart.get("id"), network.value, payload):
                logger.info(f"Abandono enfileirado pro webhook de abandono | {context}")
            else:
                logger.warning(f"Abandono NÃO enfileirado pro webhook de abandono ({context})")
        except Exception:
            logger.exception(f"Falha ao enfileirar abandono no webhook de abandono ({context})")

    def _enqueue_helpgrid_abandon(self, cart_data: dict, cart: dict, payload: dict) -> None:
        """
        Carrinho abandonado da JVZoo pra helpgrid_lead_queue, com o payload
        exatamente como a JVZoo mandou (é o formato que a HelpGrid aceita),
        na URL única de abandono: qualquer produto, a HelpGrid identifica pelo
        payload. Sem roteamento por canal. Nunca derruba o processamento do
        carrinho.
        """
        context = f"abandon {cart_data.get('customer_email')}"
        try:
            row = {
                "lead_type": "abandon",
                "url": self.helpgrid_abandon_url,
                "email": cart_data.get("customer_email") or None,
                "payload": payload,
                "abandoned_cart_id": str(cart.get("id")) if cart.get("id") else None,
            }
            if self.db.enqueue_helpgrid_lead(row):
                logger.info(f"Abandono enfileirado pra HelpGrid | {context}")
            else:
                logger.warning(f"Abandono NÃO enfileirado pra HelpGrid ({context})")
        except Exception:
            logger.exception(f"Falha ao enfileirar abandono HelpGrid ({context})")

    def _enqueue_helpgrid_order(self, event: NormalizedEvent, event_id) -> None:
        """
        Venda da JVZoo pra helpgrid_lead_queue com o JVZIPN cru (o postback
        S2S é outro formato e fica de fora). O cverify original é o da nossa
        secret JVZoo: o worker refaz com a secret da HelpGrid no envio. Nunca
        derruba o processamento da venda.
        """
        context = f"order {event.order_id}"
        payload = event.payload or {}
        try:
            if not sales_bound_service.is_jvzoo_ipn(payload):
                logger.info(f"JVZoo sem JVZIPN (postback S2S): HelpGrid pula ({context})")
                return
            row = {
                "lead_type": "neworder",
                "url": self.helpgrid_sale_url,
                "email": event.customer_email or None,
                "payload": payload,
                "event_id": self._normalize_uuid(event_id),
            }
            if self.db.enqueue_helpgrid_lead(row):
                logger.info(f"Venda enfileirada pra HelpGrid | {context}")
            else:
                logger.warning(f"Venda NÃO enfileirada pra HelpGrid ({context})")
        except Exception:
            logger.exception(f"Falha ao enfileirar venda HelpGrid ({context})")

    async def process_buygoods_abandon_cart(self, payload: dict) -> bool:
        """
        Processa o payload de carrinho abandonado da BuyGoods.
        """
        try:
            action_type = payload.get("action_type", "abandon")
            customer_email = payload.get("emailaddress", "")

            # Agrupando endereço num JSONB
            location = {
                "address": payload.get("address", ""),
                "city": payload.get("city", ""),
                "state": payload.get("state", ""),
                "country": payload.get("country", ""),
            }

            cart_data = {
                "action_type": action_type,
                "customer_name": payload.get("name", ""),
                "customer_email": customer_email,
                "customer_phone": payload.get("phone", ""),
                "ipaddress": payload.get("ipaddress", ""),
                "product_codename": payload.get("product_codename", ""),
                "location": location,
                "payload": payload,
                "is_recovered": False,
            }

            # Usa o repositório instanciado — chamada síncrona/bloqueante do
            # client Supabase, offload pra thread pra não travar o event
            # loop (e outros requests concorrentes) se o Supabase demorar.
            cart_data.update(
                await asyncio.to_thread(
                    self._cart_refs,
                    NetworkType.BUYGOODS,
                    cart_data["product_codename"],
                    payload.get("account_id"),
                )
            )
            result = await asyncio.to_thread(self.db.insert_abandoned_cart, cart_data)

            if result and self.abandon_webhook_enabled:
                await asyncio.to_thread(
                    self._enqueue_abandon_webhook, cart_data, result, NetworkType.BUYGOODS
                )

            if result and self.nuyu_lead_enabled and self._routed_cart(CHANNEL_NUYU, cart_data):
                product_name = self._resolve_product_name_by_codename(
                    cart_data["product_codename"], payload.get("account_id")
                )
                self._enqueue_nuyu_lead(
                    build_abandoned_cart_payload(cart_data, product_name=product_name),
                    context=f"abandon {customer_email}",
                    abandoned_cart_id=result.get("id"),
                )

            if result and self.aweber_enabled and self._routed_cart(CHANNEL_EMAIL, cart_data):
                # Roda na API (rota /buygoods/abandon), não no worker: as
                # chamadas síncronas ao Supabase vão pra thread pra não travar
                # o event loop.
                await asyncio.to_thread(
                    self._enqueue_abandon_aweber,
                    cart_data,
                    result,
                    NetworkType.BUYGOODS,
                )

            if result and self.slicktext_abandon_enabled and self._routed_cart(
                CHANNEL_SMS, cart_data
            ):
                await asyncio.to_thread(
                    self._enqueue_slicktext_abandon,
                    cart_data,
                    result,
                    NetworkType.BUYGOODS,
                )

            if (
                result
                and NetworkType.BUYGOODS.value in self.sales_bound_networks
                and self._routed_cart(CHANNEL_SALESBOUND, cart_data)
            ):
                # Mesmo charset em que a rota decodificou o corpo
                await asyncio.to_thread(
                    self._enqueue_sales_bound_abandon,
                    cart_data,
                    result,
                    NetworkType.BUYGOODS,
                    payload,
                    "iso-8859-1",
                )

            return bool(result)

        except Exception as e:
            logger.exception(
                f"Erro fatal ao processar abandon cart (Email: {payload.get('emailaddress')}): {e}"
            )
            return False

    async def process_jvzoo_abandon_cart(
        self, payload: dict, raw: Optional[tuple[str, str]] = None
    ) -> bool:
        """
        Carrinho abandonado da JVZoo: postback "Self-Managed Abandoned Cart"
        (My Account > Account Details > Seller Settings; um por conta). Campos
        do exemplo da JVZoo: product_id, email, customer_name, product_name,
        product_description, product_image_url, phone_number. O product_id é
        o mesmo checkout_code das vendas JVZoo. Sem IP nem endereço.

        raw = (corpo original em latin-1, content-type), pra SalesBound
        receber exatamente o que a JVZoo mandou.
        """
        customer_email = str(payload.get("email") or "").strip()
        try:
            product_codename = str(payload.get("product_id") or "").strip()
            cart_data = {
                "action_type": "abandon",
                "customer_name": payload.get("customer_name", "") or "",
                "customer_email": customer_email,
                "customer_phone": payload.get("phone_number", "") or "",
                "ipaddress": "",
                "product_codename": product_codename,
                "location": {"address": "", "city": "", "state": "", "country": ""},
                "payload": payload,
                "is_recovered": False,
            }
            cart_data.update(
                await asyncio.to_thread(self._cart_refs, NetworkType.JVZOO, product_codename)
            )
            result = await asyncio.to_thread(self.db.insert_abandoned_cart, cart_data)

            if result and self.abandon_webhook_enabled:
                await asyncio.to_thread(
                    self._enqueue_abandon_webhook, cart_data, result, NetworkType.JVZOO
                )

            if result and self.helpgrid_abandon_url:
                await asyncio.to_thread(
                    self._enqueue_helpgrid_abandon, cart_data, result, payload
                )

            if result and self.nuyu_lead_enabled and self._routed_cart(CHANNEL_NUYU, cart_data):
                product_name = self._resolve_product_name_by_codename(
                    product_codename
                ) or payload.get("product_name")
                self._enqueue_nuyu_lead(
                    build_abandoned_cart_payload(cart_data, product_name=product_name),
                    context=f"abandon {customer_email}",
                    abandoned_cart_id=result.get("id"),
                )

            if result and self.aweber_enabled and self._routed_cart(CHANNEL_EMAIL, cart_data):
                await asyncio.to_thread(
                    self._enqueue_abandon_aweber, cart_data, result, NetworkType.JVZOO
                )

            if result and self.slicktext_abandon_enabled and self._routed_cart(
                CHANNEL_SMS, cart_data
            ):
                await asyncio.to_thread(
                    self._enqueue_slicktext_abandon, cart_data, result, NetworkType.JVZOO
                )

            if (
                result
                and NetworkType.JVZOO.value in self.sales_bound_networks
                and self._routed_cart(CHANNEL_SALESBOUND, cart_data)
            ):
                await asyncio.to_thread(
                    self._enqueue_sales_bound_abandon,
                    cart_data,
                    result,
                    NetworkType.JVZOO,
                    payload,
                    "utf-8",
                    raw,
                )

            return bool(result)

        except Exception as e:
            logger.exception(f"Erro ao processar abandon JVZoo (Email: {customer_email}): {e}")
            return False

    async def process_digistore24_abandon_cart(self, payload: dict) -> bool:
        """
        Processa o carrinho abandonado da DigiStore24 (IPN webhook "Input of
        contact details on order forms"; order_id vem como "CART-<n>").

        Diferenças em relação à BuyGoods:
        - Nome vem separado em `first_name`/`last_name`, telefone em
          `phone_no`, país em `country_code` (ISO-2).
        - `product_id` (id do produto na DigiStore) é o equivalente ao
          `product_codename` -- mesmo valor usado como checkout_code nas
          vendas da DigiStore (normalizer).
        - Não manda url do checkout (`checkout_url` vem vazio). Enquanto o
          checkout não estiver cadastrado, o lead da Nuyu sai com o nome do
          produto que a DigiStore manda.
        """
        customer_email = payload.get("email", "")

        try:
            product_codename = payload.get("product_id", "")
            customer_name = " ".join(
                filter(None, [payload.get("first_name"), payload.get("last_name")])
            )

            location = {
                "address": payload.get("street", ""),
                "city": payload.get("city", ""),
                "state": payload.get("state", ""),
                "country": payload.get("country_code", ""),
            }

            cart_data = {
                "action_type": "abandon",
                "customer_name": customer_name,
                "customer_email": customer_email,
                "customer_phone": payload.get("phone_no", ""),
                "ipaddress": "",
                "product_codename": product_codename,
                "location": location,
                "payload": payload,
                "is_recovered": False,
            }

            cart_data.update(
                await asyncio.to_thread(
                    self._cart_refs, NetworkType.DIGISTORE24, product_codename
                )
            )
            result = await asyncio.to_thread(self.db.insert_abandoned_cart, cart_data)

            if result and self.abandon_webhook_enabled:
                await asyncio.to_thread(
                    self._enqueue_abandon_webhook, cart_data, result, NetworkType.DIGISTORE24
                )

            if result and self.nuyu_lead_enabled and self._routed_cart(CHANNEL_NUYU, cart_data):
                product_name = self._resolve_product_name_by_codename(
                    product_codename
                ) or payload.get("product_name")
                self._enqueue_nuyu_lead(
                    build_abandoned_cart_payload(cart_data, product_name=product_name),
                    context=f"abandon {customer_email}",
                    abandoned_cart_id=result.get("id"),
                )

            if result and self.aweber_enabled and self._routed_cart(CHANNEL_EMAIL, cart_data):
                await asyncio.to_thread(
                    self._enqueue_abandon_aweber,
                    cart_data,
                    result,
                    NetworkType.DIGISTORE24,
                )

            if result and self.slicktext_abandon_enabled and self._routed_cart(
                CHANNEL_SMS, cart_data
            ):
                await asyncio.to_thread(
                    self._enqueue_slicktext_abandon,
                    cart_data,
                    result,
                    NetworkType.DIGISTORE24,
                )

            if (
                result
                and NetworkType.DIGISTORE24.value in self.sales_bound_networks
                and self._routed_cart(CHANNEL_SALESBOUND, cart_data)
            ):
                # Mesma URL da venda DS24 (Douglas, 03/12: "abandono segue o
                # mesmo padrão de neworder"); a SalesBound ainda vai dizer se
                # o carrinho precisa de outro endpoint.
                await asyncio.to_thread(
                    self._enqueue_sales_bound_abandon,
                    cart_data,
                    result,
                    NetworkType.DIGISTORE24,
                    payload,
                    "utf-8",
                )

            return bool(result)

        except Exception as e:
            logger.exception(
                f"Erro fatal ao processar abandon cart DigiStore (Email: {customer_email}): {e}"
            )
            return False

    async def process_pagamerican_abandon_cart(self, body: dict) -> bool:
        """
        Processa o evento de checkout abandonado da PagAmerican
        (checkout.session.abandoned.v-1.0.0).

        Diferenças em relação à BuyGoods:
        - Dados do cliente vêm aninhados em `checkoutForm`, não soltos no
          payload; nome vem em `firstName`/`lastName` separados.
        - `offerCode` é o equivalente ao `product_codename` (mesmo campo
          usado como checkout_code nas vendas reais da PagAmerican).
        - Não tem `account_id` (conceito exclusivo da BuyGoods) nem
          `ipaddress` nesse evento especificamente.
        """
        checkout_form = body.get("checkoutForm") or {}
        customer_email = checkout_form.get("email", "")

        try:
            offer_code = body.get("offerCode", "")
            customer_name = " ".join(
                filter(
                    None,
                    [checkout_form.get("firstName"), checkout_form.get("lastName")],
                )
            )

            location = {
                "address": checkout_form.get("address1", ""),
                "city": checkout_form.get("city", ""),
                "state": checkout_form.get("state", ""),
                "country": checkout_form.get("country", ""),
            }

            cart_data = {
                "action_type": "abandon",
                "customer_name": customer_name,
                "customer_email": customer_email,
                "customer_phone": checkout_form.get("phone", ""),
                "ipaddress": "",
                "product_codename": offer_code,
                "location": location,
                "payload": body,
                "is_recovered": False,
            }

            cart_data.update(
                await asyncio.to_thread(
                    self._cart_refs, NetworkType.PAGAMERICAN, offer_code
                )
            )
            result = await asyncio.to_thread(self.db.insert_abandoned_cart, cart_data)

            if result and self.abandon_webhook_enabled:
                await asyncio.to_thread(
                    self._enqueue_abandon_webhook, cart_data, result, NetworkType.PAGAMERICAN
                )

            if result and self.nuyu_lead_enabled and self._routed_cart(CHANNEL_NUYU, cart_data):
                product_name = self._resolve_product_name_by_codename(offer_code)
                self._enqueue_nuyu_lead(
                    build_abandoned_cart_payload(cart_data, product_name=product_name),
                    context=f"abandon {customer_email}",
                    abandoned_cart_id=result.get("id"),
                )

            if result and self.aweber_enabled and self._routed_cart(CHANNEL_EMAIL, cart_data):
                self._enqueue_abandon_aweber(cart_data, result, NetworkType.PAGAMERICAN)

            if result and self.slicktext_abandon_enabled and self._routed_cart(
                CHANNEL_SMS, cart_data
            ):
                await asyncio.to_thread(
                    self._enqueue_slicktext_abandon,
                    cart_data,
                    result,
                    NetworkType.PAGAMERICAN,
                )

            return bool(result)

        except Exception as e:
            logger.exception(
                f"Erro fatal ao processar abandon cart PagAmerican (Email: {customer_email}): {e}"
            )
            return False
