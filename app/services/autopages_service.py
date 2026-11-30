"""
Popula as tabelas `products` e `checkout_links` do Supabase do AutoPages —
projeto Supabase separado do dashboard — a partir das offers criadas no
RedTrack.

`checkouts` é uma lista fixa/curada de plataformas (Buygoods, Digistore24,
CartPanda, ...) — este serviço só faz lookup nela, nunca cria uma linha
nova. `products` é find-or-create: busca por `name` (case-insensitive —
já não há mais inconsistência de espaçamento, só de maiúsculas/minúsculas)
e cai pra `code` se não achar por nome.
"""

from loguru import logger
from supabase import create_async_client

from app.config import Settings


# Nicho do dashboard (niches.name) -> nicho do AutoPages (niches.name), pros
# que têm nome diferente. Tirado dos produtos que existem nos dois (30/11).
# Os demais têm o mesmo nome nos dois lados (comparação sem espaço/caixa).
DASHBOARD_TO_AUTOPAGES_NICHE = {
    "articulação": "Articulações",
    "dente": "Dentes",
    "ed": "E.D",
    "intestino": "Gut",
    "neuropatia": "Dores",
    "pele": "Skin Care",
    "pressão arterial": "Pressão Alta",
    "próstata": "Prostata",
}


def _niche_key(name: str | None) -> str:
    return (name or "").strip().casefold()


def autopages_niche_name(dashboard_niche: str | None) -> str | None:
    key = _niche_key(dashboard_niche)
    if not key:
        return None
    return DASHBOARD_TO_AUTOPAGES_NICHE.get(key, dashboard_niche.strip())  # type: ignore[union-attr]


class AutoPagesError(Exception):
    """Erro esperado (config faltando, plataforma não cadastrada, etc)."""


class AutoPagesService:
    def __init__(self, settings: Settings):
        if not settings.autopages_supabase_url or not settings.autopages_supabase_service_role:
            raise AutoPagesError(
                "AUTOPAGES_SUPABASE_URL / AUTOPAGES_SUPABASE_SERVICE_ROLE "
                "não definidos no .env"
            )
        self.settings = settings
        self._client = None

    async def _get_client(self):
        if self._client is None:
            self._client = await create_async_client(
                self.settings.autopages_supabase_url,
                self.settings.autopages_supabase_service_role,
            )
        return self._client

    async def get_checkout(self, plataforma: str) -> dict:
        """Busca a plataforma em `checkouts` (case-insensitive). Não cria."""
        client = await self._get_client()
        response = (
            await client.table("checkouts")
            .select("id, name")
            .ilike("name", plataforma)
            .limit(1)
            .execute()
        )
        if not response.data:
            raise AutoPagesError(
                f"Plataforma '{plataforma}' não encontrada em `checkouts` do AutoPages."
            )
        return response.data[0]

    async def get_or_create_product(self, code: str, name: str) -> str:
        """
        Retorna products.id.

        Tenta por `name` primeiro (case-insensitive — os nomes ainda têm
        inconsistência de maiúsculas/minúsculas entre chamadas, mas o
        espaçamento já está sanado, então ilike exato resolve). Se não
        achar por nome, cai pra `code`. Só cria o produto se nenhum dos
        dois bater.
        """
        client = await self._get_client()

        response = (
            await client.table("products")
            .select("id")
            .ilike("name", name)
            .limit(1)
            .execute()
        )
        if response.data:
            return response.data[0]["id"]

        response = (
            await client.table("products")
            .select("id")
            .eq("code", code)
            .limit(1)
            .execute()
        )
        if response.data:
            return response.data[0]["id"]

        insert_response = (
            await client.table("products")
            .insert({"code": code, "name": name})
            .execute()
        )
        if not insert_response.data:
            raise AutoPagesError(f"Falha ao criar produto '{name}' ({code}) no AutoPages.")

        logger.info(f"[autopages] Produto criado: '{name}' ({code})")
        return insert_response.data[0]["id"]

    async def create_checkout_link(self, **fields) -> dict:
        client = await self._get_client()
        response = await client.table("checkout_links").insert(fields).execute()
        if not response.data:
            raise AutoPagesError("Falha ao criar checkout_link no AutoPages.")
        return response.data[0]

    async def update_checkout_link_url(self, redtrack_id: str, link: str) -> int:
        """Troca `link` (buylink cru) das linhas de checkout_links dessa offer.

        Devolve quantas linhas mudaram (0 = offer sem linha no AutoPages).
        """
        client = await self._get_client()
        response = (
            await client.table("checkout_links")
            .update({"link": link})
            .eq("redtrack_id", redtrack_id)
            .execute()
        )
        return len(response.data or [])

    async def resolve_niche_id(self, product_id: str, dashboard_niche: str | None) -> str | None:
        """
        niche_id do produto no AutoPages. Se o produto não tem nicho (produto
        novo criado pelo /offers-rt-ap nasce sem), traduz o nicho do dashboard
        pro do AutoPages e grava no produto. Sem correspondência, None.
        """
        client = await self._get_client()
        product = (
            await client.table("products").select("niche_id").eq("id", product_id).limit(1).execute()
        ).data
        if product and product[0].get("niche_id"):
            return product[0]["niche_id"]

        ap_name = autopages_niche_name(dashboard_niche)
        if not ap_name:
            return None
        niches = (await client.table("niches").select("id, name").execute()).data or []
        niche_id = next(
            (n["id"] for n in niches if _niche_key(n.get("name")) == _niche_key(ap_name)), None
        )
        if niche_id:
            await client.table("products").update({"niche_id": niche_id}).eq(
                "id", product_id
            ).execute()
            logger.info(f"[autopages] Nicho '{ap_name}' gravado no produto {product_id}")
        return niche_id

    async def register_sales_page(
        self, table: str, *, product_id: str, niche_id: str | None, code: str, url: str
    ) -> bool:
        """
        Grava a página (template novo) em `sales_pages` ou `sales_page_aff`,
        no mesmo formato das linhas feitas pelo front: dtc=false,
        two_bottles=true (o kit tem o card de 2 potes), embed_vsl/pitch_time
        vazios. Não duplica: se o produto já tem esse `code`, devolve False.
        """
        client = await self._get_client()
        existing = (
            await client.table(table)
            .select("id")
            .eq("product_id", product_id)
            .eq("code", code)
            .limit(1)
            .execute()
        ).data
        if existing:
            return False
        await client.table(table).insert(
            {
                "product_id": product_id,
                "niche_id": niche_id,
                "code": code,
                "url": url,
                "dtc": False,
                "two_bottles": True,
            }
        ).execute()
        logger.info(f"[autopages] {table}: {code} {url} gravado (produto {product_id})")
        return True

    async def find_sales_pages(
        self, name: str, code: str, table: str = "sales_pages"
    ) -> list[dict]:
        """
        Sales pages (`sales_pages`, ou `sales_page_aff` pras Aff Pages) de
        qualquer produto do AutoPages com esse `name` ou `code`
        (case-insensitive). Usado pra saber se o produto é novo: produto que
        já roda em alguma plataforma já tem sales page.
        """
        client = await self._get_client()
        products = (
            await client.table("products")
            .select("id")
            .or_(f'name.ilike."{name}",code.ilike."{code}"')
            .execute()
        ).data or []
        ids = [p["id"] for p in products if isinstance(p, dict)]
        if not ids:
            return []
        return (
            await client.table(table)
            .select("id, code, url")
            .in_("product_id", ids)
            .execute()
        ).data or []
