"""Regras puras do catálogo (sem banco), para teste unitário."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from typing import Any, Iterable

log = logging.getLogger(__name__)

FRONT_URL_TYPES = {"dtc", "tsl", "vsl"}
ASSET_DESTINATIONS = {"all", "affiliate"}
CHECKOUT_TICKETS = {"high", "low"}
ALL_AFFILIATES_EMAIL = "*"


def lower(value: Any) -> str:
    return str(value or "").strip().lower()


# --- products -------------------------------------------------------------


def product_active(allow_catalog: bool | None, exclusive: bool | None) -> bool:
    return bool(allow_catalog) or bool(exclusive)


def product_destination(exclusive: bool | None) -> str:
    return "affiliate" if exclusive else "all"


# --- e-mails ----------------------------------------------------------------


def normalize_email(raw: Any) -> str | None:
    """E-mail em minúsculas e sem espaços; None se vazio ou sem '@'."""
    if not isinstance(raw, str):
        return None
    email = raw.strip().lower()
    if not email or "@" not in email:
        return None
    return email


def mask_email(email: str) -> str:
    """'vip@x.com' -> 'v***@x.com': dá para achar o cadastro sem expor a lista."""
    if email == ALL_AFFILIATES_EMAIL or "@" not in email:
        return email
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


def parse_email_list(value: Any) -> tuple[list[str], int]:
    """Lista de e-mails válidos (sem repetição, na ordem) e quantos foram ignorados.

    Aceita o que a origem guarda: array json/text[], string json ou None.
    """
    if value is None:
        return [], 0
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return [], 0
        try:
            value = json.loads(text)
        except ValueError:
            value = [part for part in text.replace(";", ",").split(",")]
        if isinstance(value, str):
            value = [value]
    if not isinstance(value, (list, tuple)):
        return [], 1

    seen: dict[str, None] = {}
    ignored = 0
    for item in value:
        email = normalize_email(item)
        if email is None:
            ignored += 1
        else:
            seen.setdefault(email, None)
    return list(seen), ignored


# --- elegibilidade ----------------------------------------------------------


def front_url_eligible(row: dict) -> bool:
    return lower(row.get("type")) in FRONT_URL_TYPES and bool(
        str(row.get("url") or "").strip()
    )


def asset_eligible(row: dict) -> bool:
    return lower(row.get("destination")) in ASSET_DESTINATIONS


# --- checkouts --------------------------------------------------------------


def checkout_is_candidate(row: dict) -> bool:
    return (
        lower(row.get("funnel_stage")) == "purchase"
        and row.get("allow_aff_link") is True
        and lower(row.get("status")) == "active"
        and row.get("product_id") is not None
        and row.get("network_id") is not None
        and lower(row.get("ticket")) in CHECKOUT_TICKETS
        and (row.get("funnel_number") or 0) > 0
    )


def pick_checkout_winners(rows: Iterable[dict]) -> list[dict]:
    """Linhas do funil vencedor de cada (produto, rede, ticket).

    O vencedor é o maior funnel_number entre os candidatos daquele ticket;
    high e low não competem. Do funil vencedor entram todas as linhas
    (quantidades e idiomas).
    """
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for row in rows:
        if checkout_is_candidate(row):
            key = (row["product_id"], row["network_id"], lower(row["ticket"]))
            groups[key].append(row)

    winners: list[dict] = []
    for members in groups.values():
        top = max(r["funnel_number"] for r in members)
        winners.extend(r for r in members if r["funnel_number"] == top)
    return winners


# --- afiliado por e-mail ------------------------------------------------------


class AffiliateResolver:
    """Casa e-mail -> portal.affiliates.id, uma vez por ciclo.

    Dois afiliados vivos com o mesmo e-mail: escolhe o menor id (regra
    provisória, aguardando definição do Douglas), registra o conflito uma
    única vez no ciclo e reusa a mesma escolha nas buscas seguintes.
    """

    def __init__(self, affiliates: Iterable[tuple[Any, Any]]):
        by_email: dict[str, set] = defaultdict(set)
        for affiliate_id, emails in affiliates:
            # portal.affiliates.emails é text com UM e-mail (CHECK usa
            # array[emails]); iterar a string direto dava letra por letra e
            # nenhum e-mail casava. Lista continua aceita.
            if isinstance(emails, str):
                emails = [emails]
            for raw in emails or []:
                email = normalize_email(raw)
                if email:
                    by_email[email].add(affiliate_id)
        self._by_email = by_email
        self._chosen: dict[str, Any] = {}
        self.conflicts = 0
        self._pending: list[dict] = []

    def resolve(self, email: str) -> Any | None:
        if email == ALL_AFFILIATES_EMAIL:
            return None
        if email in self._chosen:
            return self._chosen[email]
        ids = self._by_email.get(email)
        if not ids:
            chosen = None
        elif len(ids) == 1:
            chosen = next(iter(ids))
        else:
            ordered = sorted(ids, key=str)
            chosen = ordered[0]
            self.conflicts += 1
            self._pending.append(
                {
                    "email": mask_email(email),
                    "affiliate_ids": [str(i) for i in ordered],
                    "chosen": str(chosen),
                }
            )
            # Sem o e-mail no log: só os ids envolvidos.
            log.warning(
                "conflito de e-mail em portal.affiliates: %d afiliados (%s); usando %s",
                len(ordered),
                ", ".join(str(i) for i in ordered),
                chosen,
            )
        self._chosen[email] = chosen
        return chosen

    def drain_conflicts(self) -> list[dict]:
        """Conflitos achados desde a última chamada (para o log do ciclo)."""
        out, self._pending = self._pending, []
        return out
