"""
Architettura v2 di ingestion territoriale a 3 livelli (Regolatore / SupTech):

- Livello 0 (`level0_harvester`): raccolta asincrona multi-comune dei soli metadati
  (delta giornaliero, rate-limit per singolo dominio).
- Triage (`triage`): classificazione deterministica e auditabile su metadati
  (`L0_SKIP`, `L1_NATIVE`, `L2_PRIORITY`) per abbattere dell'80%+ i PDF da scaricare/OCR.
- Store Territoriale (`territorial_store`): persistenza unificata indicizzata per
  `codice_istat`, `provincia`, `regione` (SQLite WAL locale, schema portabile su PostgreSQL).
"""

from delibere_comunali.ingestion.level0_harvester import (
    ComuneTarget,
    HarvestResult,
    Level0Harvester,
    PerDomainRateLimiter,
)
from delibere_comunali.ingestion.territorial_store import TerritorialStore
from delibere_comunali.ingestion.triage import TriageDecision, TriageLevel, triage_atto

__all__ = [
    "ComuneTarget",
    "HarvestResult",
    "Level0Harvester",
    "PerDomainRateLimiter",
    "TerritorialStore",
    "TriageDecision",
    "TriageLevel",
    "triage_atto",
]
