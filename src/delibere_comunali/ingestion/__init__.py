"""
Architettura v2 di ingestion territoriale a 3 livelli (Regolatore / SupTech):

- Livello 0 (`level0_harvester`): raccolta asincrona multi-comune dei soli metadati.
- Triage (`triage`): classificazione deterministica (`L0_SKIP`, `L1_NATIVE`, `L2_PRIORITY`).
- Livello 1 (`level1_worker`): download selettivo PDF, deduplica SHA-256, testo nativo
  e accodamento OCR mirato solo per atti scansionati `L2_PRIORITY`.
- Audit & KG Territoriale (`territorial_audit`): concentrazione fornitori multi-comune,
  smurfing cross-ente, anomalie IBAN/CIG e Knowledge Graph federato.
- Store Territoriale (`territorial_store`): SQLite WAL unificato (portabile su PostgreSQL).
"""

from delibere_comunali.ingestion.anac_importer import (
    AnacImportResult,
    import_anac_dataset,
)
from delibere_comunali.ingestion.document_classifier_v2 import (
    DocumentClassificationV2,
    classify_document_v2,
    extract_clean_oggetto,
    extract_iso_date,
)
from delibere_comunali.ingestion.level0_harvester import (
    ComuneTarget,
    HarvestResult,
    Level0Harvester,
    PerDomainRateLimiter,
)
from delibere_comunali.ingestion.level1_worker import (
    Level1BatchResult,
    Level1Worker,
    extract_structured_entities_fast,
    is_html_error_bytes,
    normalize_beneficiario,
)
from delibere_comunali.ingestion.level2_ocr_worker import (
    Level2BatchResult,
    Level2OCRWorker,
    select_target_page_indices,
)
from delibere_comunali.ingestion.local_importer import (
    LocalImportReport,
    import_local_data_dir,
)
from delibere_comunali.ingestion.portal_discovery import (
    DiscoveredPortal,
    DiscoveryReport,
    PortalDiscoveryEngine,
)
from delibere_comunali.ingestion.territorial_audit import (
    build_federated_knowledge_graph,
    classify_entity_role,
    run_territorial_audit,
)
from delibere_comunali.ingestion.territorial_store import TerritorialStore
from delibere_comunali.ingestion.triage import TriageDecision, TriageLevel, triage_atto

__all__ = [
    "AnacImportResult",
    "ComuneTarget",
    "DiscoveredPortal",
    "DiscoveryReport",
    "DocumentClassificationV2",
    "HarvestResult",
    "Level0Harvester",
    "Level1BatchResult",
    "Level1Worker",
    "Level2BatchResult",
    "Level2OCRWorker",
    "LocalImportReport",
    "PerDomainRateLimiter",
    "PortalDiscoveryEngine",
    "TerritorialStore",
    "TriageDecision",
    "TriageLevel",
    "build_federated_knowledge_graph",
    "classify_document_v2",
    "classify_entity_role",
    "extract_clean_oggetto",
    "extract_iso_date",
    "extract_structured_entities_fast",
    "import_anac_dataset",
    "import_local_data_dir",
    "is_html_error_bytes",
    "normalize_beneficiario",
    "run_territorial_audit",
    "select_target_page_indices",
    "triage_atto",
]
