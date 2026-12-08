from arq.connections import RedisSettings
from arq import cron
from loguru import logger

from app.config import get_settings
from app.repositories.database import DatabaseRepository
from app.services.report_service import ReportService
from app.services.funnel_sync_service import FunnelSyncService


async def startup(ctx):
    """Inicializa as ligações quando o container do report_worker sobe."""
    logger.info("A inicializar Report Worker ARQ...")
    settings = get_settings()

    db_repo = DatabaseRepository(settings)

    # Injetamos o serviço de relatórios no Contexto (ctx) do ARQ
    ctx["report_service"] = ReportService(settings, db_repo)
    ctx["funnel_sync_service"] = FunnelSyncService(settings, db_repo)

    logger.info("Report Worker pronto e a escutar a fila 'reports_queue'!")


async def shutdown(ctx):
    logger.info("A desligar Report Worker...")
    try:
        redis = ctx.get("redis")
        if redis:
            await redis.close()
    except Exception:
        pass


async def cron_maxweb_refund_warning(ctx):
    """Executado automaticamente pelo ARQ cron"""
    logger.info("Executando Cron Diário: MaxWeb High Refund Warning")
    report_service: ReportService = ctx["report_service"]
    await report_service.generate_and_send_maxweb_refund_warning()


async def task_funnel_sync(
    ctx,
    product_id: str,
    network_id: str,
    domain: str,
    user_id: str,
    active_funnel_number: int,
    previous_funnel_number: int | None,
    active_funnel_row_id: str,
    active_funnel_history_id: str | None = None,
):
    """
    Tarefa sob demanda disparada pela API (POST /active-funnels/sync).

    Roda em background porque a varredura via SFTP de um domínio inteiro
    pode levar minutos (medido ~2-4min para o AlphaErec) — enfileirar evita
    prender a requisição HTTP e o risco de timeout de proxy/frontend nesse
    meio tempo.
    """
    logger.info(
        f"[Report Worker] Job de funnel-sync | product_id={product_id} "
        f"network_id={network_id} domain={domain}"
    )
    service: FunnelSyncService = ctx["funnel_sync_service"]
    return await service.apply(
        product_id,
        network_id,
        domain,
        user_id,
        active_funnel_number,
        previous_funnel_number,
        active_funnel_row_id,
        active_funnel_history_id,
    )


class ReportWorkerSettings:
    """Configurações exclusivas para este Worker de relatórios."""

    settings = get_settings()

    redis_settings = RedisSettings(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password,
    )

    queue_name = "reports_queue"

    on_startup = startup
    on_shutdown = shutdown
    functions = [
        task_funnel_sync,
    ]

    # AGENDAMENTO DO CRON
    cron_jobs = [
        # Refunds MaxWeb: Dispara TODOS OS DIAS às 08:00 AM BRT (11:00 AM na VPS)
        cron(cron_maxweb_refund_warning, hour=10, minute=55),
    ]

    max_jobs = 5
    # 480s dá folga pro funnel-sync (medido ~107s só de listagem SFTP recursiva
    # de um domínio médio, antes de ler/gravar os arquivos .html)
    job_timeout = 480
    retry_jobs = True
    max_tries = 2
