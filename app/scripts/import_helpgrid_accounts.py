"""
Carrega as contas da HelpGrid (1 por produto) a partir do CSV que a HelpGrid
manda (colunas: Offer Name, Abandoned cart link, Secret key), depois da
migration 20261208_create_helpgrid_accounts_lead_queue.sql.

Casa "Offer Name" com products.name (sem diferenciar maiúsculas); nomes que
não batem vão em NAME_OVERRIDES. Grava pela RPC create_helpgrid_account, que
põe a secret no Vault (a secret nunca vai pro git). Rodar de novo atualiza
URL/nome/secret da mesma conta (chave: o "?a=" da URL).

Sem --apply só mostra o que faria:

    PYTHONPATH=. python3 app/scripts/import_helpgrid_accounts.py /caminho/produto_url.csv
    PYTHONPATH=. python3 app/scripts/import_helpgrid_accounts.py /caminho/produto_url.csv --apply
"""

import argparse
import csv
from urllib.parse import parse_qs, urlparse

from loguru import logger
from supabase import create_client

from app.config import get_settings

# Offer Name da HelpGrid -> products.name, quando diferem
NAME_OVERRIDES = {
    "bullsoda": "BullSodaRise",
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("csv_path")
    parser.add_argument("--apply", action="store_true", help="grava (sem isso é dry-run)")
    args = parser.parse_args()

    settings = get_settings()
    db = create_client(settings.supabase_url, settings.supabase_key)
    products = db.table("products").select("id, name").execute().data or []
    by_name: dict[str, list[dict]] = {}
    for p in products:
        by_name.setdefault((p["name"] or "").strip().lower(), []).append(p)

    ok = skipped = 0
    with open(args.csv_path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            offer = (row.get("Offer Name") or "").strip()
            url = (row.get("Abandoned cart link") or "").strip()
            secret = (row.get("Secret key") or "").strip()
            code = (parse_qs(urlparse(url).query).get("a") or [""])[0].strip()
            if not offer or not url or not code:
                logger.warning(f"Linha incompleta, pulando: {offer!r} {url!r}")
                skipped += 1
                continue

            name = NAME_OVERRIDES.get(offer.lower(), offer).lower()
            matches = by_name.get(name, [])
            if len(matches) != 1:
                logger.warning(
                    f"{offer} (a={code}): {len(matches)} produto(s) com esse nome, "
                    "pulando (ajuste NAME_OVERRIDES)"
                )
                skipped += 1
                continue

            product = matches[0]
            logger.info(
                f"{offer} (a={code}) -> {product['name']} {product['id']}"
                f" | secret={'sim' if secret else 'NÃO'}"
            )
            if args.apply:
                db.rpc(
                    "create_helpgrid_account",
                    {
                        "p_name": offer,
                        "p_account_code": code,
                        "p_product_id": product["id"],
                        "p_abandon_url": url,
                        "p_secret": secret,
                    },
                ).execute()
            ok += 1

    logger.info(
        f"{ok} conta(s) {'gravada(s)' if args.apply else 'a gravar (dry-run)'}, "
        f"{skipped} pulada(s)."
    )


if __name__ == "__main__":
    main()
