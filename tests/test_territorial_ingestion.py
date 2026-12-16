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
