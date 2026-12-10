"""JVZIPN da JVZoo: assinatura (cverify). Sem imports do app (o router, o
worker e o EventProcessor importam por caminhos diferentes)."""

import hashlib


def cverify(payload: dict, secret_key: str) -> str:
    """
    Calcula o cverify do JVZIPN (SHA-1, primeiros 8 caracteres em maiúsculo).

    - v1 (tem `ctransreceipt` -- formato do Affiliate IPN): valores de TODOS
      os campos exceto `cverify`, em ordem alfabética do nome, cada um
      seguido de "|", + secret.
    - v2: "paykey|customer_email|product_name|transaction_type|date|" + secret.

    Os campos entram exatamente como vieram no POST (sem reformatar a data).
    """
    if "ctransreceipt" in payload:
        fields = sorted(k for k in payload if k != "cverify")
    else:
        fields = (
            "paykey",
            "customer_email",
            "product_name",
            "transaction_type",
            "date",
        )
    raw = "".join(f"{payload.get(f, '')}|" for f in fields) + secret_key
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8].upper()
