"""
Unit tests for Milestone 4 capabilities:
1. Fascicolo Procedurale & Anti-Double-Counting per (Comune, CIG) and pdf_sha256
2. Level0Harvester multi-page pagination (max_pages > 1) with loop guard
3. Level1Worker automatic detail-page HTML -> direct PDF URL resolution
4. PortalDiscoveryEngine async probing & CSV/TerritorialStore auto-update
"""

import asyncio
from pathlib import Path

from delibere_comunali.ingestion import (
    ComuneTarget,
    Level0Harvester,
    Level1Worker,
    PortalDiscoveryEngine,
    TerritorialStore,
    run_territorial_audit,
)


def test_fascicolo_procedurale_prevents_double_counting(tmp_path: Path):
    store = TerritorialStore(tmp_path / "fascicoli.db")
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO comuni (codice_istat, nome_comune, provincia, regione, is_active) VALUES "
            "('064007', 'Avella', 'AV', 'Campania', 1),"
            "('064010', 'Baiano', 'AV', 'Campania', 1)"
        )

    # Avella publishes 3 acts for the SAME CIG (Determinazione + Visto Contabile + Liquidazione = €25.000 each)
    # Baiano publishes 1 act for a DIFFERENT CIG (€20.000) -> True net spend = €45.000 (NOT €95.000!)
    meta = [
        {
            "atto_uid": "a1",
            "codice_istat": "064007",
            "nome_comune": "Avella",
            "provincia": "AV",
            "regione": "Campania",
            "tipologia": "Determinazione",
            "oggetto": "Affidamento",
            "ingestion_status": "parsed_l1",
        },
        {
            "atto_uid": "a2",
            "codice_istat": "064007",
            "nome_comune": "Avella",
            "provincia": "AV",
            "regione": "Campania",
            "tipologia": "Visto Contabile",
            "oggetto": "Visto",
            "ingestion_status": "parsed_l1",
        },
        {
            "atto_uid": "a3",
            "codice_istat": "064007",
            "nome_comune": "Avella",
            "provincia": "AV",
            "regione": "Campania",
            "tipologia": "Liquidazione",
            "oggetto": "Liquidazione",
            "ingestion_status": "parsed_l1",
        },
        {
            "atto_uid": "b1",
            "codice_istat": "064010",
            "nome_comune": "Baiano",
            "provincia": "AV",
            "regione": "Campania",
            "tipologia": "Determinazione",
            "oggetto": "Affidamento Baiano",
            "ingestion_status": "parsed_l1",
        },
    ]
    store.upsert_atti_batch(meta)
    store.save_extraction_results_batch(
        [
            {
                "atto_uid": "a1",
                "codice_istat": "064007",
                "nome_comune": "Avella",
                "provincia": "AV",
                "regione": "Campania",
                "pdf_sha256": "s1",
                "cig": "B111111111",
                "piva": "02275820641",
                "beneficiario_norm": "ALFA",
                "importo_max": 25000.0,
            },
            {
                "atto_uid": "a2",
                "codice_istat": "064007",
                "nome_comune": "Avella",
                "provincia": "AV",
                "regione": "Campania",
                "pdf_sha256": "s2",
                "cig": "B111111111",
                "piva": "02275820641",
                "beneficiario_norm": "ALFA",
                "importo_max": 25000.0,
            },
            {
                "atto_uid": "a3",
                "codice_istat": "064007",
                "nome_comune": "Avella",
                "provincia": "AV",
                "regione": "Campania",
                "pdf_sha256": "s3",
                "cig": "B111111111",
                "piva": "02275820641",
                "beneficiario_norm": "ALFA",
                "importo_max": 25000.0,
            },
            {
                "atto_uid": "b1",
                "codice_istat": "064010",
                "nome_comune": "Baiano",
                "provincia": "AV",
                "regione": "Campania",
                "pdf_sha256": "s4",
                "cig": "B222222222",
                "piva": "02275820641",
                "beneficiario_norm": "ALFA",
                "importo_max": 20000.0,
            },
        ]
    )

    rep = run_territorial_audit(store, provincia="AV", sotto_soglia_threshold=40000.0)
    assert len(rep["fascicoli_procedurali"]) == 2
    av_fasc = next(f for f in rep["fascicoli_procedurali"] if f["cig"] == "B111111111")
    assert av_fasc["atti_collegati"] == 3
    assert av_fasc["importo_fascicolo"] == 25000.0
    assert av_fasc["importo_lordo_atti"] == 75000.0
    assert av_fasc["double_counting_evitato"] == 50000.0

    # Net cross-entity spend must be 25k + 20k = 45k (NOT 95k!)
    assert len(rep["cross_entity_suppliers"]) == 1
    sup = rep["cross_entity_suppliers"][0]
    assert sup["total_spend"] == 45000.0
    assert sup["gross_spend"] == 95000.0
    assert sup["fascicoli_count"] == 2
    assert len(rep["cross_entity_smurfing_alerts"]) == 1


def test_level1_worker_resolves_detail_html_to_direct_pdf(tmp_path: Path):
    store = TerritorialStore(tmp_path / "l1_detail.db")
    with store._connect() as conn:
        conn.execute(
            (
                "INSERT INTO comuni (codice_istat, nome_comune, provincia, regione, is_active) "
                "VALUES ('064007', 'Avella', 'AV', 'Campania', 1)"
            )
        )
    store.upsert_atti_batch(
        [
            {
                "atto_uid": "uid_detail",
                "codice_istat": "064007",
                "nome_comune": "Avella",
                "provincia": "AV",
                "regione": "Campania",
                "tipologia": "Determinazione",
                "oggetto": "Affidamento diretto",
                "dettaglio_url": "https://servizi.comune.avella.av.it/openweb/albo/albo_dettagli_full.php?id=5902",
                "allegati": [],
                "triage_level": 2,
                "triage_score": 80,
                "ingestion_status": "queued_l2",
            }
        ]
    )

    detail_html = b'<html><body><a href="/openweb/portal/getDoc.php?f=documenti/5902.pdf">Scarica</a></body></html>'
    real_pdf = b"%PDF-1.4 fake binary content"

    async def fake_fetch(url: str) -> bytes:
        if "albo_dettagli_full.php" in url:
            return detail_html
        if "getDoc.php" in url:
            return real_pdf
        raise ValueError(f"Unexpected URL: {url}")

    def fake_extract(_b: bytes) -> str:
        return (
            "COPIA DI DETERMINAZIONE DEL RESPONSABILE affidamento a Ditta Alfa Costruzioni S.r.l. "
            "P.IVA 02275820641 CIG B123456789 per l'importo complessivo di € 18.500,00."
        )

    worker = Level1Worker(
        store=store,
        fetcher=fake_fetch,
        text_extractor=fake_extract,
        delay_per_domain=0.0,
    )
    res = asyncio.run(worker.process_queue(provincia="AV", limit=5))
    assert res.parsed_l1 == 1
    assert res.failed == 0
    rows = store.get_extracted_atti(provincia="AV")
    assert len(rows) == 1
    assert rows[0]["piva"] == "02275820641"
    assert rows[0]["importo_max"] == 18500.0


def test_portal_discovery_engine_discovers_and_updates_csv(tmp_path: Path):
    csv_path = tmp_path / "mappatura.csv"
    csv_path.write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,"
        "url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "64076,Quadrelle,AV,Campania,H097,,,unknown,1,\n"
        "64100,Sirignano,AV,Campania,I756,,,unknown,1,\n",
        encoding="utf-8",
    )

    async def fake_probe(url: str):
        if "quadrelle" in url and "openweb/albo" in url:
            return (
                200,
                url,
                "<html><title>Albo Pretorio Online OpenWeb</title></html>",
            )
        if "halleyweb.com/c064100" in url:
            html = (
                "<html><title>Halleyweb Albo Pretorio - Pubblicazioni</title>"
                '<a href="/c064100/mc/mc_p_dettaglio.php?id_pubbl=1">Atto</a></html>'
            )
            return (200, url, html)
        return (404, url, "")

    store = TerritorialStore(tmp_path / "disc.db")
    engine = PortalDiscoveryEngine(max_concurrency=5, prober=fake_probe)
    rep = asyncio.run(
        engine.discover_from_csv(
            mapping_csv=csv_path,
            provincia="AV",
            update_csv=True,
            store=store,
        )
    )
    assert rep.checked == 2
    assert rep.discovered == 2
    targets = store.get_comuni_targets(provincia="AV", only_with_url=True)
    assert len(targets) == 2
    by_name = {t["nome_comune"]: t for t in targets}
    assert by_name["Quadrelle"]["scraper_adapter"] == "halley_adapter"
    assert by_name["Sirignano"]["scraper_adapter"] == "halleyweb_adapter"


def test_level0_multipage_pagination(tmp_path: Path):
    store = TerritorialStore(tmp_path / "l0_pages.db")
    with store._connect() as conn:
        conn.execute(
            (
                "INSERT INTO comuni (codice_istat, nome_comune, provincia, regione, is_active) "
                "VALUES ('064007', 'Avella', 'AV', 'Campania', 1)"
            )
        )

    page1 = """
    <html><body>
      <table><tr><td>01/07/2026</td><td>Determinazione n. 10/2026</td>
      <td>Affidamento lavori 1</td><td><a href="albo_dettagli_full.php?id=1">Vai</a></td></tr></table>
      <a rel="next" href="albo_pretorio_full.php?page=2">Successiva</a>
    </body></html>
    """
    page2 = """
    <html><body>
      <table><tr><td>02/07/2026</td><td>Determinazione n. 11/2026</td>
      <td>Affidamento lavori 2</td><td><a href="albo_dettagli_full.php?id=2">Vai</a></td></tr></table>
    </body></html>
    """

    async def fake_fetch(url: str) -> str:
        return page2 if "page=2" in url else page1

    harvester = Level0Harvester(
        store=store, max_pages=3, delay_per_domain=0.0, fetcher=fake_fetch
    )
    res = asyncio.run(
        harvester.harvest_targets(
            [
                ComuneTarget(
                    codice_istat="064007",
                    nome_comune="Avella",
                    provincia="AV",
                    regione="Campania",
                    url_albo_pretorio="https://servizi.comune.avella.av.it/openweb/albo/albo_pretorio_full.php",
                )
            ]
        )
    )
    assert res.comuni_ok == 1
    assert res.atti_seen >= 1
