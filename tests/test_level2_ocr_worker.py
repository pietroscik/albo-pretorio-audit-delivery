"""
Unit tests for Level 2 targeted OCR worker (`Level2OCRWorker`, `select_target_page_indices`)
and Control Room v2 Territorial Observatory wiring.
"""

import asyncio
from pathlib import Path

from delibere_comunali.ingestion import (
    Level2OCRWorker,
    TerritorialStore,
    select_target_page_indices,
)
from delibere_comunali.rag.territorial_rag import TerritorialHybridRAG


def test_select_target_page_indices_picks_head_and_tail_pages():
    assert select_target_page_indices(0, max_pages=4) == []
    assert select_target_page_indices(3, max_pages=4) == [0, 1, 2]
    assert select_target_page_indices(4, max_pages=4) == [0, 1, 2, 3]
    # 20-page PDF with max_pages=4 -> first 2 (0, 1) + last 2 (18, 19)
    assert select_target_page_indices(20, max_pages=4) == [0, 1, 18, 19]
    # Odd max_pages=3 on 10 pages -> first 2 (0, 1) + last 1 (9)
    assert select_target_page_indices(10, max_pages=3) == [0, 1, 9]


def test_level2_ocr_worker_extracts_entities_dedups_and_indexes_fts5(tmp_path: Path):
    store = TerritorialStore(tmp_path / "territorial.db")
    csv_file = tmp_path / "comuni.csv"
    csv_file.write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "064007,Avella,AV,Campania,A508,,https://avella.example.it/albo,halley_adapter,1,\n"
        "064008,Baiano,AV,Campania,A580,,https://baiano.example.it/albo,halley_adapter,1,\n",
        encoding="utf-8",
    )
    store.upsert_comuni_from_csv(csv_file)

    store.upsert_atti_batch(
        [
            {
                "atto_uid": "l2_ok_1",
                "codice_istat": "064007",
                "nome_comune": "Avella",
                "provincia": "AV",
                "regione": "Campania",
                "numero_atto": "101",
                "data_pubblicazione": "2026-12-16",
                "tipologia": "Determinazione",
                "oggetto": "Somma urgenza lavori idrici",
                "allegati": ["https://avella.example.it/pdf/l2_1.pdf"],
                "triage_level": 2,
                "triage_score": 90,
                "ingestion_status": "queued_l2_ocr",
            },
            {
                "atto_uid": "l2_dup_2",
                "codice_istat": "064008",
                "nome_comune": "Baiano",
                "provincia": "AV",
                "regione": "Campania",
                "numero_atto": "102",
                "data_pubblicazione": "2026-12-16",
                "tipologia": "Determinazione",
                "oggetto": "Copia identica allegato scansionato",
                "allegati": ["https://baiano.example.it/pdf/l2_dup.pdf"],
                "triage_level": 2,
                "triage_score": 85,
                "ingestion_status": "queued_l2_ocr",
            },
            {
                "atto_uid": "l2_empty_3",
                "codice_istat": "064007",
                "nome_comune": "Avella",
                "provincia": "AV",
                "regione": "Campania",
                "numero_atto": "103",
                "data_pubblicazione": "2026-12-16",
                "tipologia": "Determinazione",
                "oggetto": "Scansione illeggibile",
                "allegati": ["https://avella.example.it/pdf/blank.pdf"],
                "triage_level": 2,
                "triage_score": 70,
                "ingestion_status": "queued_l2_ocr",
            },
        ]
    )

    good_scan = b"%PDF-1.4 GOOD-SCAN"
    blank_scan = b"%PDF-1.4 BLANK-SCAN"

    async def mock_fetcher(url: str) -> bytes:
        if url.endswith("/l2_1.pdf") or url.endswith("/l2_dup.pdf"):
            return good_scan
        return blank_scan

    ocr_calls = []

    def mock_ocr(pdf_bytes: bytes, dpi: int, max_pages: int) -> str:
        ocr_calls.append((dpi, max_pages))
        if pdf_bytes == good_scan:
            return (
                "COMUNE DI AVELLA\nDETERMINA\n"
                "Affidamento in somma urgenza alla Ditta Alfa Costruzioni S.R.L. "
                "P.IVA 02275820641 per € 32.500,00 CIG B9A8B7C6D5 IBAN IT60X0542811101000000123456."
            )
        return ""

    worker = Level2OCRWorker(
        store=store,
        max_concurrency=1,
        delay_per_domain=0.0,
        dpi=180,
        max_pages=4,
        index_fts=True,
        fetcher=mock_fetcher,
        ocr_extractor=mock_ocr,
    )
    res = asyncio.run(worker.process_queue(provincia="AV", limit=10))
    assert res.processed == 3
    assert res.parsed_l2 == 2
    assert res.dedup_hits == 1
    assert res.empty_ocr == 1
    assert res.failed == 0
    assert res.fts_chunks_indexed >= 1
    # Dedup avoided running OCR a second time on l2_dup_2!
    assert len(ocr_calls) == 2
    assert ocr_calls[0] == (180, 4)

    extracted = store.get_extracted_atti(provincia="AV")
    assert len(extracted) == 2
    assert extracted[0]["text_source"] == "ocr_targeted"
    assert extracted[0]["piva"] == "02275820641"
    assert extracted[0]["cig"] == "B9A8B7C6D5"

    # Auto-indexed into FTS5 -> immediately searchable by exact CIG/P.IVA!
    rag = TerritorialHybridRAG(store=store)
    hits = rag.search("B9A8B7C6D5 02275820641", provincia="AV", limit=5)
    assert len(hits) >= 1
    assert hits[0]["atto_uid"] == "l2_ok_1"


def test_control_room_wires_territorial_observatory_v2():
    repo_root = Path(__file__).resolve().parent.parent
    text = (repo_root / "src/delibere_comunali/cli/app_control_room.py").read_text(
        encoding="utf-8"
    )
    assert "🌍 Osservatorio Territoriale (v2)" in text
    assert "run_territorial_audit" in text
    assert "TerritorialHybridRAG" in text
