"""
Unit tests for v2 Territorial Hybrid RAG:
- Section-aware chunking via DocumentSegmenter
- SQLite FTS5 BM25 exact-code retrieval (CIG, P.IVA, supplier, legal clauses)
- Reciprocal Rank Fusion (FTS5 + dense retriever)
- Territorial filtering (provincia / codice_istat) and auditable citations
"""

from pathlib import Path

from delibere_comunali.ingestion import TerritorialStore
from delibere_comunali.rag.territorial_rag import (
    TerritorialHybridRAG,
    chunk_document_by_sections,
)


def test_chunk_document_by_sections_preserves_logical_structure():
    sample = (
        "COMUNE DI AVELLA\n"
        "OGGETTO: Affidamento diretto manutenzione stradale.\n\n"
        "PREMESSO CHE è necessario intervenire con urgenza sulla viabilità.\n"
        "VISTO il D.Lgs. 36/2023 art. 50.\n\n"
        "DETERMINA\n"
        "1. Di affidare alla ditta Alfa Costruzioni P.IVA 02275820641 i lavori per € 25.000,00 CIG B1A2B3C4D5.\n\n"
        "VISTO DI REGOLARITA' CONTABILE\n"
        "Si attesta la copertura finanziaria sul capitolo 1045.\n"
    )
    chunks = chunk_document_by_sections(sample, max_chunk_chars=600, overlap=50)
    assert len(chunks) >= 1
    full_reconstructed = " ".join(c.text for c in chunks)
    assert "02275820641" in full_reconstructed
    assert "B1A2B3C4D5" in full_reconstructed


def test_territorial_hybrid_rag_exact_code_fts5_and_rrf_fusion(tmp_path: Path):
    store = TerritorialStore(tmp_path / "territorial.db")
    csv_file = tmp_path / "comuni.csv"
    csv_file.write_text(
        "codice_istat,nome_comune,provincia,regione,codice_belfiore,url_istituzionale,url_albo_pretorio,scraper_adapter,is_active,homepage_url\n"
        "064007,Avella,AV,Campania,A508,,https://avella.example.it/albo,halley_adapter,1,\n"
        "061022,Caserta,CE,Campania,B963,,https://caserta.example.it/albo,halley_adapter,1,\n",
        encoding="utf-8",
    )
    store.upsert_comuni_from_csv(csv_file)

    store.upsert_atti_batch(
        [
            {
                "atto_uid": "uid_av_1",
                "codice_istat": "064007",
                "nome_comune": "Avella",
                "provincia": "AV",
                "regione": "Campania",
                "numero_atto": "42",
                "data_pubblicazione": "2026-12-15",
                "tipologia": "Determinazione",
                "oggetto": "Affidamento diretto manutenzione",
                "dettaglio_url": "https://avella.example.it/albo/42",
                "triage_level": 2,
                "ingestion_status": "parsed_l1",
            },
            {
                "atto_uid": "uid_ce_1",
                "codice_istat": "061022",
                "nome_comune": "Caserta",
                "provincia": "CE",
                "regione": "Campania",
                "numero_atto": "99",
                "data_pubblicazione": "2026-12-15",
                "tipologia": "Determinazione",
                "oggetto": "Fornitura software gestione tributi",
                "dettaglio_url": "https://caserta.example.it/albo/99",
                "triage_level": 1,
                "ingestion_status": "parsed_l1",
            },
        ]
    )
    store.save_extraction_result(
        {
            "atto_uid": "uid_av_1",
            "codice_istat": "064007",
            "nome_comune": "Avella",
            "provincia": "AV",
            "regione": "Campania",
            "cig": "B1A2B3C4D5",
            "piva": "02275820641",
            "beneficiario_norm": "ALFA COSTRUZIONI",
            "importo_max": 25000.0,
            "importi": [25000.0],
        }
    )

    def mock_dense_retriever(query, scope, limit):
        return [
            {
                "atto_uid": "uid_av_1",
                "chunk_index": 0,
                "nome_comune": "Avella",
                "provincia": "AV",
                "snippet": "Affidamento diretto lavori stradali",
            }
        ]

    rag = TerritorialHybridRAG(store=store, dense_retriever=mock_dense_retriever)
    n1 = rag.index_act_text(
        atto_uid="uid_av_1",
        codice_istat="064007",
        provincia="AV",
        regione="Campania",
        text="DETERMINA affidamento diretto a Alfa Costruzioni P.IVA 02275820641 CIG B1A2B3C4D5 per € 25.000,00.",
    )
    n2 = rag.index_act_text(
        atto_uid="uid_ce_1",
        codice_istat="061022",
        provincia="CE",
        regione="Campania",
        text="DETERMINA fornitura software tributi per il Comune di Caserta.",
    )
    assert n1 >= 1 and n2 >= 1

    # 1. Exact CIG + P.IVA retrieval with RRF boost (both fts5 and dense)
    hits = rag.search("B1A2B3C4D5 02275820641", provincia="AV", limit=5)
    assert len(hits) >= 1
    top = hits[0]
    assert top["atto_uid"] == "uid_av_1"
    assert top["cig"] == "B1A2B3C4D5"
    assert top["piva"] == "02275820641"
    assert "fts5" in top["retrieval_sources"]
    assert "dense" in top["retrieval_sources"]

    # 2. Territorial scope filter isolates Caserta (CE) from Avella (AV)
    ce_hits = rag.search("software tributi", provincia="CE", limit=5)
    assert any(h["atto_uid"] == "uid_ce_1" for h in ce_hits)
    av_only = TerritorialHybridRAG(store=store).search("software tributi", provincia="AV", limit=5)
    assert av_only == []
