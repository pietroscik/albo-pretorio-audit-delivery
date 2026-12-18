"""
Unit tests for `import_local_data_dir`:
- Auto-discovers multiple `data/<comune>/albo_download/` directories
- Resolves ISTAT codes from mapping CSV and falls back safely on unknown local names
- Extracts validated P.IVA/CF/IBAN/CIG from local `texts/*.txt`
- Indexes into SQLite FTS5 and enables immediate cross-entity territorial audit
"""

from pathlib import Path

from delibere_comunali.ingestion import (
    TerritorialStore,
    import_local_data_dir,
    run_territorial_audit,
)
from delibere_comunali.rag.territorial_rag import TerritorialHybridRAG


def test_import_local_data_dir_multi_municipality_end_to_end(tmp_path: Path):
    mapping_csv = tmp_path / "mappatura.csv"
    mapping_csv.write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "64007,Avella,AV,Campania,A508,,https://avella.example.it/albo,halley_adapter,1,\n"
        "64008,Baiano,AV,Campania,A580,,https://baiano.example.it/albo,halley_adapter,1,\n",
        encoding="utf-8",
    )

    data_dir = tmp_path / "data"
    # Ente 1: Avella
    av_albo = data_dir / "avella" / "albo_download"
    (av_albo / "texts").mkdir(parents=True)
    (av_albo / "albo_metadati.csv").write_text(
        "numero,data_pubblicazione,tipologia,oggetto,dettaglio_url,allegati\n"
        "10,2026-12-10,Determinazione,Affidamento diretto lavori,https://avella.example.it/10,\n",
        encoding="utf-8",
    )
    (av_albo / "texts" / "Determinazione_10.txt").write_text(
        "DETERMINA affidamento diretto a Ditta Alfa Costruzioni S.R.L. "
        "P.IVA 02275820641 CIG B111111111 per l'importo di € 25.000,00.",
        encoding="utf-8",
    )

    # Ente 2: Baiano (stessa P.IVA con ragione sociale abbreviata -> smurfing cross-ente!)
    ba_albo = data_dir / "baiano" / "albo_download"
    (ba_albo / "texts").mkdir(parents=True)
    (ba_albo / "texts" / "Determinazione_22.txt").write_text(
        "DETERMINA liquidazione alla ditta Alfa Costr S.r.l. "
        "P.IVA 02275820641 CIG B222222222 per l'importo di € 25.000,00.",
        encoding="utf-8",
    )

    # Ente 3: Ente locale non presente nel CSV (deve creare fallback senza errori FK)
    unk_albo = data_dir / "ente_pilota_custom" / "albo_download"
    (unk_albo / "texts").mkdir(parents=True)
    (unk_albo / "texts" / "Delibera_1.txt").write_text(
        "DELIBERA di approvazione regolamento comunale.",
        encoding="utf-8",
    )

    store = TerritorialStore(tmp_path / "territorial.db")
    rep = import_local_data_dir(
        store=store,
        data_dir=data_dir,
        mapping_csv=mapping_csv,
        index_fts=True,
    )

    assert rep.enti_found == 3
    assert rep.enti_imported == 3
    assert rep.metadati_rows == 1
    assert rep.texts_extracted == 3
    assert rep.fts_chunks_indexed >= 3

    # Verifica audit cross-ente immediato su AV
    audit = run_territorial_audit(store, provincia="AV", sotto_soglia_threshold=40000.0)
    assert len(audit["cross_entity_suppliers"]) == 1
    assert audit["cross_entity_suppliers"][0]["piva"] == "02275820641"
    assert audit["cross_entity_suppliers"][0]["comuni_count"] == 2
    assert len(audit["cross_entity_smurfing_alerts"]) == 1

    # Verifica ricerca FTS5 immediata
    rag = TerritorialHybridRAG(store=store)
    hits = rag.search("02275820641", provincia="AV", limit=5)
    assert len(hits) == 2


def test_local_importer_skips_legacy_albo_download_and_html_stubs(tmp_path: Path):
    data_dir = tmp_path / "data"
    # Legacy root `data/albo_download/` deve essere ignorata come finto comune
    legacy = data_dir / "albo_download"
    legacy.mkdir(parents=True)
    (legacy / "albo_metadati.csv").write_text("numero,oggetto\n1,Legacy\n", encoding="utf-8")

    # Comune valido con 1 testo reale + 1 HTML error stub OpenWeb
    av_texts = data_dir / "avella" / "albo_download" / "texts"
    av_texts.mkdir(parents=True)
    (av_texts / "atto_01_VistoContabile_1.txt").write_text(
        "VISTO CONTABILE Impegno 330 € 2.069,18 CIG 9318326DDD P.IVA 01430581213",
        encoding="utf-8",
    )
    (av_texts / "Altro_02_stub.txt").write_text(
        'servizi.comune.avella.av.it Per la completa fruizione del sito si devono abilitare i JavaScript. var openweb_csrf = "abc";',
        encoding="utf-8",
    )

    store = TerritorialStore(tmp_path / "t.db")
    rep = import_local_data_dir(store=store, data_dir=data_dir, mapping_csv=None, index_fts=False)
    assert rep.enti_found == 1
    assert "Albo Download" not in rep.per_ente
    assert rep.texts_extracted == 1


def test_io_chain_optimizations_mapping_autodiscovery_and_audit_precision(tmp_path: Path, monkeypatch):
    from delibere_comunali.ingestion.level1_worker import normalize_beneficiario

    monkeypatch.chdir(tmp_path)

    # 1. Beneficiary noise & trailing purpose clauses cleaned
    assert normalize_beneficiario("IL RESPONSABILE DEL SERVIZIO") == ""
    assert normalize_beneficiario("RIBASSO NELLA MISURA DEL 5") == ""
    assert (
        normalize_beneficiario("EUROPRINT PER ACQUISTO SCHEDE DI FAMIGLIA PER UFFICIO ANAGRAFE")
        == "EUROPRINT"
    )

    # 2. Auto-discovery of data/mappatura_comuni_integrata.csv + duplicate 'unknown' guard
    data_dir = tmp_path / "data"
    (data_dir / "avella" / "albo_download" / "texts").mkdir(parents=True)
    (data_dir / "mappatura_comuni_integrata.csv").write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "64007,Avella,AV,Campania,A508,,https://avella.example.it/albo,halley_adapter,1,\n"
        "64007,Avella,AV,Campania,A508,,,unknown,1,\n",
        encoding="utf-8",
    )
    (data_dir / "avella" / "albo_download" / "texts" / "Altro_Relazione_stato_patrimoniale_2025.txt").write_text(
        "RELAZIONE STATO PATRIMONIALE 2025 totale € 1.250.000,00",
        encoding="utf-8",
    )

    store = TerritorialStore(tmp_path / "opt.db")
    rep = import_local_data_dir(
        store=store,
        data_dir=data_dir,
        mapping_csv="mappatura_comuni_integrata.csv",  # not in CWD -> auto-resolved inside data_dir
        index_fts=True,
    )
    assert rep.per_ente["Avella"]["codice_istat"] == "064007"
    assert rep.per_ente["Avella"]["provincia"] == "AV"

    # Duplicate 'unknown' row must NOT overwrite valid halley_adapter
    targets = store.get_comuni_targets(provincia="AV")
    assert len(targets) == 1
    assert targets[0]["scraper_adapter"] == "halley_adapter"

    # Non-procurement act (stato patrimoniale) must NOT trigger missing_cig_alerts
    audit = run_territorial_audit(store, provincia="AV")
    assert audit["missing_cig_alerts"] == []


