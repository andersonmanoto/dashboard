"""Fonte de afiliados (segundo momento) — DESLIGADA.

Ainda não há contrato do outro banco (colunas, nomes, chave). Não inventar
mapeamento. Quando existir, implementar um adaptador com as duas leituras
abaixo, devolvendo o formato do portal, e só então chamá-lo no ciclo.

Contrato mínimo da origem: id estável da pessoa e da afiliação, e-mail da
pessoa, aff_id por produto e rede, sinal de ativo e updated_at que avance em
cadastro, edição e inativação. affiliate_groups/affiliates do affiliateDash
NÃO são essa origem.

- portal.affiliates: id, name, emails (text, um e-mail com @), active,
  source_updated_at, synced_at, deleted_at. Nunca profile_id.
- portal.affiliations: id, product_id, network_id, affiliate_id, aff_id,
  active, source_updated_at, synced_at, deleted_at. Produto e rede precisam
  existir no catálogo; unique viva em (product_id, network_id, affiliate_id).

O adaptador não reescreve product_access/asset_access: esses e-mails vêm do
catálogo, e o ciclo só preenche affiliate_id quando o e-mail aparece em
portal.affiliates.
"""

from __future__ import annotations

import logging
from typing import Iterable, Protocol

log = logging.getLogger(__name__)

SOURCE_AFFILIATES = "affiliates"


class AffiliateSource(Protocol):
    def read_affiliates(self) -> Iterable[dict]: ...

    def read_affiliations(self) -> Iterable[dict]: ...


def build_affiliate_source(url: str | None) -> AffiliateSource | None:
    if not url:
        return None
    log.warning(
        "AFFILIATE_SOURCE_DATABASE_URL definido, mas não há adaptador de "
        "afiliados implementado; a fonte continua desligada"
    )
    return None
