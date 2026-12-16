"""
Motore di Triage deterministico e auditabile sui soli metadati (Livello 0).

Classifica ogni atto prima del download del PDF per concentrare banda,
storage, CPU (OCR) e token LLM esclusivamente sugli atti di interesse del
regolatore (spesa, appalti, affidamenti, incarichi, varianti, bilanci).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import IntEnum
from typing import List


class TriageLevel(IntEnum):
    L0_SKIP = 0       # Nessun download PDF (atti anagrafici, manifesti, turni, ecc.)
    L1_NATIVE = 1     # Download selettivo + estrazione testo nativo (pypdfium2)
    L2_PRIORITY = 2   # Alta priorità regolatore (download + OCR/LLM se testo mancante)


@dataclass(frozen=True)
class TriageDecision:
    level: TriageLevel
    score: int
    reasons: List[str]

    @property
    def ingestion_status(self) -> str:
        if self.level == TriageLevel.L0_SKIP:
            return "skipped"
        if self.level == TriageLevel.L2_PRIORITY:
            return "queued_l2"
        return "queued_l1"

    @property
    def reason_summary(self) -> str:
        return " | ".join(self.reasons) if self.reasons else "default"


# Pattern ad alto rischio per il regolatore (Livello 2 — priorità massima)
_L2_PATTERNS = [
    (re.compile(r"\baffidamento\s+dirett[oa]\b", re.I), 40, "affidamento_diretto"),
    (re.compile(r"\bsomma\s+urgenza\b", re.I), 45, "somma_urgenza"),
    (re.compile(r"\bproroga\s+tecnic[ao]\b", re.I), 40, "proroga_tecnica"),
    (re.compile(r"\bvariante\s+in\s+corso\s+d['’]opera\b|\bperizia\s+di\s+variante\b", re.I), 40, "variante_opera"),
    (re.compile(r"\bincaric[ohi]\s+(?:estern[oi]|professional[ei]|legale)\b", re.I), 35, "incarico_esterno"),
    (re.compile(r"\bpnrr\b|\bnext\s*generation\b", re.I), 35, "fondi_pnrr"),
    (re.compile(r"\bdebito\s+fuori\s+bilancio\b|\bdebiti\s+fuori\s+bilancio\b", re.I), 45, "debito_fuori_bilancio"),
    (re.compile(r"\btransazione\b|\baccordo\s+bonario\b", re.I), 35, "transazione"),
]

# Pattern di rilevanza contabile/contrattuale standard (Livello 1)
_L1_PATTERNS = [
    (re.compile(r"\bdetermina(?:zione)?\b", re.I), 25, "determinazione"),
    (re.compile(r"\bdelibera(?:zione)?\b", re.I), 20, "delibera"),
    (re.compile(r"\bimpegno\s+di\s+spesa\b|\bliquidazione\b|\baccertamento\b", re.I), 30, "atto_contabile"),
    (re.compile(r"\baggiudicazione\b|\bbando\s+di\s+gara\b|\bappalto\b|\bsubappalto\b", re.I), 30, "gara_appalto"),
    (re.compile(r"\bfornitura\b|\blavori\s+di\b|\bmanutenzione\b|\bservizio\s+di\b", re.I), 20, "acquisto_lavori"),
    (re.compile(r"\bbilancio\b|\brendiconto\b|\bvariazione\s+di\s+bilancio\b|\bdup\b", re.I), 25, "bilancio"),
    (re.compile(r"\bc\.?i\.?g\.?\s*[:\-]?\s*[a-z0-9]{10}\b|\bc\.?u\.?p\.?\b", re.I), 30, "codice_cig_cup"),
    (re.compile(r"\bcontributo\b|\bsovvenzione\b|\bconcessione\b|\bconvenzione\b", re.I), 20, "contributo_convenzione"),
]

# Pattern rumorosi non rilevanti per audit economico/procedurale (Livello 0 — skip)
_SKIP_PATTERNS = [
    (re.compile(r"\bpubblicazione\s+di\s+matrimonio\b|\bmatrimoni[oa]\b", re.I), "pubblicazione_matrimonio"),
    (re.compile(r"\blista\s+di\s+leva\b|\bleva\s+militare\b", re.I), "leva_militare"),
    (re.compile(r"\bliste\s+elettorali\b|\brevisione\s+.*elettoral|\bseggi\s+elettoral|\breferendum\b|\baire\b", re.I), "adempimento_elettorale"),
    (re.compile(r"\bturn[oi]\s+di\s+reperibilit", re.I), "turno_reperibilita"),
    (re.compile(r"\bcambio\s+(?:nome|cognome)\b|\bnotifica\s+per\s+pubblici\s+proclami\b", re.I), "atto_anagrafico"),
    (re.compile(r"\bverbale\s+di\s+pubblicazione\b|\bmanifesto\b", re.I), "manifesto_verbale_pubblicazione"),
    (re.compile(r"\bchiusura\s+al\s+traffico\b|\bdivieto\s+di\s+sosta\b|\bsenso\s+unico\b", re.I), "viabilita_ordinaria"),
]


def triage_atto(
    tipologia: str = "",
    oggetto: str = "",
    has_attachments: bool = True,
    filename_hint: str = "",
) -> TriageDecision:
    """
    Valuta un atto dai soli metadati (inclusi eventuali nomi file/URL allegati)
    e assegna il livello di ingestion:
    - `L0_SKIP` (0): escluso dal download PDF
    - `L1_NATIVE` (1): coda download + testo nativo
    - `L2_PRIORITY` (2): coda prioritaria (con fallback OCR/LLM)
    """
    clean_ogg = "" if (oggetto or "").strip().lower() in ("vai", "dettaglio", "visualizza") else (oggetto or "")
    # Normalizza underscore/trattini nei nomi file (es. DeterminadiImpegno_Copia -> determinadiimpegno copia)
    clean_hint = re.sub(r"[_\-/]+", " ", filename_hint or "")
    text = f"{tipologia or ''} {clean_ogg} {clean_hint}".strip()
    if not text:
        return TriageDecision(level=TriageLevel.L0_SKIP, score=0, reasons=["metadati_vuoti"])

    reasons: List[str] = []
    score = 0

    # 1. Verifica segnali L2 (alta priorità regolatore)
    has_l2 = False
    for rx, weight, label in _L2_PATTERNS:
        if rx.search(text):
            has_l2 = True
            score += weight
            reasons.append(label)

    # 2. Verifica segnali L1 (spesa / gare / delibere / determine)
    for rx, weight, label in _L1_PATTERNS:
        if rx.search(text):
            score += weight
            reasons.append(label)

    # 3. Se non ci sono segnali L2/L1 forti, applica filtro SKIP su atti rumorosi
    if not has_l2 and score < 25:
        for rx, label in _SKIP_PATTERNS:
            if rx.search(text):
                return TriageDecision(level=TriageLevel.L0_SKIP, score=0, reasons=[f"skip:{label}"])

    score = min(score, 100)

    if not has_attachments and not has_l2:
        return TriageDecision(
            level=TriageLevel.L0_SKIP,
            score=score,
            reasons=reasons + ["senza_allegati"],
        )

    if has_l2:
        return TriageDecision(level=TriageLevel.L2_PRIORITY, score=max(score, 60), reasons=reasons)
    if score >= 20:
        return TriageDecision(level=TriageLevel.L1_NATIVE, score=score, reasons=reasons)

    return TriageDecision(level=TriageLevel.L0_SKIP, score=score, reasons=reasons or ["bassa_rilevanza"])
