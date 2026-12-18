"""
Unit tests for `document_classifier_v2` and Level1Worker HTML-stub guard:
- Content-aware doc_type & key_doc_category classification
- Clean Oggetto extraction (OGGETTO:, Descrizione Impegno:, SUA/TED)
- ISO date extraction (text header & filename _DDMMYYYY_)
- Level1Worker rejects OpenWeb HTML error pages instead of escalating to OCR L2
"""

import asyncio
from pathlib import Path

from delibere_comunali.ingestion import (
    Level1Worker,
    TerritorialStore,
    classify_document_v2,
    is_html_error_bytes,
)


def test_classify_visto_contabile_extracts_descrizione_impegno_and_date():
    txt = (
        "(Provincia di Avellino) VISTO DI REGOLARITÀ CONTABILE "
        "Descrizione Impegno: AGGIO SU RISCOSSIONE TRIBUTI AFFIDATI ALLA SOGERT "
        "CIG: 9318326DDD Importo € 2.069,18"
    )
    res = classify_document_v2(txt, filename="atto_04_29042026_5562_VistoContabile_1.txt")
    assert res.doc_type == "Visto Contabile"
    assert res.is_key_document is True
    assert "AGGIO SU RISCOSSIONE TRIBUTI" in res.extracted_oggetto
    assert res.extracted_date == "2026-04-29"


def test_classify_sua_ted_and_noise_documents():
    sua = classify_document_v2(
        "PROVINCIA DI AVELLINO STAZIONE UNICA APPALTANTE PROCEDURA APERTA per l'affidamento di servizio rifiuti",
        filename="atto_0029342_03062026_5704_att_234873.txt",
    )
    assert sua.doc_type == "Bando / Gara"
    assert sua.key_doc_category == "APPALTI_E_AFFIDAMENTI"
    assert sua.is_key_document is True
    assert sua.extracted_date == "2026-06-03"

    mat = classify_document_v2(
        "PUBBLICAZIONE DI MATRIMONIO N. 4 che tra loro intendono contrarre S P O S O",
        filename="Altro_03_25032026_allegato_1.txt",
    )
    assert mat.doc_type == "Stato Civile / Matrimonio"
    assert mat.key_doc_category == "AMMINISTRATIVO_MINORE"
    assert mat.is_key_document is False

    cert = classify_document_v2(
        "CERTIFICATO DI PUBBLICAZIONE si certifica che questa deliberazione...",
        filename="atto_05_07052026_5605_AttestazionePubblicazione_1.txt",
    )
    assert cert.doc_type == "Attestazione Pubblicazione"
    assert cert.is_key_document is False

    bil = classify_document_v2(
        "RELAZIONE SULLA SALVAGUARDIA DEGLI EQUILIBRI DI BILANCIO 2026",
        filename="atto_267_08072026_5860_relazione_sulla_salvaguardia_3.txt",
    )
    assert bil.doc_type == "Bilancio / Contabilità"
    assert bil.key_doc_category == "BILANCIO_E_PROGRAMMAZIONE"
    assert bil.is_key_document is False


def test_level1_worker_rejects_openweb_html_stub_without_ocr_escalation(tmp_path: Path):
    html_stub = b'<!DOCTYPE html><html><script>var openweb_csrf = "abc";</script>Si devono abilitare i JavaScript</html>'
    assert is_html_error_bytes(html_stub) is True
    assert is_html_error_bytes(b"%PDF-1.4 binary content") is False

    store = TerritorialStore(tmp_path / "l1_guard.db")
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO comuni (codice_istat, nome_comune, provincia, regione, is_active) VALUES ('064007', 'Avella', 'AV', 'Campania', 1)"
        )
    store.upsert_atti_batch(
        [
            {
                "atto_uid": "uid_html_stub",
                "codice_istat": "064007",
                "nome_comune": "Avella",
                "provincia": "AV",
                "regione": "Campania",
                "tipologia": "Determinazione",
                "oggetto": "Affidamento diretto lavori",
                "dettaglio_url": "https://servizi.comune.avella.av.it/doc.pdf",
                "allegati": ["https://servizi.comune.avella.av.it/doc.pdf"],
                "triage_level": 2,
                "triage_score": 80,
                "ingestion_status": "queued_l1",
            }
        ]
    )

    async def fake_fetch(_url: str) -> bytes:
        return html_stub

    worker = Level1Worker(store=store, fetcher=fake_fetch, delay_per_domain=0.0)
    res = asyncio.run(worker.process_queue(provincia="AV", limit=5))
    assert res.failed == 1
    assert res.escalated_l2_ocr == 0
    with store._connect() as conn:
        status = conn.execute(
            "SELECT ingestion_status FROM atti_metadati WHERE atto_uid = 'uid_html_stub'"
        ).fetchone()[0]
    assert status == "invalid_html_stub"


def test_liquidazione_citing_regolamento_and_descrizione_creditore():
    from delibere_comunali.ingestion import extract_structured_entities_fast

    txt = (
        "COPIA DI DETERMINAZIONE DEL RESPONSABILE\n"
        "OGGETTO: CONFERIMENTO STRAORDINARIO RIFIUTI SOLIDI URBANI\n"
        "Visto il Regolamento comunale di contabilità e lo Statuto comunale;\n"
        "Descrizione Creditore\r\nIRPINIAMBIENTE S.P.A.\r\n"
        "Codice Fiscale: 02626510644 - P.Iva: 02626510644\n"
        "Importo € 40.000,00"
    )
    res = classify_document_v2(
        txt,
        filename="Determinazione_04_20042026_7546_DeterminadiLiquidazione_Copia_200_2026_1.txt",
    )
    assert res.doc_type == "Liquidazione"
    assert res.is_key_document is True

    ent = extract_structured_entities_fast(txt, doc_type=res.doc_type)
    assert ent["beneficiario_norm"] == "IRPINIAMBIENTE"
    assert ent["piva"] == "02626510644"
    assert ent["importo_max"] == 40000.0

