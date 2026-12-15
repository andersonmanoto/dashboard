import asyncio
import io
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import catalog_template_service as cat
from app.services.vsl_template_service import DEFAULT_VTURB_EMBED, parse_dtc, render_kit

DTC = Path(__file__).parent / "fixtures" / "vsl_kit" / "titanhoney" / "dtc.html"
URL = "https://catalog.test/t/titanhoney-pv1.zip"


def _render(modo="catalogo"):
    return render_kit(
        parse_dtc(DTC.read_text(encoding="utf-8"), "https://titanhoney.com/dtc/"),
        modo=modo,
        vturb_embed=DEFAULT_VTURB_EMBED,
        vturb_speed_script="",
        pitch_seconds=cat.PITCH_SECONDS,
    )


def test_html_segue_o_guia_do_catalogo():
    html = _render()["index.html"].decode()
    assert re.findall(r"<style>.*?</style>", html) == [
        "<style>.esconder{display:none!important;}</style>"
    ]
    for proibido in ("googleapis", "gstatic", "psstock", "{{", "{%", "[[", "[%"):
        assert proibido not in html
    assert html.count('id="vsl-mount"') == 1
    assert html.count('<template id="edit-vsl">') == 1
    assert "window.VSL_PITCH_SECONDS = 1111;" in html
    assert "Number(window.VSL_PITCH_SECONDS)" in html
    for pote in ("2b", "3b", "6b"):
        assert html.count(f'<a href="#/" data-checkout="{pote}">') == 2  # desktop + mobile
    # motor -> BuyGoods -> fim do head; parâmetros da URL é o último script
    assert html.index("applyCheckoutLinks();") < html.index("tracking.buygoods.com")
    assert html.index("tracking.buygoods.com") < html.index("</head>")
    assert "searchParams" in html[html.rindex("<script>") :]


def test_slug():
    assert cat.slugify("GoatHoneyRock") == "goathoneyrock"
    assert cat.slugify("Pão & Mel 2") == "paomel2"


def test_zip_tem_index_na_raiz():
    with zipfile.ZipFile(io.BytesIO(cat.build_zip(_render()))) as z:
        assert z.namelist() == [
            "assets/css/main.css",
            "assets/css/pricing-cards.css",
            "index.html",
        ]


class _Query:
    def __init__(self, db, table):
        self.db, self.table, self.row = db, table, None

    def insert(self, row):
        self.row = row
        return self

    def __getattr__(self, _):
        return lambda *a, **k: self

    async def execute(self):
        if self.row is not None:
            self.db.inseridos.append((self.table, self.row))
            return SimpleNamespace(data=[self.row])
        return SimpleNamespace(data=self.db.dados.get(self.table, []))


def _run(monkeypatch, *, templates=(), products=({"id": "p1"},), dtc=True, upload=None, **extra):
    db = SimpleNamespace(
        dados={"products": list(products), "product_html_templates": list(templates)},
        inseridos=[],
    )
    db.table = lambda t: _Query(db, t)
    enviados, uploads = [], []

    async def _client(*a):
        return db

    async def _urls(s, p):
        return [{"type": "dtc", "url": "https://titanhoney.com/dtc/"}] if dtc else []

    def _upload(s, dtc_url, nome):
        uploads.append(nome)
        if isinstance(upload, Exception):
            raise upload
        return (True if upload is None else upload), []

    monkeypatch.setattr(cat, "create_async_client", _client)
    monkeypatch.setattr(cat, "fetch_product_urls", _urls)
    monkeypatch.setattr(cat, "_build_and_upload", _upload)
    monkeypatch.setattr(cat, "_slack", lambda s, t: enviados.append(t))
    settings = SimpleNamespace(
        supabase_url="", supabase_key="", catalog_templates_url="https://catalog.test/t"
    )
    payload = {"produto": "TitanHoney", "plataforma": "Buygoods", **extra}
    asyncio.run(cat.publish_catalog_template_for_offer(settings, payload))
    return db.inseridos, uploads, enviados


def test_publica_e_registra(monkeypatch):
    inseridos, uploads, enviados = _run(monkeypatch)
    assert uploads == ["titanhoney-pv1.zip"]
    assert inseridos == [
        (
            "product_html_templates",
            {"product_id": "p1", "code": "pv1", "url": URL, "status": "active",
             "allow_catalog": True},
        )
    ]
    assert URL in enviados[0]


def test_zip_que_ja_estava_no_servidor_so_registra(monkeypatch):
    inseridos, _, enviados = _run(monkeypatch, upload=False)
    assert len(inseridos) == 1
    assert "já estava no servidor" in enviados[0]


@pytest.mark.parametrize(
    "kw", [{"templates": [{"code": "pv3", "url": "x"}]}, {"allow_aff_link": False}]
)
def test_nao_publica_e_nao_avisa(monkeypatch, kw):
    assert _run(monkeypatch, **kw) == ([], [], [])


@pytest.mark.parametrize("kw", [{"dtc": False}, {"products": ()}])
def test_falta_cadastro_avisa(monkeypatch, kw):
    inseridos, uploads, enviados = _run(monkeypatch, **kw)
    assert (inseridos, uploads) == ([], [])
    assert "não criado" in enviados[0]


def test_falha_no_upload_nao_registra_nem_levanta(monkeypatch):
    inseridos, _, enviados = _run(monkeypatch, upload=RuntimeError("SFTP caiu"))
    assert inseridos == []
    assert "SFTP caiu" in enviados[0]
