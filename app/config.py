import tempfile
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Define as configurações globais e segredos da aplicação.

    As variáveis são carregadas automaticamente do arquivo .env ou das variáveis
    de ambiente do sistema operacional. O Pydantic valida os tipos (str, bool, etc)
    na inicialização.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        frozen=True,
    )

    # API
    app_name: str = "Webhook Normalizer"
    debug: bool = False

    # Segurança
    webhook_secret: str
    upload_api_key: str
    funnel_sync_api_key: str = ""
    redtrack_offers_api_key: str = ""
    slicktext_setup_endpoint_key: str = ""
    # X-API-KEY do POST /slicktext/inputs (input de leads em lote, chamado pela edge)
    slicktext_input_endpoint_key: str = ""
    # Secret Key da JVZoo (My Account → Seller Settings) -- valida o cverify do JVZIPN v2
    jvzoo_secret_key: str = ""

    # Supabase
    supabase_url: str
    supabase_key: str

    # Redis
    redis_host: str = "redis"
    redis_port: int = 6379
    redis_password: str | None = None

    # Web Scanner
    scanner_secret_token: str
    ssh_host: str
    ssh_username: str
    ssh_password: str
    ssh_port: int = 65002
    remote_script_path: str = "/home/u463185610/scripts/get_codenames"
    hosting_base: str = "/home/u463185610/domains"

    # Slack
    slack_bot_token: str
    slack_default_channel: str = "#None"
    slack_monitor_channel: str = "#monitor-sites"
    slack_maxweb_targets: str = "#monitor-sites"
    slack_slicktext_channel: str = "#tech-sms"  # alerta de conta SlickText desativada
    slack_offers_channel: str = "#backend-geral"  # aviso de oferta criada (/offers-rt-ap)

    # Blacklist de codenames
    codename_blacklist_prefixes: tuple[str, ...] = ("calls", "wc")

    # Arquivos
    temp_dir: str = tempfile.gettempdir()

    # SlickText & AbstractAPI
    abstract_api_key: str = ""
    slicktext_api_url: str = "https://api.slicktext.com/v1"

    # RedTrack
    redtrack_api_key: str = ""
    redtrack_user_id: str = ""
    # Data de corte (YYYY-MM-DD) do envio de conversões pro RedTrack: só
    # vendas com event_date >= essa data entram na fila. Vazio = desligado.
    # Deve ser o dia em que a ponte do terceiro for desligada -- antes disso
    # os dois enviariam o mesmo Purchase (duplicado no RedTrack).
    redtrack_conversions_send_from: str = ""
    # Lista de products.id (separados por vírgula) que NÃO enviam conversões
    # -- exceção, ex: produto que ainda não migrou. Vazio = todo produto de
    # internal_aff_ids envia.
    redtrack_conversions_excluded_product_ids: str = ""
    # Redes (NetworkType.value, separadas por vírgula) que enviam conversões.
    # DigiStore24 fica de fora até a conta de afiliado da Tiger estar no ar e
    # o IPN de afiliado validado com uma venda real. JVZoo fica de fora até os
    # pares (produto, aid) estarem em internal_aff_ids.
    redtrack_conversions_networks: str = "BuyGoods"
    # Redes que mandam o Purchase pelo postback em vez da API (POST
    # /conversions) quando a venda tem product (subid4). Só o postback aceita o `product` (Content ID do
    # Facebook). Vale na hora do envio, inclusive pra linhas já na fila.
    # Vazio = tudo pela API.
    redtrack_postback_networks: str = ""
    redtrack_postback_url: str = "https://f0usr.ttrk.io/postback"

    @property
    def redtrack_postback_network_set(self) -> frozenset[str]:
        return frozenset(
            n.strip() for n in self.redtrack_postback_networks.split(",") if n.strip()
        )

    @property
    def redtrack_conversions_network_set(self) -> frozenset[str]:
        return frozenset(
            n.strip() for n in self.redtrack_conversions_networks.split(",") if n.strip()
        )

    @property
    def redtrack_conversions_excluded_product_id_set(self) -> frozenset[str]:
        return frozenset(
            p.strip()
            for p in self.redtrack_conversions_excluded_product_ids.split(",")
            if p.strip()
        )

    # PagAmerican
    pagamerican_api_key: str = ""

    # Templates de VSL (gerados pelo /offers-rt-ap; POST /vsl-templates pra
    # regerar): o psstock.site no ar NÃO é o da hospedagem do ssh_host (lá só
    # tem uma cópia antiga de PVs/) -- tem credencial SFTP própria.
    psstock_sftp_host: str = ""
    psstock_sftp_port: int = 22
    psstock_sftp_username: str = ""
    psstock_sftp_password: str = ""
    # Chave privada, em ordem de prioridade: conteúdo em base64 (produção:
    # `base64 -w0 chave` no .env, chave própria do dashboard sem passphrase),
    # caminho de arquivo, ou a senha acima.
    psstock_sftp_key_b64: str = ""
    psstock_sftp_key_path: str = ""
    psstock_sftp_key_passphrase: str = ""
    # Pasta remota que é servida em psstock_pvs_url (.../public_html/PVs)
    psstock_pvs_dir: str = ""
    psstock_pvs_url: str = "https://psstock.site/PVs"

    # ZIPs do catálogo de afiliados (mesma hospedagem/credencial do ssh_host)
    catalog_templates_dir: str = (
        "/home/u463185610/domains/catalog.tigeroffers.com/public_html/assets/html-templates"
    )
    catalog_templates_url: str = "https://catalog.tigeroffers.com/assets/html-templates"

    # AutoPages (projeto Supabase separado)
    autopages_supabase_url: str = ""
    autopages_supabase_service_role: str = ""

    # Nuyu (leads: novos pedidos e carrinhos abandonados). A GNT não fala com a
    # Nuyu direto: a URL é um webhook "Catch Hook" do Zapier, e o Zap repassa
    # o lead pra Nuyu. Fila: nuyu_lead_queue.
    nuyu_webhook_url: str = ""

    # SalesBound (vendas da DigiStore24, IPN "Generic" repassado sem mudar
    # nada). Fila: sales_bound_lead_queue, preenchida pelo endpoint
    # /digistore24/salesbound. Vazio = cron não envia (a fila só acumula).
    # Valor em produção: https://api.level7labs.com/wwgrowth/digistore24/webhook.php
    sales_bound_webhook_url: str = ""
    # SalesBound também recebe JVZoo e BuyGoods (pedido de 03/12/2026), cada
    # rede num endpoint próprio da level7labs. Aqui não tem IPN dedicado: o
    # EventProcessor enfileira o payload original da rede (venda front e, na
    # BuyGoods, carrinho abandonado) re-codificado como form. Vazio = a rede
    # nem entra na fila.
    # Produção: https://api.level7labs.com/wwgrowth/jvzoo/webhook.php
    sales_bound_jvzoo_webhook_url: str = ""
    # Produção: https://api.level7labs.com/wwgrowth/buygoods/webhook.php
    sales_bound_buygoods_webhook_url: str = ""

    # Webhook de carrinho abandonado do Douglas (pedido de 04/12/2026): TODO
    # carrinho, de qualquer rede, em JSON padronizado
    # (services/abandon_webhook_service.py), sem roteamento por canal. Fila:
    # abandon_webhook_queue. Vazio = a fila só acumula (desde o deploy) e
    # sai tudo quando a URL for configurada.
    abandon_webhook_url: str = ""
    # Headers que a Edge Function do Douglas (Supabase) exige: a chave
    # publishable do projeto dele vai em Authorization (Bearer) e apikey; a
    # X-API-Key é a chave da função. Origin fixo no nosso domínio.
    abandon_webhook_supabase_key: str = ""
    abandon_webhook_api_key: str = ""
    abandon_webhook_origin: str = "https://webhook.tigeroffers.com"

    # Roteamento de leads por canal (channels + lead_channel_rules; contrato
    # em docs/lead-channel-routing-contrato-backend.md). Desligado = todo
    # lead segue o critério próprio de cada canal, como antes do contrato.
    # Só ligar depois da migration 20261201_lead_channel_routing.sql (seed
    # abandon + neworder catch-all em cada canal).
    lead_routing_enabled: bool = False
    # Quanto tempo o IPN da SalesBound espera a venda ser ligada (event_id)
    # antes de ser avaliado só com a rede (DigiStore24).
    sales_bound_routing_wait_minutes: int = 60
    # Ritmo do envio pra SalesBound: o firewall da level7labs devolve 403 pra
    # rajada (visto em 03/12 reenviando ~50 de uma vez: 7 passaram, o resto
    # bloqueado). Por minuto, no máximo N POSTs, com intervalo entre eles.
    sales_bound_max_per_tick: int = 5
    sales_bound_send_interval_seconds: float = 2.0

    # HelpGrid (só JVZoo): 2 URLs únicas pra todos os produtos -- a HelpGrid
    # acha o produto pelo próprio payload (mudou em 10/12; antes era 1 URL por
    # produto na helpgrid_accounts). Abandono = JSON cru da JVZoo, sem secret.
    # Venda = JVZIPN cru em form, com o cverify refeito com a secret key da
    # HelpGrid (sem ela: 403 "Verification failed"). Vazio = canal desligado.
    helpgrid_abandon_url: str = ""
    helpgrid_sale_url: str = ""
    helpgrid_secret_key: str = ""
    # Venda na fila da HelpGrid desligada por padrão (10/12: por enquanto só
    # abandono). Ligar com HELPGRID_SALE_ENABLED=true quando liberarem.
    helpgrid_sale_enabled: bool = False

    @property
    def helpgrid_sale_queue_url(self) -> str:
        """URL de venda só se ligada e dá pra assinar (senão, não enfileira)."""
        if self.helpgrid_sale_enabled and self.helpgrid_secret_key.strip():
            return self.helpgrid_sale_url.strip()
        return ""

    @property
    def sales_bound_url_by_network(self) -> dict[str, str]:
        """URL da SalesBound por rede (NetworkType.value), só as configuradas."""
        urls = {
            "DigiStore24": self.sales_bound_webhook_url,
            "JVZoo": self.sales_bound_jvzoo_webhook_url,
            "BuyGoods": self.sales_bound_buygoods_webhook_url,
        }
        return {net: url.strip() for net, url in urls.items() if url and url.strip()}

    @property
    def sales_bound_enqueue_networks(self) -> frozenset[str]:
        """
        Redes que o EventProcessor enfileira pra SalesBound. Da DigiStore24
        só o carrinho: a venda chega pelo IPN cru do /digistore24/salesbound.
        """
        return frozenset(self.sales_bound_url_by_network)

    # AWeber (leads da PagAmerican, da BuyGoods e da DigiStore24: vendas e
    # carrinhos abandonados). Os tokens OAuth ficam na tabela aweber_oauth_tokens, não
    # aqui.
    aweber_client_id: str = ""
    aweber_client_secret: str = ""
    aweber_account_id: str = ""
    # As listas de destino são por produto (qualquer rede): tabela
    # aweber_product_lists.
    # Tags extras aplicadas a TODO lead, de qualquer rede, separadas por
    # vírgula. A tag da rede ("pagamerican"/"buygoods"/"digistore24") já vai
    # em cada lead, então isto normalmente fica vazio -- "pagamerican" aqui
    # marcaria os leads das outras redes como PagAmerican.
    aweber_default_tags: str = ""

    @property
    def aweber_enabled(self) -> bool:
        return all(
            (
                self.aweber_client_id,
                self.aweber_client_secret,
                self.aweber_account_id,
            )
        )


@lru_cache
def get_settings() -> Settings:
    """
    Retorna uma instância única (cached) das configurações.

    Utiliza `lru_cache` para evitar ler o arquivo .env a cada requisição,
    mantendo as configurações em memória após o primeiro acesso.

    Returns:
        Settings: Objeto contendo todas as configurações validadas.
    """
    return Settings()
