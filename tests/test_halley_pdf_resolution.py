from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any

from delibere_comunali.ingestion.level1_worker import (
    Level1Worker,
    _default_bytes_fetch,
    is_html_error_bytes,
)
from delibere_comunali.ingestion.territorial_store import TerritorialStore
from delibere_comunali.scraping.adapters.halley_adapter import HalleyAdapter
from delibere_comunali.scraping.models import AlboItem

DETAIL_URL = "https://www.halleyweb.com/c064103/mc/mc_p_dettaglio.php?id_pubbl=1"
INTERMEDIATE_URL = "https://www.halleyweb.com/c064103/mc/mc_attachment.php?id=77"
FINAL_URL = (
    "https://www.halleyweb.com/c064103/mc/" "mc_gridev_attachment.php?x=&id_doc=991"
)
PDF_BYTES = b"%PDF-1.4 fake binary content\n%%EOF"


def _detail_html() -> bytes:
    return b"""<!-- Halleyweb -->
<html><body>
<a href="#" onclick="window.open('mc_attachment.php?id=77')">Scarica</a>
</body></html>"""


def _intermediate_html() -> bytes:
    return b"""<?xml version="1.0"?>
<html><body>
<a href="mc_gridev_attachment.php?x=&id_doc=991"><img src="pdf.png"></a>
</body></html>"""


def _make_store(tmp_path: Path) -> TerritorialStore:
    store = TerritorialStore(tmp_path / "halley.db")
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO comuni "
            "(codice_istat, nome_comune, provincia, regione, is_active) "
            "VALUES ('064103', 'Sperone', 'AV', 'Campania', 1)"
        )
    store.upsert_atti_batch(
        [
            {
                "atto_uid": "halley-repro",
                "codice_istat": "064103",
                "nome_comune": "Sperone",
                "provincia": "AV",
                "regione": "Campania",
                "dettaglio_url": DETAIL_URL,
                "allegati": [],
                "triage_level": 1,
                "ingestion_status": "queued_l1",
            }
        ]
    )
    return store


def test_html_detection_handles_comments_and_xml() -> None:
    assert is_html_error_bytes(_detail_html())
    assert is_html_error_bytes(_intermediate_html())
    assert not is_html_error_bytes(PDF_BYTES)


def test_level1_resolves_nested_halley_pdf(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    responses = {
        DETAIL_URL: _detail_html(),
        INTERMEDIATE_URL: _intermediate_html(),
        FINAL_URL: PDF_BYTES,
    }
    requested: list[str] = []

    async def fake_fetch(url: str) -> bytes:
        requested.append(url)
        return responses[url]

    worker = Level1Worker(
        store=store,
        fetcher=fake_fetch,
        text_extractor=lambda payload: (
            "Testo nativo sufficiente per considerare il documento valido " * 3
        ),
    )

    result = asyncio.run(worker.process_queue(limit=5))

    assert requested == [DETAIL_URL, INTERMEDIATE_URL, FINAL_URL]
    assert result.parsed_l1 == 1
    assert result.failed == 0
    assert result.skipped_low_prio_scan == 0
    extracted = store.get_extracted_atti(provincia="AV")
    assert len(extracted) == 1
    assert extracted[0]["pdf_sha256"] == hashlib.sha256(PDF_BYTES).hexdigest()
    assert extracted[0]["text_source"] == "native_pdf"


def test_level1_skips_already_visited_html_links(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    cyclic_html = f"""<!-- Halleyweb -->
<html><body>
<a href="{DETAIL_URL}">Scarica</a>
<a href="{INTERMEDIATE_URL}">Scarica</a>
</body></html>""".encode()
    responses = {DETAIL_URL: cyclic_html, INTERMEDIATE_URL: PDF_BYTES}
    requested: list[str] = []

    async def fake_fetch(url: str) -> bytes:
        requested.append(url)
        return responses[url]

    worker = Level1Worker(store=store, fetcher=fake_fetch)

    payload = asyncio.run(worker._resolve_pdf_bytes(DETAIL_URL))

    assert payload == PDF_BYTES
    assert requested == [DETAIL_URL, INTERMEDIATE_URL]


class _AsyncResponse:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    async def __aenter__(self) -> _AsyncResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def read(self) -> bytes:
        return self.payload


class _FakeAioSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, headers: dict[str, str]) -> _AsyncResponse:
        self.calls.append((url, headers))
        return _AsyncResponse(PDF_BYTES)


def test_default_fetch_sends_detail_referer() -> None:
    session = _FakeAioSession()

    payload = asyncio.run(
        _default_bytes_fetch(
            DETAIL_URL,
            session=session,
            referer=DETAIL_URL,
        )
    )

    assert payload == PDF_BYTES
    assert session.calls[0][1]["Referer"] == DETAIL_URL


class _FakeRequestsResponse:
    def __init__(self, url: str, payload: bytes) -> None:
        self.url = url
        self.content = payload
        self.text = payload.decode("utf-8", errors="replace")
        self.ok = True
        self.headers: dict[str, str] = {}


class _FakeRequestsSession:
    def __init__(self, responses: dict[str, _FakeRequestsResponse]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    def get(
        self,
        url: str,
        timeout: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> _FakeRequestsResponse:
        self.calls.append({"url": url, "headers": headers or {}})
        return self.responses[url]


def test_halley_adapter_uses_shared_resolver_and_referer(tmp_path: Path) -> None:
    session = _FakeRequestsSession(
        {
            DETAIL_URL: _FakeRequestsResponse(DETAIL_URL, _detail_html()),
            INTERMEDIATE_URL: _FakeRequestsResponse(
                INTERMEDIATE_URL,
                _intermediate_html(),
            ),
            FINAL_URL: _FakeRequestsResponse(FINAL_URL, PDF_BYTES),
        }
    )
    adapter = HalleyAdapter()
    adapter._http_session = session
    adapter._playwright_disabled = True
    item = AlboItem(
        page_url=DETAIL_URL,
        titolo="Atto Halley",
        numero=None,
        data_pubblicazione=None,
        tipologia=None,
        ufficio=None,
        oggetto=None,
        dettaglio_url=DETAIL_URL,
    )

    updated, files = asyncio.run(
        adapter.scrape_details_and_download(item, str(tmp_path))
    )

    assert updated.allegati == [INTERMEDIATE_URL]
    assert len(files) == 1
    assert Path(files[0]).read_bytes() == PDF_BYTES
    assert [call["url"] for call in session.calls] == [
        DETAIL_URL,
        INTERMEDIATE_URL,
        FINAL_URL,
    ]
    assert session.calls[1]["headers"]["Referer"] == DETAIL_URL
    assert session.calls[2]["headers"]["Referer"] == INTERMEDIATE_URL
