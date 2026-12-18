"""
Unit tests for Control Room helpers (`control_room_helpers.py`) and structural
checks on `app_control_room.py`:
- Cross-platform Windows/WSL PDF path resolution
- Multi-municipality discovery (skips legacy `albo_download` & empty dirs)
- Multi-municipality benchmarking aggregation from TerritorialStore
- Interactive Plotly network graph data builder (highlights cross-entity P.IVA)
- v2 SQLite fallback loader for single-municipality tabs
- Every navigation menu entry in `app_control_room.py` has a matching branch
"""

from pathlib import Path

from delibere_comunali.ingestion import (
    TerritorialStore,
    build_federated_knowledge_graph,
    import_local_data_dir,
)
from delibere_comunali.web.control_room_helpers import (
    build_plotly_network_data,
    compute_municipality_benchmarks,
    discover_available_enti,
    load_ente_rows_from_store,
    resolve_pdf_path,
)


def test_resolve_pdf_path_handles_windows_paths_on_linux(tmp_path: Path):
    base = tmp_path / "data" / "avella" / "albo_download"
    (base / "pdf").mkdir(parents=True)
    real_pdf = base / "pdf" / "Determinazione_42.pdf"
    real_pdf.write_bytes(b"%PDF-1.4 test")

    # Simulate legacy CSV containing Windows C:\ path on Linux/WSL
    resolved = resolve_pdf_path(
        raw_path=r"C:\Users\39329\albo-pretorio-audit-delivery\data\avella\albo_download\pdf\Determinazione_42.pdf",
        pdf_name="Determinazione_42.pdf",
        base_path=base,
    )
    assert resolved == real_pdf
    assert resolve_pdf_path("", "missing.pdf", base) is None


def test_discover_enti_benchmarks_graph_and_v2_fallback(tmp_path: Path):
    data_dir = tmp_path / "data"
    # Legacy root `albo_download` and empty `sperone` must be skipped
    (data_dir / "albo_download").mkdir(parents=True)
    (data_dir / "sperone").mkdir(parents=True)

    # Real municipalities: avella & baiano sharing a P.IVA
    for ente, istat, txt in [
        (
            "avella",
            "64007",
            "DETERMINA affidamento IRPINIAMBIENTE S.P.A. P.IVA 02626510644 CIG B111111111 € 25.000,00",
        ),
        (
            "baiano",
            "64010",
            "DETERMINA liquidazione IRPINIAMBIENTE S.P.A. P.IVA 02626510644 CIG B222222222 € 30.000,00",
        ),
    ]:
        tdir = data_dir / ente / "albo_download" / "texts"
        tdir.mkdir(parents=True)
        (tdir / "Determinazione_1.txt").write_text(txt, encoding="utf-8")

    (data_dir / "mappatura_comuni_integrata.csv").write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "64007,Avella,AV,Campania,A508,,https://avella.example.it/albo,halley_adapter,1,\n"
        "64010,Baiano,AV,Campania,A580,,https://baiano.example.it/albo,halley_adapter,1,\n",
        encoding="utf-8",
    )

    db_path = data_dir / "territorial.db"
    store = TerritorialStore(db_path=db_path)
    import_local_data_dir(store=store, data_dir=data_dir, mapping_csv=data_dir / "mappatura_comuni_integrata.csv", index_fts=False)

    enti = discover_available_enti(data_dir=data_dir, db_path=db_path)
    assert "avella" in enti and "baiano" in enti
    assert "albo_download" not in enti
    assert "sperone" not in enti

    # Benchmarking
    bench = compute_municipality_benchmarks(store, provincia="AV")
    assert len(bench) == 2
    assert bench[0]["Spesa Estratta (€)"] == 30000.0
    assert bench[0]["Fornitori P.IVA Unici"] == 1

    # Interactive Knowledge Graph (suppliers_only highlights cross-entity P.IVA)
    fed_kg = build_federated_knowledge_graph(store, provincia="AV")
    net_sup = build_plotly_network_data(fed_kg, mode="suppliers_only")
    assert "piva:02626510644" in net_sup["nodes"]
    assert net_sup["nodes"]["piva:02626510644"]["cross_entity"] is True
    assert len(net_sup["edges"]) == 2
    assert len(net_sup["positions"]) == len(net_sup["nodes"])

    net_full = build_plotly_network_data(fed_kg, mode="full")
    assert len(net_full["nodes"]) >= 5

    # v2 fallback loader for single-entity views
    rows_avella = load_ente_rows_from_store(db_path, "avella")
    assert len(rows_avella) == 1
    assert rows_avella[0]["piva_beneficiario"] == "02626510644"
    assert rows_avella[0]["importo_clean"] == 25000.0


def test_every_control_room_menu_item_has_handler():
    repo_root = Path(__file__).resolve().parent.parent
    src = (repo_root / "src/delibere_comunali/cli/app_control_room.py").read_text(encoding="utf-8")
    expected_views = [
        "🌍 Osservatorio Territoriale (v2)",
        "📈 Benchmarking Comuni",
        "🕸️ Knowledge Graph Relazionale",
        "📊 Dashboard Direzionale",
        "🔎 Esploratore Atti (Audit)",
        "💬 Assistente RAG (IA)",
        "🕵️ Analisi Antifrode & Anomalie",
        "🕵️ Audit HITL & Validazione",
        "⚙️ Intelligence & Manutenzione",
    ]
    for view in expected_views:
        assert f'menu == "{view}"' in src, f"Missing handler for Control Room view: {view}"


def test_build_evidentiary_dossier_html():
    from delibere_comunali.web.control_room_helpers import build_evidentiary_dossier_html

    html = build_evidentiary_dossier_html(
        title="Dossier CIG 7584472849",
        subtitle="Comune di Avella",
        summary_kpis={"Importo Netto": "€ 41,244.97", "Atti": 6},
        atti_rows=[
            {
                "atto_uid": "u1",
                "nome_comune": "Avella",
                "data_pubblicazione": "2026-07-20",
                "tipologia": "Determinazione",
                "cig": "7584472849",
                "piva": "02275820641",
                "importo_max": 41244.97,
                "oggetto": "Servizio vigilanza",
                "pdf_sha256": "abcdef1234567890",
                "dettaglio_url": "https://servizi.comune.avella.av.it/openweb/albo/albo_dettagli.php?id=1",
            }
        ],
    )
    assert "<!DOCTYPE html>" in html
    assert "Dossier CIG 7584472849" in html
    assert "Impronta Dossier SHA-256" in html
    assert "abcdef1234567890" in html
    assert "41,244.97" in html


def test_net_spend_benchmark_dedup_and_cross_entity_graph(tmp_path: Path):
    db_path = tmp_path / "territorial.db"
    csv_path = tmp_path / "comuni.csv"
    csv_path.write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "064007,Avella,AV,Campania,A508,,https://avella.example.it/albo,halley_adapter,1,\n"
        "064010,Baiano,AV,Campania,A580,,https://baiano.example.it/albo,halley_adapter,1,\n"
        "064100,Sirignano,AV,Campania,I756,,https://sirignano.example.it/albo,halley_adapter,1,\n",
        encoding="utf-8",
    )
    store = TerritorialStore(db_path=db_path)
    store.upsert_comuni_from_csv(csv_path)
    store.upsert_atti_batch([
        {"atto_uid": "u1", "codice_istat": "064007", "nome_comune": "Avella", "provincia": "AV", "regione": "Campania", "oggetto": "Affidamento rifiuti", "dettaglio_url": "https://a/1"},
        {"atto_uid": "u2", "codice_istat": "064007", "nome_comune": "Avella", "provincia": "AV", "regione": "Campania", "oggetto": "Liquidazione rifiuti", "dettaglio_url": "https://a/2"},
        {"atto_uid": "u3", "codice_istat": "064007", "nome_comune": "Avella", "provincia": "AV", "regione": "Campania", "oggetto": "Fondo nazionale PNRR", "dettaglio_url": "https://a/3"},
        {"atto_uid": "u4", "codice_istat": "064007", "nome_comune": "Avella", "provincia": "AV", "regione": "Campania", "oggetto": "Fornitura locale", "dettaglio_url": "https://a/4"},
        {"atto_uid": "u5", "codice_istat": "064010", "nome_comune": "Baiano", "provincia": "AV", "regione": "Campania", "oggetto": "Rifiuti Baiano", "dettaglio_url": "https://b/1"},
        {"atto_uid": "u6", "codice_istat": "064100", "nome_comune": "Sirignano", "provincia": "AV", "regione": "Campania", "oggetto": "Avviso generico", "dettaglio_url": "https://s/1"},
        {"atto_uid": "u7", "codice_istat": "064007", "nome_comune": "Avella", "provincia": "AV", "regione": "Campania", "oggetto": "Relazione stato patrimoniale 2025", "dettaglio_url": "https://a/7"},
        {"atto_uid": "u8", "codice_istat": "064007", "nome_comune": "Avella", "provincia": "AV", "regione": "Campania", "oggetto": "Delibera Giunta rifiuti senza CIG", "dettaglio_url": "https://a/8"},
    ])
    # Same CIG on u1 and u2 (€25k each -> net €25k); u3 €120M outlier; u7 balance sheet €13M; u8 non-CIG dup of u1 €25k
    for row in [
        {"atto_uid": "u1", "codice_istat": "064007", "provincia": "AV", "regione": "Campania", "cig": "B111111111", "piva": "02626510644", "beneficiario_norm": "IRPINIAMBIENTE", "importo_max": 25000.0, "pdf_sha256": "sha1"},
        {"atto_uid": "u2", "codice_istat": "064007", "provincia": "AV", "regione": "Campania", "cig": "B111111111", "piva": "02626510644", "beneficiario_norm": "IRPINIAMBIENTE", "importo_max": 25000.0, "pdf_sha256": "sha2"},
        {"atto_uid": "u3", "codice_istat": "064007", "provincia": "AV", "regione": "Campania", "cig": "B999999999", "piva": "", "beneficiario_norm": "", "importo_max": 120_000_000.0, "pdf_sha256": "sha3"},
        {"atto_uid": "u4", "codice_istat": "064007", "provincia": "AV", "regione": "Campania", "cig": "B333333333", "piva": "09999999999", "beneficiario_norm": "DITTA LOCALE", "importo_max": 5000.0, "pdf_sha256": "sha4"},
        {"atto_uid": "u5", "codice_istat": "064010", "provincia": "AV", "regione": "Campania", "cig": "B222222222", "piva": "02626510644", "beneficiario_norm": "IRPINIAMBIENTE", "importo_max": 30000.0, "pdf_sha256": "sha5"},
        {"atto_uid": "u6", "codice_istat": "064100", "provincia": "AV", "regione": "Campania", "cig": "", "piva": "", "beneficiario_norm": "", "importo_max": 0.0, "pdf_sha256": "sha6"},
        {"atto_uid": "u7", "codice_istat": "064007", "provincia": "AV", "regione": "Campania", "cig": "", "piva": "", "beneficiario_norm": "", "importo_max": 13_000_000.0, "pdf_sha256": "sha7"},
        {"atto_uid": "u8", "codice_istat": "064007", "provincia": "AV", "regione": "Campania", "cig": "", "piva": "02626510644", "beneficiario_norm": "IRPINIAMBIENTE", "importo_max": 25000.0, "pdf_sha256": "sha8"},
    ]:
        store.save_extraction_result(row)

    bench = {row["Comune"]: row for row in compute_municipality_benchmarks(store, provincia="AV")}
    # Avella net spend = €25k (CIG B111111111 deduped) + €5k (CIG B333333333), ignoring €120M outlier
    assert bench["Avella"]["Spesa Estratta (€)"] == 30000.0
    assert bench["Baiano"]["Spesa Estratta (€)"] == 30000.0

    fed_kg = build_federated_knowledge_graph(store, provincia="AV")
    # Default include_isolated=False hides Sirignano (no suppliers)
    net_sup = build_plotly_network_data(fed_kg, mode="suppliers_only", include_isolated=False)
    assert "comune:064100" not in net_sup["nodes"]
    assert "comune:064007" in net_sup["nodes"]

    net_iso = build_plotly_network_data(fed_kg, mode="suppliers_only", include_isolated=True)
    assert "comune:064100" in net_iso["nodes"]

    # cross_entity_only keeps only shared P.IVA 02626510644 and its 2 Comuni
    net_cross = build_plotly_network_data(fed_kg, mode="cross_entity_only", include_isolated=False)
    assert "piva:02626510644" in net_cross["nodes"]
    assert "piva:09999999999" not in net_cross["nodes"]
    assert "comune:064100" not in net_cross["nodes"]
    assert len(net_cross["edges"]) == 2

    # mode='full' under a tight max_nodes cap must still keep connected Atto hubs (never 0 edges)
    net_full_tight = build_plotly_network_data(fed_kg, mode="full", max_nodes=8)
    assert len(net_full_tight["nodes"]) <= 8
    assert len(net_full_tight["edges"]) > 0



