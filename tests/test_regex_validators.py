"""
Unit tests for hardened regex patterns and deterministic Italian validators
(CIG/CUP anti-false-positive, Italian P.IVA Luhn checksum, ISO 13616 MOD-97 IBAN,
CF extraction, and P.IVA-keyed cross-entity territorial audit).
"""

from pathlib import Path

from delibere_comunali.ingestion import (
    TerritorialStore,
    build_federated_knowledge_graph,
    extract_structured_entities_fast,
    run_territorial_audit,
)
from delibere_comunali.patterns.albo_patterns import (
    RX_CIG,
    RX_CUP,
    extract_valid_cf,
    extract_valid_iban,
    extract_valid_piva,
    is_valid_iban,
    is_valid_italian_piva,
)


def test_rx_cig_rejects_alpha_words_and_accepts_bdncp_cigs():
    # Rejects 10-letter Italian words like "ATTRIBUITO"
    assert RX_CIG.search("CIG ATTRIBUITO ai sensi di legge") is None
    # Accepts legacy Z-CIG and 2024+ BDNCP B-CIG
    m1 = RX_CIG.search("CIG: Z123456789")
    m2 = RX_CIG.search("C.I.G. n. B1A2B3C4D5")
    assert m1 and m1.group(1) == "Z123456789"
    assert m2 and m2.group(1) == "B1A2B3C4D5"


def test_rx_cup_requires_digits():
    assert RX_CUP.search("CUP AMMINISTRATIVO") is None
    m = RX_CUP.search("CUP: A12B34567890123")
    assert m and m.group(1) == "A12B34567890123"


def test_italian_piva_checksum_validator():
    # Real valid Italian P.IVAs (checksum verified)
    assert is_valid_italian_piva("02275820641") is True
    assert is_valid_italian_piva("00956540942") is True
    # Invalid checksum (last digit altered) and all-zeros
    assert is_valid_italian_piva("02275820640") is False
    assert is_valid_italian_piva("00000000000") is False
    assert is_valid_italian_piva("12345") is False


def test_iban_mod97_validator_and_extractor():
    assert is_valid_iban("IT60X0542811101000000123456") is True
    assert is_valid_iban("IT60 X054 2811 1010 0000 0123 456") is True
    # Corrupted check digit (OCR damage)
    assert is_valid_iban("IT99X0542811101000000123456") is False
    assert extract_valid_iban("Pagamento su IT99X0542811101000000123456 o IT60X0542811101000000123456") == "IT60X0542811101000000123456"


def test_extract_valid_piva_and_cf():
    text = "Ditta Alfa S.r.l. P.IVA 02275820641 C.F. RSSMRA80A01F205X"
    assert extract_valid_piva(text) == "02275820641"
    assert extract_valid_cf(text) == "RSSMRA80A01F205X"

    ent = extract_structured_entities_fast(text + " CIG B1A2B3C4D5 IBAN IT60X0542811101000000123456")
    assert ent["piva"] == "02275820641"
    assert ent["cf"] == "RSSMRA80A01F205X"
    assert ent["cig"] == "B1A2B3C4D5"
    assert ent["iban"] == "IT60X0542811101000000123456"


def test_cross_entity_audit_matches_same_piva_even_with_different_supplier_names(tmp_path: Path):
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
            {"atto_uid": "p1", "codice_istat": "064007", "nome_comune": "Avella", "provincia": "AV", "regione": "Campania", "triage_level": 2, "ingestion_status": "queued_l2"},
            {"atto_uid": "p2", "codice_istat": "064008", "nome_comune": "Baiano", "provincia": "AV", "regione": "Campania", "triage_level": 2, "ingestion_status": "queued_l2"},
        ]
    )
    # Same P.IVA across 2 municipalities with slightly different company name strings!
    store.save_extraction_result(
        {"atto_uid": "p1", "codice_istat": "064007", "nome_comune": "Avella", "provincia": "AV", "regione": "Campania", "piva": "02275820641", "beneficiario_norm": "ALFA COSTRUZIONI", "cig": "B111111111", "importo_max": 25000.0, "importi": [25000.0]}
    )
    store.save_extraction_result(
        {"atto_uid": "p2", "codice_istat": "064008", "nome_comune": "Baiano", "provincia": "AV", "regione": "Campania", "piva": "02275820641", "beneficiario_norm": "ALFA COSTR SRL UNIP", "cig": "B222222222", "importo_max": 25000.0, "importi": [25000.0]}
    )

    report = run_territorial_audit(store, provincia="AV", sotto_soglia_threshold=40000.0)
    assert len(report["cross_entity_suppliers"]) == 1
    sup = report["cross_entity_suppliers"][0]
    assert sup["piva"] == "02275820641"
    assert sup["comuni_count"] == 2
    assert sup["total_spend"] == 50000.0
    assert len(sup["denominazioni_osservate"]) == 2
    assert len(report["cross_entity_smurfing_alerts"]) == 1

    kg = build_federated_knowledge_graph(store, provincia="AV")
    assert kg["stats"]["piva_count"] == 1


def test_tabular_euro_amounts_in_visto_contabile():
    """Tabular amounts like '€ 2.069,18' and '15.085,20 €' without trailing prepositions must be extracted."""
    from delibere_comunali.patterns.albo_patterns import extract_importi

    sample = (
        "N. Impegno Definitivo Importo Impegno N. Sub-impegno "
        "330 € 2.069,18 0 € 0,00 € 0,00 Creditore Denominazione: SO.GE.R.T. "
        "Altro importo tabellare 15.085,20 € e EUR 4.250,00."
    )
    vals = extract_importi(sample, doc_type="unknown")
    assert 2069.18 in vals
    assert 15085.2 in vals
    assert 4250.0 in vals

