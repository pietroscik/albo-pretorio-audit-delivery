"""
Unit tests for v2 Territorial Ingestion (Milestone 1):
- Regulator Triage Engine (`L0_SKIP`, `L1_NATIVE`, `L2_PRIORITY`)
- Unified Territorial Store (SQLite WAL, CSV import, idempotent delta upsert, territorial KPIs)
- Level 0 Async Multi-Municipality Harvester + PerDomainRateLimiter
"""

import asyncio
import time
from pathlib import Path

from delibere_comunali.ingestion import (
    ComuneTarget,
    Level0Harvester,
    PerDomainRateLimiter,
    TerritorialStore,
    TriageLevel,
    triage_atto,
)


def test_triage_skips_non_relevant_municipal_acts():
    d1 = triage_atto("Avviso", "Pubblicazione di matrimonio Rossi - Bianchi")
    assert d1.level == TriageLevel.L0_SKIP
    assert d1.ingestion_status == "skipped"

    d2 = triage_atto("Avviso", "Revisione semestrale liste elettorali AIRE")
    assert d2.level == TriageLevel.L0_SKIP

    d3 = triage_atto("Disposizione", "Turni di reperibilità mese di febbraio")
    assert d3.level == TriageLevel.L0_SKIP


def test_triage_routes_spending_and_high_risk_acts():
    l1 = triage_atto(
        "Determinazione Dirigenziale",
        "Liquidazione fattura n. 12 per fornitura materiale di cancelleria",
    )
    assert l1.level == TriageLevel.L1_NATIVE
    assert l1.ingestion_status == "queued_l1"

    l2 = triage_atto(
        "Determinazione",
        "Affidamento diretto in somma urgenza lavori manutenzione CIG Z123456789",
    )
    assert l2.level == TriageLevel.L2_PRIORITY
    assert l2.ingestion_status == "queued_l2"
    assert l2.score >= 60
    assert "affidamento_diretto" in l2.reasons
    assert "somma_urgenza" in l2.reasons


def test_territorial_store_csv_import_and_idempotent_delta(tmp_path: Path):
    csv_file = tmp_path / "comuni.csv"
    csv_file.write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "064007,Avella,AV,Campania,A508,,https://avella.example.it/albo,halley_adapter,1,\n"
        "064008,Baiano,AV,Campania,A580,,https://baiano.example.it/albo,halley_adapter,1,\n"
        "064009,ComuneSenzaUrl,AV,Campania,A999,,,generic_adapter,1,\n",
        encoding="utf-8",
    )

    store = TerritorialStore(tmp_path / "territorial.db")
    loaded = store.upsert_comuni_from_csv(csv_file)
    assert loaded == 3

    targets = store.get_comuni_targets(provincia="AV", only_with_url=True)
    assert len(targets) == 2

    records = [
        {
            "codice_istat": "064007",
            "nome_comune": "Avella",
            "provincia": "AV",
            "regione": "Campania",
            "numero_atto": "10",
            "data_pubblicazione": "2026-12-15",
            "tipologia": "Determinazione",
            "oggetto": "Affidamento diretto lavori stradali",
            "dettaglio_url": "https://avella.example.it/albo/10",
            "triage_level": int(TriageLevel.L2_PRIORITY),
            "triage_score": 80,
            "triage_reason": "affidamento_diretto",
            "ingestion_status": "queued_l2",
        },
        {
            "codice_istat": "064008",
            "nome_comune": "Baiano",
            "provincia": "AV",
            "regione": "Campania",
            "numero_atto": "11",
            "data_pubblicazione": "2026-12-15",
            "tipologia": "Avviso",
            "oggetto": "Pubblicazione di matrimonio",
            "dettaglio_url": "https://baiano.example.it/albo/11",
            "triage_level": int(TriageLevel.L0_SKIP),
            "triage_score": 0,
            "triage_reason": "skip:pubblicazione_matrimonio",
            "ingestion_status": "skipped",
        },
    ]

    # First insert: 2 new, 0 updated
    assert store.upsert_atti_batch(records) == (2, 0)
    # Second identical insert (idempotent delta): 0 new, 2 updated
    assert store.upsert_atti_batch(records) == (0, 2)

    queued = store.get_queued_atti(min_triage_level=1, provincia="AV")
    assert len(queued) == 1
    assert queued[0]["codice_istat"] == "064007"

    summary = store.get_territorial_summary(provincia="AV")
    assert summary["comuni_totali"] == 3
    assert summary["comuni_mappati"] == 2
    assert summary["atti_totali"] == 2
    assert summary["atti_l0_skip"] == 1
    assert summary["atti_l2_priority"] == 1
    assert summary["pdf_reduction_pct"] == 50.0


def test_per_domain_rate_limiter_allows_cross_domain_parallelism():
    async def _run():
        limiter = PerDomainRateLimiter(delay_per_domain=0.15)
        t0 = time.monotonic()
        # 2 different domains run concurrently with zero cross-blocking
        await asyncio.gather(
            limiter.acquire("https://comune-a.example.it/albo"),
            limiter.acquire("https://comune-b.example.it/albo"),
        )
        cross_elapsed = time.monotonic() - t0
        assert cross_elapsed < 0.1

        # 2 sequential hits to the same domain must wait >= delay_per_domain
        t1 = time.monotonic()
        await limiter.acquire("https://comune-a.example.it/albo?p=2")
        same_elapsed = time.monotonic() - t1
        assert same_elapsed >= 0.1

    asyncio.run(_run())


def test_level0_harvester_async_multi_municipality_end_to_end(tmp_path: Path):
    store = TerritorialStore(tmp_path / "territorial.db")
    csv_file = tmp_path / "comuni.csv"
    csv_file.write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "064007,Avella,AV,Campania,A508,,https://avella.example.it/albo,halley_adapter,1,\n"
        "064008,Baiano,AV,Campania,A580,,https://baiano.example.it/albo,halley_adapter,1,\n",
        encoding="utf-8",
    )
    store.upsert_comuni_from_csv(csv_file)

    sample_html_avella = """
    <html><body><table>
      <tr>
        <td>Determinazione</td>
        <td>N. 42 del 15/12/2026</td>
        <td><a href="/dettaglio/42">Affidamento diretto lavori PNRR scuola</a></td>
      </tr>
      <tr>
        <td>Avviso</td>
        <td>N. 43 del 15/12/2026</td>
        <td><a href="/dettaglio/43">Pubblicazione di matrimonio</a></td>
      </tr>
    </table></body></html>
    """
    sample_html_baiano = """
    <html><body><table>
      <tr>
        <td>Delibera</td>
        <td>N. 7 del 15/12/2026</td>
        <td><a href="/dettaglio/7">Approvazione variazione di bilancio 2026</a></td>
      </tr>
    </table></body></html>
    """

    async def mock_fetcher(url: str) -> str:
        if "avella" in url:
            return sample_html_avella
        if "baiano" in url:
            return sample_html_baiano
        raise RuntimeError(f"Unexpected URL: {url}")

    targets = [ComuneTarget.from_row(r) for r in store.get_comuni_targets(provincia="AV")]
    harvester = Level0Harvester(
        store=store,
        max_concurrency=10,
        delay_per_domain=0.0,
        fetcher=mock_fetcher,
    )

    res = asyncio.run(harvester.harvest_targets(targets, scope="prov=AV"))
    assert res.comuni_total == 2
    assert res.comuni_ok == 2
    assert res.comuni_failed == 0
    assert res.duration_sec >= 0.0

    summary = store.get_territorial_summary(provincia="AV")
    assert summary["comuni_ingeriti"] == 2


def test_level1_worker_native_extraction_dedup_and_l2_escalation(tmp_path: Path):
    from delibere_comunali.ingestion import Level1Worker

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
                "atto_uid": "uid_native_1",
                "codice_istat": "064007",
                "nome_comune": "Avella",
                "provincia": "AV",
                "regione": "Campania",
                "numero_atto": "1",
                "data_pubblicazione": "2026-12-15",
                "tipologia": "Determinazione",
                "oggetto": "Affidamento diretto lavori",
                "allegati": ["https://avella.example.it/pdf/1.pdf"],
                "triage_level": int(TriageLevel.L2_PRIORITY),
                "triage_score": 80,
                "ingestion_status": "queued_l2",
            },
            {
                "atto_uid": "uid_dedup_2",
                "codice_istat": "064008",
                "nome_comune": "Baiano",
                "provincia": "AV",
                "regione": "Campania",
                "numero_atto": "2",
                "data_pubblicazione": "2026-12-15",
                "tipologia": "Determinazione",
                "oggetto": "Copia identica allegato",
                "allegati": ["https://baiano.example.it/pdf/dup.pdf"],
                "triage_level": int(TriageLevel.L1_NATIVE),
                "triage_score": 40,
                "ingestion_status": "queued_l1",
            },
            {
                "atto_uid": "uid_scan_l2",
                "codice_istat": "064007",
                "nome_comune": "Avella",
                "provincia": "AV",
                "regione": "Campania",
                "numero_atto": "3",
                "data_pubblicazione": "2026-12-15",
                "tipologia": "Determinazione",
                "oggetto": "Somma urgenza scansionata",
                "allegati": ["https://avella.example.it/pdf/scan_l2.pdf"],
                "triage_level": int(TriageLevel.L2_PRIORITY),
                "triage_score": 90,
                "ingestion_status": "queued_l2",
            },
            {
                "atto_uid": "uid_scan_l1",
                "codice_istat": "064008",
                "nome_comune": "Baiano",
                "provincia": "AV",
                "regione": "Campania",
                "numero_atto": "4",
                "data_pubblicazione": "2026-12-15",
                "tipologia": "Delibera",
                "oggetto": "Delibera scansionata bassa priorita",
                "allegati": ["https://baiano.example.it/pdf/scan_l1.pdf"],
                "triage_level": int(TriageLevel.L1_NATIVE),
                "triage_score": 25,
                "ingestion_status": "queued_l1",
            },
        ]
    )

    native_bytes = b"%PDF-1.4 NATIVE-DOC-BYTES"
    scan_bytes_l2 = b"%PDF-1.4 SCANNED-L2"
    scan_bytes_l1 = b"%PDF-1.4 SCANNED-L1"

    async def mock_bytes_fetcher(url: str) -> bytes:
        if url.endswith("/1.pdf") or url.endswith("/dup.pdf"):
            return native_bytes
        if url.endswith("/scan_l2.pdf"):
            return scan_bytes_l2
        return scan_bytes_l1

    def mock_text_extractor(data: bytes) -> str:
        if data == native_bytes:
            return (
                "DETERMINAZIONE DIRIGENZIALE N. 1. "
                "Aggiudicatario Ditta Alfa Costruzioni S.R.L. per l'importo di € 25.000,00. "
                "CIG Z123456789 IBAN IT60X0542811101000000123456."
            )
        return ""  # Simula PDF scansionato senza testo nativo

    worker = Level1Worker(
        store=store,
        max_concurrency=1,  # Deterministico per verificare dedup hit
        delay_per_domain=0.0,
        fetcher=mock_bytes_fetcher,
        text_extractor=mock_text_extractor,
    )
    res = asyncio.run(worker.process_queue(provincia="AV", limit=10))
    assert res.processed == 4
    assert res.parsed_l1 == 2
    assert res.dedup_hits == 1
    assert res.escalated_l2_ocr == 1
    assert res.skipped_low_prio_scan == 1
    assert res.failed == 0

    extracted = store.get_extracted_atti(provincia="AV")
    assert len(extracted) == 2
    assert extracted[0]["cig"] == "Z123456789"
    assert extracted[0]["beneficiario_norm"] == "ALFA COSTRUZIONI"
    assert extracted[0]["importo_max"] == 25000.0


def test_territorial_audit_cross_entity_smurfing_shared_iban_and_federated_kg(tmp_path: Path):
    from delibere_comunali.ingestion import (
        build_federated_knowledge_graph,
        run_territorial_audit,
    )

    store = TerritorialStore(tmp_path / "territorial.db")
    csv_file = tmp_path / "comuni.csv"
    csv_file.write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "064007,Avella,AV,Campania,A508,,https://avella.example.it/albo,halley_adapter,1,\n"
        "064008,Baiano,AV,Campania,A580,,https://baiano.example.it/albo,halley_adapter,1,\n"
        "064099,Sperone,AV,Campania,I893,,https://sperone.example.it/albo,halley_adapter,1,\n",
        encoding="utf-8",
    )
    store.upsert_comuni_from_csv(csv_file)

    # Inserisci 3 atti su 3 comuni limitrofi: ciascuno €25.000 (< €40k), ma totale €75.000 (> €40k)!
    # + un 4° atto con lo stesso IBAN ma diversa ragione sociale e senza CIG
    atti = [
        ("u1", "064007", "Avella", "ALFA COSTRUZIONI", "IT60X0542811101000000123456", "Z111111111", 25000.0),
        ("u2", "064008", "Baiano", "ALFA COSTRUZIONI", "IT60X0542811101000000123456", "Z222222222", 25000.0),
        ("u3", "064099", "Sperone", "ALFA COSTRUZIONI", "IT60X0542811101000000123456", "Z333333333", 25000.0),
        ("u4", "064099", "Sperone", "BETA SERVIZI", "IT60X0542811101000000123456", "", 18000.0),
    ]
    store.upsert_atti_batch(
        [
            {
                "atto_uid": uid,
                "codice_istat": istat,
                "nome_comune": nome,
                "provincia": "AV",
                "regione": "Campania",
                "numero_atto": uid,
                "data_pubblicazione": "2026-12-15",
                "tipologia": "Determinazione",
                "oggetto": f"Affidamento {uid}",
                "triage_level": 2,
                "triage_score": 80,
                "ingestion_status": "queued_l2",
            }
            for uid, istat, nome, *_ in atti
        ]
    )
    for uid, istat, nome, benef, iban, cig, imp in atti:
        store.save_extraction_result(
            {
                "atto_uid": uid,
                "codice_istat": istat,
                "nome_comune": nome,
                "provincia": "AV",
                "regione": "Campania",
                "pdf_sha256": f"sha_{uid}",
                "text_source": "native_pdf",
                "text_len": 500,
                "cig": cig,
                "iban": iban,
                "beneficiario_norm": benef,
                "importo_max": imp,
                "importi": [imp],
            }
        )

    report = run_territorial_audit(store, provincia="AV", sotto_soglia_threshold=40000.0)
    assert report["extracted_atti_analyzed"] == 4
    assert len(report["cross_entity_suppliers"]) == 1
    assert report["cross_entity_suppliers"][0]["beneficiario_norm"] == "ALFA COSTRUZIONI"
    assert report["cross_entity_suppliers"][0]["comuni_count"] == 3
    assert report["cross_entity_suppliers"][0]["total_spend"] == 75000.0

    # Cross-entity smurfing alert detected!
    assert len(report["cross_entity_smurfing_alerts"]) == 1
    assert report["cross_entity_smurfing_alerts"][0]["beneficiario_norm"] == "ALFA COSTRUZIONI"

    # Shared IBAN across 2 distinct beneficiary names detected!
    assert len(report["shared_iban_alerts"]) == 1
    assert set(report["shared_iban_alerts"][0]["beneficiari_distinti"]) == {
        "ALFA COSTRUZIONI",
        "BETA SERVIZI",
    }

    # Missing CIG on €18.000 act detected!
    assert len(report["missing_cig_alerts"]) == 1
    assert report["missing_cig_alerts"][0]["atto_uid"] == "u4"

    # Federated Knowledge Graph unifies the 3 municipalities + shared beneficiary/IBAN
    kg = build_federated_knowledge_graph(store, provincia="AV")
    assert kg["stats"]["comuni_count"] == 3
    assert kg["stats"]["beneficiari_count"] == 2
    assert kg["stats"]["edge_count"] > 0


def test_level0_parse_openweb_halley_and_filter_nav_noise():
    from delibere_comunali.ingestion.level0_harvester import (
        _is_nav_noise,
        _parse_openweb_or_halley_links,
    )

    assert _is_nav_noise("Home", "https://comune.sirignano.av.it/") is True
    assert _is_nav_noise("ITA selezionata", "https://comune.sirignano.av.it/") is True
    assert _is_nav_noise("Condivisione", "https://www.facebook.com/sharer/sharer.php?u=x") is True
    assert _is_nav_noise("Affidamento diretto lavori stradali", "https://servizi.comune.avella.av.it/openweb/albo/albo_dettagli_full.php?id=5902") is False

    try:
        import bs4  # noqa: F401
    except ImportError:
        return

    openweb_html = """
    <html><body>
      <nav><a href="/">Home</a><a href="/servizi">Servizi</a></nav>
      <table>
        <tr>
          <td>23/07/2026</td>
          <td>Determinazione n. 240/2026</td>
          <td>Affidamento diretto servizio raccolta rifiuti</td>
          <td><a href="albo_dettagli_full.php?id=5902">Vai</a></td>
        </tr>
      </table>
    </body></html>
    """
    rows = _parse_openweb_or_halley_links(
        openweb_html, "https://servizi.comune.avella.av.it/openweb/albo/albo_pretorio_full.php"
    )
    assert len(rows) == 1
    assert rows[0]["data_pubblicazione"] == "23/07/2026"
    assert rows[0]["numero_atto"] == "240/2026"
    assert "Affidamento diretto" in rows[0]["oggetto"]
    assert rows[0]["dettaglio_url"].endswith("albo_dettagli_full.php?id=5902")


def test_pdfium_lock_and_non_pdf_header_guard():
    from concurrent.futures import ThreadPoolExecutor

    from delibere_comunali.ingestion.level1_worker import (
        _PDFIUM_LOCK as L1_LOCK,
        _default_native_pdf_text,
    )
    from delibere_comunali.ingestion.level2_ocr_worker import (
        _PDFIUM_LOCK as L2_LOCK,
        _default_targeted_ocr,
    )

    assert L1_LOCK is L2_LOCK
    assert _default_native_pdf_text(b"") == ""
    assert _default_native_pdf_text(b"<html><body>Not a PDF</body></html>") == ""
    assert _default_targeted_ocr(b"") == ""
    assert _default_targeted_ocr(b"PK\x03\x04not_a_pdf") == ""

    # Concurrent multi-threaded invocations must never race or crash
    payloads = [b"<html>stub</html>", b"", b"%PDF-1.4\n%%EOF"] * 4
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_default_native_pdf_text, payloads))
    assert len(results) == len(payloads)
    assert all(isinstance(r, str) for r in results)


def test_scraping_hardening_and_beneficiary_cleanup():
    from delibere_comunali.ingestion.level1_worker import (
        _extract_pdf_urls_from_detail_html,
        normalize_beneficiario,
    )

    # 1. Beneficiary cleanup on real Avellino residuals
    assert normalize_beneficiario("PARTECIPATE 0") == ""
    assert (
        normalize_beneficiario("H COOPERATIVA SOCIALE ECOVIGILANTES ONLUS")
        == "COOPERATIVA SOCIALE ECOVIGILANTES ONLUS"
    )
    assert normalize_beneficiario("H PLUXXE ITALIA") == "PLUXXE ITALIA"
    assert normalize_beneficiario("H SANSEVERINO FRANCESCO") == "SANSEVERINO FRANCESCO"

    # 2. L1 detail PDF link ranking puts real attachments before generic "download"
    detail_html = b"""
    <html><body>
      <link rel="stylesheet" href="/download/style.css">
      <a href="/info/download-guida">Guida</a>
      <a href="javascript:void(0)" onclick="window.open('mc_attachment.php?id=77')">Scarica PDF</a>
    </body></html>
    """
    urls = _extract_pdf_urls_from_detail_html(
        detail_html, "https://halleyweb.com/c064103/mc/mc_p_dettaglio.php?id_pubbl=1"
    )
    assert urls[0].endswith("mc_attachment.php?id=77")
    assert all(not u.endswith(".css") for u in urls)

    # 3-4. Pagination & list parser checks (when bs4/pandas installed)
    try:
        from delibere_comunali.scraping.parsers import parse_list_page
        from delibere_comunali.scraping.utils import guess_next_url
    except ImportError:
        return

    assert guess_next_url("https://halleyweb.com/c064103/mc/mc_p_ricerca.php") is None
    assert (
        guess_next_url("https://servizi.comune.avella.av.it/openweb/albo/albo_pretorio_full.php")
        is None
    )
    next_openweb = guess_next_url(
        "https://servizi.comune.avella.av.it/openweb/albo/albo_pretorio_full.php?CSRF=abc123"
    )
    assert next_openweb is not None and "tabella_albo" in next_openweb

    html = """
    <html><body>
      <nav><ul><li><a href="/portal">Portale</a></li><li><a href="/portal/tutti_i_servizi">Servizi</a></li></ul></nav>
      <table>
        <tr><th><a href="?sort=data">Data</a></th><th>Oggetto</th></tr>
        <tr>
          <td><a href="javascript:void(0)">01/08/2026</a></td>
          <td>Determinazione n. 55/2026</td>
          <td>Affidamento lavori stradali</td>
          <td><a href="albo_dettagli_full.php?id=9901">Dettaglio</a></td>
        </tr>
      </table>
    </body></html>
    """
    items, next_url = parse_list_page(
        html, "https://servizi.comune.avella.av.it/openweb/albo/albo_pretorio_full.php"
    )
    assert len(items) == 1
    assert items[0].dettaglio_url.endswith("albo_dettagli_full.php?id=9901")
    assert next_url is None


def test_openweb_csrf_handshake_and_scarica_link():
    from delibere_comunali.ingestion.level0_harvester import (
        _build_openweb_csrf_url,
        _extract_openweb_csrf_token,
        _openweb_corrente_fallback_url,
    )
    from delibere_comunali.ingestion.level1_worker import _extract_pdf_urls_from_detail_html

    openweb_stub = (
        '<html><script>var openweb_csrf = "fcf16b2e6e7502e58b0182cd7a25e6ee";</script>'
        "<body>Per la completa fruizione del sito si devono abilitare i JavaScript.</body></html>"
    )
    token = _extract_openweb_csrf_token(openweb_stub)
    assert token == "fcf16b2e6e7502e58b0182cd7a25e6ee"

    url = _build_openweb_csrf_url(
        "https://servizi.comune.avella.av.it/openweb/albo/albo_pretorio_full.php",
        token,
    )
    assert "CSRF=fcf16b2e6e7502e58b0182cd7a25e6ee" in url
    assert "tabella_albo[start]=0" in url
    assert "submit=Cerca" in url
    assert (
        _openweb_corrente_fallback_url(
            "https://servizi.comune.avella.av.it/openweb/albo/albo_pretorio_full.php"
        )
        == "https://servizi.comune.avella.av.it/openweb/albo/albo_pretorio.php"
    )

    scarica_html = b"""
    <html><body>
      <a href="/openweb/portal/doc.php?id=albo|id|12925|2026121817:39:42|ALLEGATO|8162">Documento principale</a>
      <a href="/openweb/portal/doc.php?id=albo|id|12925|2026121817:39:42|ALLEGATO|8162&info">Info</a>
      <div>Link per il download: <a href="/openweb/pratiche/allegati.php?id=123&CSRF=abc">Scarica</a></div>
    </body></html>
    """
    urls = _extract_pdf_urls_from_detail_html(
        scarica_html, "https://servizi.comune.baiano.av.it/openweb/albo/albo_dettagli.php?id=8162"
    )
    assert any("doc.php?id=albo|id|12925" in u for u in urls)
    assert all("&info" not in u for u in urls)
    assert any(u.endswith("/openweb/pratiche/allegati.php?id=123&CSRF=abc") for u in urls)


def test_audit_outlier_dedup_and_requeue_stubs(tmp_path):
    from delibere_comunali.ingestion.territorial_audit import run_territorial_audit
    from delibere_comunali.ingestion.territorial_store import TerritorialStore, compute_atto_uid
    from delibere_comunali.patterns.albo_patterns import extract_importi

    # 1. Outlier €1.85B rejected, valid municipal amount kept
    vals = extract_importi("Fondo PNRR € 1.849.500.000,00 - Liquidazione € 24.500,00", "Determinazione")
    assert 24500.0 in vals
    assert all(v <= 50_000_000.0 for v in vals)

    # 2. Same HTTP act URL produces identical atto_uid regardless of oggetto casing
    u1 = compute_atto_uid(
        "064120",
        dettaglio_url="https://halleyweb.com/c064120/mc/mc_p_dettaglio.php?id_pubbl=431",
        oggetto="Numero pubblicazione 431 Tipo Determinazion",
    )
    u2 = compute_atto_uid(
        "064120",
        dettaglio_url="https://halleyweb.com/c064120/mc/mc_p_dettaglio.php?id_pubbl=431",
        oggetto="Numero pubblicazione 431 Tipo DETERMINAZION",
    )
    assert u1 == u2

    # 3. Live audit cleans PARTECIPATE 0 / H-prefix, deduplicates same URL, and drops >€50M outliers
    store = TerritorialStore(db_path=tmp_path / "test_clean.db")
    csv_p = tmp_path / "comuni.csv"
    csv_p.write_text(
        "codice_istat,nome_comune,provincia,regione,url_albo_pretorio,scraper_adapter\n"
        "064120,Zungoli,AV,Campania,https://halleyweb.com/c064120/mc/mc_p_ricerca.php,halleyweb_adapter\n"
        "064010,Baiano,AV,Campania,https://servizi.comune.baiano.av.it/openweb/albo/albo_pretorio_full.php,halley_adapter\n",
        encoding="utf-8",
    )
    store.upsert_comuni_from_csv(csv_p)
    store.upsert_atti_batch(
        [
            {
                "codice_istat": "064120",
                "nome_comune": "Zungoli",
                "provincia": "AV",
                "regione": "Campania",
                "oggetto": "Determinazione 431",
                "dettaglio_url": "https://halleyweb.com/c064120/mc/mc_p_dettaglio.php?id_pubbl=431",
                "triage_level": 1,
                "ingestion_status": "parsed_l1",
            },
            {
                "codice_istat": "064120",
                "nome_comune": "Zungoli",
                "provincia": "AV",
                "regione": "Campania",
                "oggetto": "DETERMINAZIONE 431",
                "dettaglio_url": "https://halleyweb.com/c064120/mc/mc_p_dettaglio.php?id_pubbl=431",
                "triage_level": 1,
                "ingestion_status": "parsed_l1",
            },
            {
                "codice_istat": "064010",
                "nome_comune": "Baiano",
                "provincia": "AV",
                "regione": "Campania",
                "oggetto": "Determina stub",
                "dettaglio_url": "https://servizi.comune.baiano.av.it/openweb/albo/albo_dettagli.php?id=99",
                "triage_level": 1,
                "ingestion_status": "invalid_html_stub",
            },
        ]
    )
    store.save_extraction_result(
        {
            "atto_uid": u1,
            "codice_istat": "064120",
            "nome_comune": "Zungoli",
            "provincia": "AV",
            "regione": "Campania",
            "pdf_sha256": "s1",
            "cig": "",
            "beneficiario_norm": "PARTECIPATE 0",
            "importo_max": 1849500000.0,
        }
    )

    report = run_territorial_audit(store, provincia="AV")
    assert report["extracted_atti_analyzed"] == 1  # dup_1 & dup_2 deduplicated at upsert on same URL
    assert len(report["missing_cig_alerts"]) == 0  # €1.85B outlier excluded

    # 4. requeue_invalid_html_stubs resets invalid_html_stub -> queued_l1
    requeued = store.requeue_invalid_html_stubs(provincia="AV")
    assert requeued == 1


def test_halleyweb_empty_shell_rejection_and_zf_fallback():
    from delibere_comunali.ingestion.level0_harvester import _halleyweb_zf_fallback_url
    from delibere_comunali.ingestion.portal_discovery import detect_adapter_from_url_and_html

    # Empty Halleyweb shell (e.g. Avellino c064008) must be rejected
    assert (
        detect_adapter_from_url_and_html(
            "https://halleyweb.com/c064008/mc/mc_p_ricerca.php",
            "<html><body>Albo Pretorio<table><tr><td>Nessun atto</td></tr></table></body></html>",
        )
        is None
    )
    # Active Halleyweb portal (e.g. Solofra c064101) accepted
    assert (
        detect_adapter_from_url_and_html(
            "https://halleyweb.com/c064101/mc/mc_p_ricerca.php",
            '<html><body><a href="/c064101/mc/mc_p_dettaglio.php?id_pubbl=30086">Atto</a></body></html>',
        )
        == "halleyweb_adapter"
    )
    # Mercogliano ZF fallback extracted when mc_p_ricerca.php has 0 acts
    zf = _halleyweb_zf_fallback_url(
        "https://halleyweb.com/c064049/mc/mc_p_ricerca.php",
        '<html><body><a href="/c064049/zf/index.php/atti-amministrativi/determine">Determine</a></body></html>',
    )
    assert zf == "https://halleyweb.com/c064049/zf/index.php/atti-amministrativi/determine"


def test_p7m_in_memory_unwrap_and_zf_attachment_links():
    from delibere_comunali.ingestion.level1_worker import (
        _extract_pdf_urls_from_detail_html,
        _unwrap_p7m_bytes,
        is_html_error_bytes,
    )

    p7m_blob = b"\x30\x82\x05\x00DER_HEADER%PDF-1.4\nbody\n%%EOF\x00SIGNATURE_TAIL"
    assert is_html_error_bytes(p7m_blob) is False
    unwrapped = _unwrap_p7m_bytes(p7m_blob)
    assert unwrapped == b"%PDF-1.4\nbody\n%%EOF"

    zf_html = b'<html><body><a href="/c064049/zf/index.php/trasparenza/index/download?id=55">PDF</a></body></html>'
    urls = _extract_pdf_urls_from_detail_html(
        zf_html, "https://halleyweb.com/c064049/zf/index.php/atti-amministrativi/determine/dettaglio/55"
    )
    assert urls and urls[0].endswith("/trasparenza/index/download?id=55")

    from delibere_comunali.ingestion.level1_worker import _extract_structured_html_detail_text

    expired_zf = b"""
    <div class="row detail-row">
      <div class="col-md-3 detail-label">Oggetto</div>
      <div class="col-md-9 detail-value">Liquidazione straordinario elettorale</div>
    </div>
    <div class="row detail-row">
      <div class="col-md-3 detail-label">Ufficio</div>
      <div class="col-md-9 detail-value">RAGIONERIA</div>
    </div>
    """
    txt = _extract_structured_html_detail_text(expired_zf)
    assert "Oggetto: Liquidazione straordinario elettorale" in txt
    assert "Ufficio: RAGIONERIA" in txt


def test_normalize_beneficiario_filters_short_tokens_and_stopwords():
    from delibere_comunali.ingestion.level1_worker import normalize_beneficiario

    assert normalize_beneficiario("H SO ME") == ""
    assert normalize_beneficiario("SETTORE") == ""
    assert normalize_beneficiario("SETTORE TECNICO") == ""
    assert normalize_beneficiario("AGGIUDICATARIA REP N") == ""
    assert normalize_beneficiario("SOSTIENE") == ""
    assert normalize_beneficiario("ESECUTRICE DEI LAVORI") == ""
    assert normalize_beneficiario("DI CUI INNANZI") == ""
    assert normalize_beneficiario("PER") == ""
    assert normalize_beneficiario("NETPHAROS CIG A009E1EC50 CUP") == "NETPHAROS"
    assert normalize_beneficiario("NETPHAROS PER IL") == "NETPHAROS"
    assert normalize_beneficiario("HERA COMM S.R.L.") == "HERA COMM"


def test_halley_gridev_xml_parser_and_next_page():
    from delibere_comunali.ingestion.level0_harvester import (
        _extract_next_page_url,
        _parse_metadata_and_next,
    )

    xml_grid = """<?xml version="1.0" encoding="ISO-8859-1"?>
    <rows>
      <row id="4412">
        <cell>123/2026</cell>
        <cell>Determinazione</cell>
        <cell>Affidamento diretto servizio manutenzione & pulizia strade</cell>
        <cell>15/12/2026</cell>
      </row>
    </rows>"""
    items, next_u = _parse_metadata_and_next(
        xml_grid,
        "https://halleyweb.com/c064012/mc/mc_gridev_messi_datigrid.php?x=",
    )
    assert next_u is None
    assert len(items) == 1
    assert items[0]["numero_atto"] == "123/2026"
    assert items[0]["data_pubblicazione"] == "15/12/2026"
    assert items[0]["dettaglio_url"] == "https://halleyweb.com/c064012/mc/mc_gridev_dettaglio.php?x=&id_pubbl=4412"

    html_pag = '<html><body><a class="next" href="determine?page=2">Successiva</a></body></html>'
    assert _extract_next_page_url(
        html_pag, "https://halleyweb.com/c064028/zf/index.php/atti-amministrativi/determine"
    ) == "https://halleyweb.com/c064028/zf/index.php/atti-amministrativi/determine?page=2"


def test_dispositivo_first_amounts_and_gridev_window_open():
    from delibere_comunali.ingestion.level1_worker import (
        _extract_pdf_urls_from_detail_html,
        extract_structured_entities_fast,
    )

    # Preamble cites € 20.000.000,00 PNRR fund, Dispositivo awards € 12.450,00
    act_text = (
        "PREMESSO CHE con Decreto Ministeriale PNRR è stata stanziata la somma di € 20.000.000,00 "
        "per i Comuni della Regione Campania;\n"
        "DETERMINA\n"
        "1. Di liquidare alla ditta ROSSI S.R.L. P.IVA 02626510644 CIG B123456789 "
        "l'importo complessivo di € 12.450,00 IVA inclusa."
    )
    ent = extract_structured_entities_fast(act_text, doc_type="Determinazione")
    assert ent["importo_max"] == 12450.0

    gridev_html = b"""
    <html><body>
      <button onclick="window.open('https://www.firma.infocert.it/dike')">Dike</button>
      <a href="#" onclick="window.open('mc_gridev_attachment.php?x=&id_doc=991')">Scarica</a>
    </body></html>
    """
    urls = _extract_pdf_urls_from_detail_html(
        gridev_html, "https://halleyweb.com/c064012/mc/mc_gridev_dettaglio.php?x=&id_pubbl=4830"
    )
    assert urls == ["https://halleyweb.com/c064012/mc/mc_gridev_attachment.php?x=&id_doc=991"]


def test_entity_resolution_and_iban_prefix_dedup(tmp_path):
    from delibere_comunali.ingestion.level1_worker import normalize_beneficiario
    from delibere_comunali.ingestion.territorial_audit import run_territorial_audit
    from delibere_comunali.ingestion.territorial_store import TerritorialStore

    assert normalize_beneficiario("H A2A ENERGIA S.P.A.") == "A2A ENERGIA"
    assert normalize_beneficiario("ESECUTRICE") == ""
    assert normalize_beneficiario("PROVINCIALE") == ""

    csv_path = tmp_path / "comuni.csv"
    csv_path.write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "064007,Avella,AV,Campania,A508,,https://a,halley_adapter,1,\n"
        "064010,Baiano,AV,Campania,A580,,https://b,halley_adapter,1,\n"
        "064002,Altavilla Irpina,AV,Campania,A228,,https://c,halley_adapter,1,\n",
        encoding="utf-8",
    )
    store = TerritorialStore(db_path=tmp_path / "er.db")
    store.upsert_comuni_from_csv(csv_path)
    store.upsert_atti_batch([
        {"atto_uid": "e1", "codice_istat": "064007", "nome_comune": "Avella", "provincia": "AV", "oggetto": "Canone software", "dettaglio_url": "https://a/1"},
        {"atto_uid": "e2", "codice_istat": "064010", "nome_comune": "Baiano", "provincia": "AV", "oggetto": "Canone software", "dettaglio_url": "https://b/1"},
        {"atto_uid": "e3", "codice_istat": "064002", "nome_comune": "Altavilla", "provincia": "AV", "oggetto": "Rifiuti", "dettaglio_url": "https://c/1"},
        {"atto_uid": "e4", "codice_istat": "064002", "nome_comune": "Altavilla", "provincia": "AV", "oggetto": "Rifiuti 2", "dettaglio_url": "https://c/2"},
    ])
    # e1 has P.IVA + HALLEY CAMPANIA; e2 has ONLY HALLEY CAMPANIA -> must merge into 1 supplier across 2 Comuni
    store.save_extraction_result({"atto_uid": "e1", "codice_istat": "064007", "provincia": "AV", "piva": "01583190648", "beneficiario_norm": "HALLEY CAMPANIA", "importo_max": 1000.0, "pdf_sha256": "s1"})
    store.save_extraction_result({"atto_uid": "e2", "codice_istat": "064010", "provincia": "AV", "piva": "", "beneficiario_norm": "HALLEY CAMPANIA", "importo_max": 2000.0, "pdf_sha256": "s2"})
    # e3/e4 share IBAN with prefix variants ECO vs ECOAMBIENTE -> must NOT raise a false shared_iban_alert
    store.save_extraction_result({"atto_uid": "e3", "codice_istat": "064002", "provincia": "AV", "iban": "IT29M0760115200001045461942", "beneficiario_norm": "ECO", "importo_max": 500.0, "pdf_sha256": "s3"})
    store.save_extraction_result({"atto_uid": "e4", "codice_istat": "064002", "provincia": "AV", "iban": "IT29M0760115200001045461942", "beneficiario_norm": "ECOAMBIENTE", "importo_max": 500.0, "pdf_sha256": "s4"})

    rep = run_territorial_audit(store, provincia="AV")
    halley = [s for s in rep["cross_entity_suppliers"] if s["piva"] == "01583190648"]
    assert len(halley) == 1
    assert halley[0]["comuni_count"] == 2
    assert halley[0]["total_spend"] == 3000.0
    assert rep["shared_iban_alerts"] == []


def test_institutional_entity_classification_and_letterhead_piva(tmp_path):
    from delibere_comunali.ingestion.territorial_audit import (
        ROLE_ENTE_PUBBLICO,
        ROLE_OPERATORE_ECONOMICO,
        ROLE_PARTECIPATA,
        classify_entity_role,
        run_territorial_audit,
    )
    from delibere_comunali.ingestion.territorial_store import TerritorialStore
    from delibere_comunali.patterns.albo_patterns import extract_valid_piva

    # 1. Letterhead P.IVA skipped when supplier P.IVA is present in the body
    doc = (
        "COMUNE DI AVELLA\nP.IVA 00248800641\n"
        "DETERMINA\nDi liquidare alla società HALLEY CAMPANIA P.IVA 01583190648 la somma di € 5.000,00."
    )
    assert extract_valid_piva(doc) == "01583190648"
    # Single institutional P.IVA still kept
    assert extract_valid_piva("COMUNE DI AVELLA P.IVA 00248800641 - Liquidazione personale dipendente") == "00248800641"

    # 2. Direct role classification
    assert classify_entity_role("PERSONALE DIPENDENTE") == ROLE_ENTE_PUBBLICO
    assert classify_entity_role("IRPINIAMBIENTE") == ROLE_PARTECIPATA
    assert classify_entity_role("HALLEY CAMPANIA") == ROLE_OPERATORE_ECONOMICO

    # 3. Audit attaches entity_role, institutional_breakdown, and excludes Ente Pubblico from smurfing alerts
    csv_path = tmp_path / "comuni.csv"
    csv_path.write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "064007,Avella,AV,Campania,A508,,https://a,halley_adapter,1,\n"
        "064010,Baiano,AV,Campania,A580,,https://b,halley_adapter,1,\n",
        encoding="utf-8",
    )
    store = TerritorialStore(db_path=tmp_path / "inst.db")
    store.upsert_comuni_from_csv(csv_path)
    store.upsert_atti_batch([
        {"atto_uid": "p1", "codice_istat": "064007", "nome_comune": "Avella", "provincia": "AV", "oggetto": "Stipendi", "dettaglio_url": "https://a/p1"},
        {"atto_uid": "p2", "codice_istat": "064010", "nome_comune": "Baiano", "provincia": "AV", "oggetto": "Stipendi", "dettaglio_url": "https://b/p2"},
        {"atto_uid": "r1", "codice_istat": "064007", "nome_comune": "Avella", "provincia": "AV", "oggetto": "Rifiuti", "dettaglio_url": "https://a/r1"},
        {"atto_uid": "r2", "codice_istat": "064010", "nome_comune": "Baiano", "provincia": "AV", "oggetto": "Rifiuti", "dettaglio_url": "https://b/r2"},
    ])
    # Municipal own P.IVA across 2 towns with €25k each -> total €50k > €40k threshold, must NOT raise smurfing alert
    store.save_extraction_result({"atto_uid": "p1", "codice_istat": "064007", "provincia": "AV", "piva": "00248800641", "beneficiario_norm": "PERSONALE DIPENDENTE", "importo_max": 25000.0, "pdf_sha256": "ps1"})
    store.save_extraction_result({"atto_uid": "p2", "codice_istat": "064010", "provincia": "AV", "piva": "00248800641", "beneficiario_norm": "PERSONALE DIPENDENTE", "importo_max": 25000.0, "pdf_sha256": "ps2"})
    store.save_extraction_result({"atto_uid": "r1", "codice_istat": "064007", "provincia": "AV", "piva": "02626510644", "beneficiario_norm": "IRPINIAMBIENTE", "importo_max": 10000.0, "pdf_sha256": "rs1"})
    store.save_extraction_result({"atto_uid": "r2", "codice_istat": "064010", "provincia": "AV", "piva": "02626510644", "beneficiario_norm": "IRPINIAMBIENTE", "importo_max": 15000.0, "pdf_sha256": "rs2"})

    rep = run_territorial_audit(store, provincia="AV", sotto_soglia_threshold=40000.0)
    by_piva = {s["piva"]: s for s in rep["cross_entity_suppliers"]}
    assert by_piva["00248800641"]["entity_role"] == ROLE_ENTE_PUBBLICO
    assert by_piva["02626510644"]["entity_role"] == ROLE_PARTECIPATA
    assert rep["cross_entity_smurfing_alerts"] == []
    assert rep["institutional_breakdown"][ROLE_ENTE_PUBBLICO]["suppliers_count"] == 1
    assert rep["institutional_breakdown"][ROLE_PARTECIPATA]["suppliers_count"] == 1


def test_date_range_backfill_and_anac_importer(tmp_path):
    import json
    import zipfile

    from delibere_comunali.ingestion import (
        TerritorialStore,
        import_anac_dataset,
        run_territorial_audit,
    )
    from delibere_comunali.ingestion.level0_harvester import (
        _apply_date_range_to_seed_url,
        _build_openweb_csrf_url,
    )

    # 1. Bare OpenWeb URL stays clean before CSRF (avoids HTTP 400); date filters are attached post-CSRF
    bare_ow = "https://servizi.comune.avella.av.it/openweb/albo/albo_pretorio_full.php"
    assert _apply_date_range_to_seed_url(bare_ow, date_from="2024-01-01", date_to="2024-12-31") == bare_ow
    ow = _build_openweb_csrf_url(bare_ow, "tok123", date_from="2024-01-01", date_to="2024-12-31")
    assert "CSRF=tok123" in ow
    assert "search_albo[DATA_ATTO_1]=2024-01-01" in ow
    assert "search_albo[DATA_ATTO_2]=2024-12-31" in ow
    assert "submit=Cerca" in ow

    hw = _apply_date_range_to_seed_url(
        "https://halleyweb.com/c064028/mc/mc_p_ricerca.php",
        date_from="2024-01-01",
        date_to="2024-12-31",
    )
    assert "sto=1" in hw
    assert "data_dal=01/01/2024" in hw
    assert "data_al=31/12/2024" in hw

    # 2. Multi-year ANAC BDNCP importer (CSV + JSONL inside ZIP)
    mapping_csv = tmp_path / "comuni.csv"
    mapping_csv.write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "064007,Avella,AV,Campania,A508,,https://a,halley_adapter,1,\n"
        "064010,Baiano,AV,Campania,A580,,https://b,halley_adapter,1,\n",
        encoding="utf-8",
    )
    anac_dir = tmp_path / "anac_data"
    anac_dir.mkdir()

    (anac_dir / "gare_2021_2024.csv").write_text(
        "cig;cup;oggetto_lotto;denominazione_amministrazione_appaltante;importo_aggiudicazione;data_pubblicazione;cf_aggiudicatario;denominazione_aggiudicatario;tipo_scelta_contraente\n"
        "A000000001;;Manutenzione vecchia;COMUNE DI AVELLA (AV);12000,00;2021-05-10;01583190648;HALLEY CAMPANIA S.R.L.;Affidamento diretto\n"
        "B000000002;C11H23000010001;Servizio software gestionale 2023;COMUNE DI AVELLA (AV);28500,50;2023-03-14;01583190648;HALLEY CAMPANIA S.R.L.;Affidamento diretto\n",
        encoding="utf-8",
    )
    zpath = anac_dir / "gare_2024.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        row_json = json.dumps({
            "cig": "B000000003",
            "oggetto": "Servizio software gestionale 2024",
            "stazioneAppaltante": {"denominazione": "Amministrazione Comunale di Baiano"},
            "importoAggiudicazione": 19500.0,
            "dataPubblicazione": "2024-09-20",
            "aggiudicatari": [{"codiceFiscale": "01583190648", "ragioneSociale": "HALLEY CAMPANIA S.R.L."}],
        })
        zf.writestr("bdncp_2024.jsonl", row_json + "\n")

    store = TerritorialStore(db_path=tmp_path / "anac.db")
    res = import_anac_dataset(
        store=store,
        source=anac_dir,
        mapping_csv=mapping_csv,
        provincia="AV",
        year_from=2022,
        year_to=2025,
    )
    assert res.rows_read == 3
    assert res.rows_imported == 2  # 2021 filtered out
    assert res.comuni_matched == 2
    assert res.years_covered == [2023, 2024]

    rep = run_territorial_audit(store, provincia="AV", sotto_soglia_threshold=40000.0)
    assert len(rep["fascicoli_procedurali"]) == 2
    assert len(rep["cross_entity_suppliers"]) == 1
    assert rep["cross_entity_suppliers"][0]["piva"] == "01583190648"
    assert rep["cross_entity_suppliers"][0]["total_spend"] == 48000.5
    # Cumulative 28.5k + 19.5k = 48k >= 40k threshold -> triggers cross-entity smurfing alert!
    assert len(rep["cross_entity_smurfing_alerts"]) == 1


def test_statutory_threshold_filter_and_role_precision():
    from delibere_comunali.ingestion.territorial_audit import (
        ROLE_OPERATORE_ECONOMICO,
        ROLE_PARTECIPATA,
        classify_entity_role,
    )
    from delibere_comunali.patterns.albo_patterns import extract_importi

    # Legal threshold citation ("inferiore a € 140.000,00" Art. 50 D.Lgs. 36/2023) skipped; real award kept!
    text_art50 = (
        "Affidamento diretto ai sensi dell'art. 50, comma 1, lett. b) del D.Lgs. 36/2023 "
        "per servizi di importo inferiore a € 140.000,00. "
        "DETERMINA di impegnare la somma complessiva di € 2.501,00 IVA inclusa."
    )
    vals = extract_importi(text_art50, "Determinazione")
    assert 2501.0 in vals
    assert 140000.0 not in vals

    # Real € 40.000,00 award WITHOUT legal-threshold phrasing is still preserved
    text_real_40k = "DETERMINA di affidare i lavori per l'importo contrattuale di € 40.000,00."
    assert 40000.0 in extract_importi(text_real_40k, "Determinazione")

    # HALLEY CAMPANIA stays Operatore Economico even if an observed variant mentions CONSIP/ANAC
    assert classify_entity_role(
        "HALLEY CAMPANIA",
        observed_names=["HALLEY CAMPANIA", "HALLEY CAMPANIA CONSIP MEPA"],
    ) == ROLE_OPERATORE_ECONOMICO
    assert classify_entity_role("IRPINIAMBIENTE") == ROLE_PARTECIPATA













