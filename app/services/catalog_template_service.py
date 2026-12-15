"""
Publica o template HTML do produto no catálogo de afiliados
(catalog.tigeroffers.com) quando ele chega pelo POST /offers-rt-ap -- roda em
background, depois do kit de VSL do psstock (vsl_template_auto.py).

  1. renderiza o kit no modo "catalogo" a partir da DTC do produto
  2. sobe {slug}-pv1.zip em catalog_templates_dir (SFTP, conta do ssh_host)
  3. confere que a URL pública responde com o ZIP
  4. insere a linha em product_html_templates (active + allow_catalog)

Só pra produto sem nenhum template no catálogo, e só se a oferta é liberada
pra afiliado (allow_aff_link). ZIP que já está no servidor nunca é
sobrescrito: se falta só a linha no banco (falha anterior no passo 3 ou 4),
registra o que já está lá.

Nunca levanta erro: as offers já foram criadas. Avisa no #monitor-sites
quando publica, quando falta algo no cadastro e quando falha; produto que já
tem template só vai pro log (o endpoint roda uma vez por funil/plataforma).
"""

import asyncio
import io
import posixpath
import re
import unicodedata
import zipfile

import httpx
import paramiko
from loguru import logger
from supabase import create_async_client

from app.config import Settings
from app.services.vsl_template_auto import _slack, fetch_product_urls, pick_dtc_url
from app.services.vsl_template_service import (
    DEFAULT_VTURB_EMBED,
    HTTP_HEADERS,
    VslTemplateError,
    VslTemplateService,
)

CODE = "pv1"
# Valor inicial do guia do catálogo; o afiliado troca junto com a VSL dele.
PITCH_SECONDS = 1111


class _FaltaCadastro(Exception):
    """Template não publicado porque falta algo no cadastro do produto."""


def slugify(produto: str) -> str:
    """'GoatHoneyRock' -> 'goathoneyrock' (minúsculas, só letras e números)."""
    ascii_ = unicodedata.normalize("NFKD", produto).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", ascii_.lower())


def build_zip(arquivos: dict[str, bytes]) -> bytes:
    """ZIP com index.html na raiz."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in sorted(arquivos):
            z.writestr(rel, arquivos[rel])
    return out.getvalue()


def upload_zip(settings: Settings, nome: str, conteudo: bytes) -> bool:
    """Sobe o ZIP; devolve False se já existia (mantido)."""
    destino = posixpath.join(settings.catalog_templates_dir, nome)
    tmp = f"{destino}.tmp"
    with paramiko.Transport((settings.ssh_host, settings.ssh_port)) as transport:
        transport.connect(username=settings.ssh_username, password=settings.ssh_password)
        sftp = paramiko.SFTPClient.from_transport(transport)
        if sftp is None:
            raise VslTemplateError("sessão SFTP do catálogo não abriu")
        try:
            sftp.stat(destino)
            return False
        except FileNotFoundError:
            pass
        # .tmp + rename: upload interrompido não deixa ZIP pela metade no ar.
        with sftp.open(tmp, "wb") as f:
            f.write(conteudo)
        sftp.rename(tmp, destino)
    return True


def check_public_url(url: str) -> None:
    r = httpx.get(url, headers=HTTP_HEADERS, timeout=30, follow_redirects=True)
    if r.status_code != 200 or not zipfile.is_zipfile(io.BytesIO(r.content)):
        raise VslTemplateError(f"{url} não devolveu o ZIP (HTTP {r.status_code})")


def _build_and_upload(settings: Settings, dtc_url: str, nome: str) -> tuple[bool, list[str]]:
    """Bloqueante (HTTP + Pillow + SFTP). Devolve (subiu agora?, avisos)."""
    dtc, modos = VslTemplateService(settings).build(
        dtc_url,
        nome=None,
        slogan=None,
        vturb_embed=DEFAULT_VTURB_EMBED,
        vturb_speed_script="",
        pitch_seconds=PITCH_SECONDS,
    )
    subiu = upload_zip(settings, nome, build_zip(modos["catalogo"]))
    check_public_url(f"{settings.catalog_templates_url.rstrip('/')}/{nome}")
    return subiu, dtc.warnings


async def _existing_templates(db, product_id: str) -> list[dict]:
    return (
        await db.table("product_html_templates")
        .select("code, url")
        .eq("product_id", product_id)
        .limit(1)
        .execute()
    ).data or []


async def _publish(settings: Settings, payload: dict) -> dict | None:
    """Publica o template; None se não é o caso (já tem, ou não é de afiliado)."""
    produto = payload["produto"]
    if not payload.get("allow_aff_link", True):
        logger.info(f"[catalogo] {produto}: oferta sem allow_aff_link, não publica")
        return None

    db = await create_async_client(settings.supabase_url, settings.supabase_key)
    products = (
        await db.table("products").select("id").ilike("name", produto).limit(1).execute()
    ).data
    if not products:
        raise _FaltaCadastro("produto não encontrado em products no dashboard")
    product_id = products[0]["id"]

    if existentes := await _existing_templates(db, product_id):
        logger.info(f"[catalogo] {produto}: já tem template ({existentes[0]['url']})")
        return None

    slug = slugify(produto)
    if not slug:
        raise _FaltaCadastro(f"nome {produto!r} não gera um nome de arquivo válido")
    dtc_url = pick_dtc_url(
        await fetch_product_urls(settings, produto) or [], payload["plataforma"]
    )
    if not dtc_url:
        raise _FaltaCadastro("produto sem URL de DTC em products_urls (type='dtc')")

    nome = f"{slug}-{CODE}.zip"
    subiu, warnings = await asyncio.to_thread(_build_and_upload, settings, dtc_url, nome)

    # Outro funil do mesmo produto pode ter registrado enquanto o ZIP subia.
    if await _existing_templates(db, product_id):
        logger.info(f"[catalogo] {produto}: template registrado por outra requisição")
        return None
    url = f"{settings.catalog_templates_url.rstrip('/')}/{nome}"
    await db.table("product_html_templates").insert(
        {
            "product_id": product_id,
            "code": CODE,
            "url": url,
            "status": "active",
            "allow_catalog": True,
        }
    ).execute()
    if not subiu:
        warnings = [*warnings, "O ZIP já estava no servidor e foi mantido; só a linha é nova."]
    return {"url": url, "dtc_url": dtc_url, "warnings": warnings}


async def publish_catalog_template_for_offer(settings: Settings, payload: dict) -> None:
    """Background task do /offers-rt-ap. Nunca levanta erro."""
    produto = payload["produto"]
    try:
        result = await _publish(settings, payload)
        if result is None:
            return
        logger.info(f"[catalogo] {produto}: template publicado -- {result['url']}")
        linhas = [
            f":white_check_mark: Template HTML publicado no catálogo — *{produto}*",
            f"ZIP: {result['url']}",
            f"DTC usada: {result['dtc_url']}",
            *(f":warning: {w}" for w in result["warnings"]),
        ]
    except _FaltaCadastro as e:
        logger.info(f"[catalogo] {produto}: não publicado -- {e}")
        linhas = [
            f":information_source: Template HTML do catálogo não criado — *{produto}*",
            f"Motivo: {e}.",
        ]
    except Exception as e:
        logger.error(f"[catalogo] {produto}: falha ao publicar template: {e}")
        linhas = [
            f":x: Falha ao publicar template HTML no catálogo — *{produto}*",
            f"Erro: {e}",
        ]

    try:
        await asyncio.to_thread(_slack, settings, "\n".join(linhas))
    except Exception as e:
        logger.error(f"[catalogo] falha ao avisar no Slack: {e}")
