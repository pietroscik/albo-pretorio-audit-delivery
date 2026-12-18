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

