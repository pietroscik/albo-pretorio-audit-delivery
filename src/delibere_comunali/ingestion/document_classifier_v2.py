"""
Classificatore deterministico v2 content-aware & rilevatore Documenti Chiave
per l'Osservatorio Territoriale RegTech/SupTech.

Supera la classificazione basata sul solo nome file (`atto_02_...` -> vuoto nel 39%
dei documenti reali) combinando intestazione testuale, pattern normativi/contabili,
nome file e metadati di albo in < 0,2 ms per atto.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from delibere_comunali.patterns.albo_patterns import RX_OGGETTO

# Regex di estrazione oggetto aggiuntive per documenti reali senza etichetta "OGGETTO:"
RX_DESCRIZIONE_IMPEGNO = re.compile(
    r"Descrizione\s+Impegno\s*[:\-]\s*(.+?)(?=\s+(?:CIG\s*[:\-]|CUP\s*[:\-]|Descrizione\s+Capitolo|Vincolo\s+Bilancio|Piano\s+Finanziario)|$)",
    re.IGNORECASE | re.DOTALL,
)
RX_TED_GARA = re.compile(
    r"(?:Gara\s+Italia\s*[–\-]\s*|PROCEDURA\s+APERTA\s+per\s+)(.+?)(?=\s+(?:OJ\s+S\b|CIG\b|CUP\b|con\s+il\s+criterio)|$)",
    re.IGNORECASE | re.DOTALL,
)
RX_DATE_FNAME = re.compile(r"_(\d{2})(\d{2})(20\d{2})(?:_|$)")
RX_DATE_TEXT = re.compile(
    r"(?:Data\s+Atto|Data\s+Proposta|del)\s*[:\-]?\s*(\d{2})[/\-.](\d{2})[/\-.](20\d{2})\b",
    re.IGNORECASE,
)

# Regole ordinate per priorità (dalla più specifica alla più generale)
_DOC_TYPE_RULES = [
    (
        "Stato Civile / Matrimonio",
        re.compile(
            r"\b(?:pubblicazione\s+di\s+matrimonio|verbale\s+di\s+pubblicazione.*s\s*p\s*o\s*s\s*o|cambio\s+(?:nome|cognome))\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "Attestazione Pubblicazione",
        re.compile(
            r"\b(?:certificato\s+di\s+pubblicazione|relata\s+di\s+pubblicazione|attestazione\s+di\s+(?:avvenuta\s+)?pubblicazione|attestazionepubblicazione)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Visto Contabile",
        re.compile(
            r"\b(?:visto\s+di\s+regolarit[aà]\s+contabile|visto\s+attestante\s+la\s+copertura\s+finanziaria|vistocontabile|visto_contabile)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Bando / Gara",
        re.compile(
            r"\b(?:stazione\s+unica\s+appaltante|procedura\s+aperta|bando\s+di\s+gara|disciplinare\s+di\s+gara|see\s+the\s+notice\s+on\s+ted|avviso\s+di\s+gara|manifestazione\s+di\s+interesse)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Bilancio / Contabilità",
        re.compile(
            r"\b(?:bilancio\s+di\s+previsione|rendiconto\s+della\s+gestione|conto\s+consuntivo|relazione\s+sulla\s+salvaguardia|stato\s+patrimoniale|riaccertamento\s+(?:ordinario|straordinario)|impegni\s+(?:da\s+)?re[\-\s]?imputa|documento\s+unico\s+di\s+programmazione|\bdup\b|piano\s+esecutivo\s+di\s+gestione)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Liquidazione",
        re.compile(
            r"(?:\b(?:determina(?:zione)?\s+di\s+liquidazione|liquidazione\s+(?:spesa|fattura|corrispettivo|compenso|sal\b|servizio|lavori)|atto\s+di\s+liquidazione)\b|determinadiliquidazione)",
            re.IGNORECASE,
        ),
    ),
    (
        "Delibera di Consiglio",
        re.compile(
            r"\b(?:delibera(?:zione)?\s+(?:del\s+|di\s+)?consiglio\s+comunale|deliberazionediconsigliocomunale)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Delibera di Giunta",
        re.compile(
            r"\b(?:delibera(?:zione)?\s+(?:della\s+|di\s+)?giunta\s+comunale|deliberazionedigiuntacomunale)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Determinazione",
        re.compile(
            r"\b(?:copia\s+di\s+determinazione|determinazione\s+(?:del\s+responsabile|dirigenziale|n\.|nr\.|a\s+contrarre|di\s+impegno)|determina\s+(?:n\.|nr\.|dirigenziale|del\s+responsabile))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Regolamento / Statuto",
        re.compile(
            r"\b(?:regolamento\s+(?:comunale|per\s+|incentivi|tributi|tari|imu)|statuto\s+comunale|piano\s+integrato\s+di\s+attivit[aà]\s+e\s+organizzazione|\bpiao\b)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Convenzione / Protocollo",
        re.compile(
            r"\b(?:protocollo\s+d[’']intesa|convenzione\s+(?:tra|per|quadro)|accordo\s+di\s+programma|contratto\s+di\s+appalto)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Ordinanza",
        re.compile(
            r"\b(?:ordinanza\s+(?:sindacale|dirigenziale|n\.|nr\.|contingibile|viabilit[aà]|chiusura))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Decreto",
        re.compile(
            r"\b(?:decreto\s+(?:sindacale|del\s+sindaco|dirigenziale|n\.|nr\.)|conferimento\s+deleghe)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Avviso / Concorso",
        re.compile(
            r"\b(?:avviso\s+pubblico|bando\s+di\s+concorso|selezione\s+pubblica|graduatoria\s+(?:finale|provvisoria)|fabbisogno\s+del\s+personale)\b",
            re.IGNORECASE,
        ),
    ),
]

_KEY_CATEGORIES = {
    "APPALTI_E_AFFIDAMENTI",
    "SPESA_E_LIQUIDAZIONI",
    "CONVENZIONI_E_FINANZIAMENTI",
    "URBANISTICA_E_TERRITORIO",
}

_PROCUREMENT_SIGNALS = re.compile(
    r"\b(?:affidamento|aggiudicazione|appalto|gara|procedura\s+(?:aperta|negoziata)|"
    r"trattativa\s+diretta|mepa|consip|d\.?\s*lgs\.?\s*36/2023|d\.?\s*lgs\.?\s*50/2016|"
    r"stazione\s+unica\s+appaltante|subappalto|variante\s+in\s+corso\s+d[’']opera|cig\s*[:\-]?)\b",
    re.IGNORECASE,
)
_SPEND_SIGNALS = re.compile(
    r"\b(?:liquidazione|impegno\s+di\s+spesa|visto\s+di\s+regolarit[aà]\s+contabile|"
    r"copertura\s+finanziaria|fattura|sal\b|certificato\s+di\s+pagamento|acconto|saldo)\b",
    re.IGNORECASE,
)
_PNRR_CONV_SIGNALS = re.compile(
    r"\b(?:pnrr|pnnr|finanziamento\s+regionale|protocollo\s+d[’']intesa|convenzione|"
    r"contributo\s+(?:regionale|ministeriale|statale)|fondi\s+(?:europei|fesr|fse|fsc))\b",
    re.IGNORECASE,
)
_PERSONNEL_SIGNALS = re.compile(
    r"\b(?:concorso|fabbisogno\s+(?:del\s+)?personale|assunzione|mobilit[aà]|"
    r"progressione\s+(?:economica|verticale)|scavalco|dotazione\s+organica|ccnl)\b",
    re.IGNORECASE,
)
_URBAN_SIGNALS = re.compile(
    r"\b(?:permesso\s+di\s+costruire|esproprio|piano\s+urbanistico|puc\b|edilizia|"
    r"lavori\s+pubblici|opere\s+pubbliche|infrastrutture\s+viarie)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DocumentClassificationV2:
    doc_type: str
    key_doc_category: str
    is_key_document: bool
    extracted_oggetto: str
    extracted_date: str


def extract_clean_oggetto(
    text: str,
    metadata_oggetto: str = "",
    filename_stem: str = "",
) -> str:
    """Estrae l'oggetto reale dell'atto (supporta `OGGETTO:`, `Descrizione Impegno:` e bandi SUA/TED)."""
    head = (text or "")[:3000]
    for rx in (RX_OGGETTO, RX_DESCRIZIONE_IMPEGNO, RX_TED_GARA):
        m = rx.search(head)
        if m:
            cand = re.sub(r"\s+", " ", m.group(1)).strip(" :;-|.")
            # Rimuovi eventuale prefisso duplicato "Oggetto:"
            cand = re.sub(r"^(?:oggetto\s*:\s*)+", "", cand, flags=re.IGNORECASE).strip()
            if len(cand) >= 8:
                return cand[:300]

    if metadata_oggetto and metadata_oggetto.strip():
        return re.sub(r"\s+", " ", metadata_oggetto).strip()[:300]
    return filename_stem[:200]


def extract_iso_date(text: str, filename: str = "", metadata_date: str = "") -> str:
    """Estrae la data ISO `YYYY-MM-DD` da metadati, testo o nome file `_DDMMYYYY_`."""
    # 1. Metadati già presenti
    if metadata_date:
        m_iso = re.match(r"^(20\d{2})-(\d{2})-(\d{2})$", metadata_date.strip())
        if m_iso:
            return metadata_date.strip()
        m_it = re.match(r"^(\d{2})[/\-.](\d{2})[/\-.](20\d{2})$", metadata_date.strip())
        if m_it:
            return f"{m_it.group(3)}-{m_it.group(2)}-{m_it.group(1)}"

    # 2. Intestazione testo
    head = (text or "")[:1500]
    m_txt = RX_DATE_TEXT.search(head)
    if m_txt:
        dd, mm, yyyy = m_txt.group(1), m_txt.group(2), m_txt.group(3)
        if 1 <= int(mm) <= 12 and 1 <= int(dd) <= 31:
            return f"{yyyy}-{mm}-{dd}"

    # 3. Nome file standard OpenWeb/Halley (`_DDMMYYYY_`)
    m_fn = RX_DATE_FNAME.search(filename or "")
    if m_fn:
        dd, mm, yyyy = m_fn.group(1), m_fn.group(2), m_fn.group(3)
        if 1 <= int(mm) <= 12 and 1 <= int(dd) <= 31:
            return f"{yyyy}-{mm}-{dd}"

    return ""


def _fallback_doc_type_from_filename(filename: str) -> str:
    low = (filename or "").lower()
    if "vistocontabile" in low or "visto_contabile" in low:
        return "Visto Contabile"
    if "attestazionepubblicazione" in low or "relata" in low:
        return "Attestazione Pubblicazione"
    if "liquidaz" in low:
        return "Liquidazione"
    if "determina" in low:
        return "Determinazione"
    if "delibera" in low and "consiglio" in low:
        return "Delibera di Consiglio"
    if "delibera" in low and "giunta" in low:
        return "Delibera di Giunta"
    if "delibera" in low:
        return "Delibera"
    if "ordinanz" in low:
        return "Ordinanza"
    if "decreto" in low:
        return "Decreto"
    if "bando" in low or "gara" in low:
        return "Bando / Gara"
    if "avviso" in low:
        return "Avviso / Concorso"
    return "Altro"


def classify_document_v2(
    text: str,
    filename: str = "",
    metadata_tipologia: str = "",
    metadata_oggetto: str = "",
    metadata_date: str = "",
) -> DocumentClassificationV2:
    """
    Classifica un documento PA combinando intestazione/testo, nome file e metadati,
    assegnando `doc_type`, `key_doc_category`, `is_key_document`, `extracted_oggetto`
    ed `extracted_date`.
    """
    head = (text or "")[:1800]
    probe = f"{filename} {metadata_tipologia} {head}"

    doc_type = ""
    for label, rx in _DOC_TYPE_RULES:
        if rx.search(probe):
            doc_type = label
            break

    if not doc_type:
        doc_type = _fallback_doc_type_from_filename(filename)

    oggetto = extract_clean_oggetto(
        text,
        metadata_oggetto=metadata_oggetto,
        filename_stem=filename.rsplit(".", 1)[0] if filename else "",
    )
    iso_date = extract_iso_date(text, filename=filename, metadata_date=metadata_date)

    # Determinazione categoria RegTech / Documento Chiave
    full_probe = f"{doc_type} {oggetto} {head}"
    if doc_type in ("Stato Civile / Matrimonio", "Attestazione Pubblicazione"):
        category = "AMMINISTRATIVO_MINORE"
    elif doc_type == "Bilancio / Contabilità":
        category = "BILANCIO_E_PROGRAMMAZIONE"
    elif doc_type == "Regolamento / Statuto":
        category = "REGOLAMENTI_E_GOVERNANCE"
    elif doc_type == "Bando / Gara" or _PROCUREMENT_SIGNALS.search(full_probe):
        category = "APPALTI_E_AFFIDAMENTI"
    elif doc_type in ("Liquidazione", "Visto Contabile") or _SPEND_SIGNALS.search(full_probe):
        category = "SPESA_E_LIQUIDAZIONI"
    elif doc_type == "Convenzione / Protocollo" or _PNRR_CONV_SIGNALS.search(full_probe):
        category = "CONVENZIONI_E_FINANZIAMENTI"
    elif _PERSONNEL_SIGNALS.search(full_probe):
        category = "PERSONALE_E_CONCORSI"
    elif _URBAN_SIGNALS.search(full_probe):
        category = "URBANISTICA_E_TERRITORIO"
    elif doc_type in ("Decreto", "Ordinanza", "Delibera di Consiglio", "Delibera di Giunta", "Delibera"):
        category = "REGOLAMENTI_E_GOVERNANCE"
    else:
        category = "AMMINISTRATIVO_MINORE"

    return DocumentClassificationV2(
        doc_type=doc_type,
        key_doc_category=category,
        is_key_document=category in _KEY_CATEGORIES,
        extracted_oggetto=oggetto,
        extracted_date=iso_date,
    )
