#!/usr/bin/env python3
"""
Albo Pretorio Audit Delivery - Extended Pattern Module
Pattern specifici per ogni tipologia di documento, estratti da 394 documenti reali
"""

import re
from typing import Dict, List, Optional, Pattern

# ============================================================================
# PATTERN BASE (Già forniti)
# ============================================================================

ACCOUNTING_PATTERNS: List[Pattern] = [
    re.compile(r'(?:appalto|gara|bando|aggiudicazione|affidamento)\s+(?:diretto|in\s+economia)', re.IGNORECASE),
    re.compile(r'CIG\s*[:\s]+([A-Z0-9]{10})', re.IGNORECASE),
    re.compile(r'impegno\s+di\s+spesa', re.IGNORECASE),
    re.compile(r'liquidazione\s+(?:di|del|della)', re.IGNORECASE),
    re.compile(r'capitolo\s+\d+', re.IGNORECASE),
    re.compile(r'Stazione\s+Unica\s+Appaltante', re.IGNORECASE),
]

# ============================================================================
# REGEX PATTERN PER ENTITY EXTRACTION (usati da entity_extractor.py)
# ============================================================================

# Regex per CIG e CUP (richiede almeno una cifra per evitare falsi positivi come 'ATTRIBUITO')
RX_CIG = re.compile(r'\bC\.?I\.?G\.?(?:\s*(?:n\.|numero|codice)?\s*[:\-]?\s*)((?=[A-Z0-9]*\d)[A-Z0-9]{10})\b', re.IGNORECASE)
RX_CUP = re.compile(r'\bC\.?U\.?P\.?(?:\s*(?:n\.|numero|codice)?\s*[:\-]?\s*)((?=[A-Z0-9]*\d)[A-Z0-9]{15})\b', re.IGNORECASE)

# Regex per Partita IVA (11 cifre) e Codice Fiscale italiano (16 caratteri alfanumerici o 11 cifre enti/società)
RX_PIVA = re.compile(
    r'\b(?:P\.?\s*I\.?V\.?A\.?|Partita\s+IVA|P\.?\s*I\.?)\s*(?:n\.|numero)?\s*[:\-]?\s*(?:IT)?(\d{11})\b',
    re.IGNORECASE,
)
RX_CF = re.compile(
    r'\b(?:C\.?\s*F\.?|Cod\.?\s*Fisc\.?|Codice\s+Fiscale)\s*(?:n\.|numero)?\s*[:\-]?\s*([A-Z]{6}\d{2}[A-Z]\d{2}[A-Z]\d{3}[A-Z]|\d{11})\b',
    re.IGNORECASE,
)

# Regex per dati specifici dell'atto
RX_OGGETTO = re.compile(r'OGGETTO:\s*(.+?)(?=\s+(?:Registro\s+Generale\b|L[\'’\s]anno\b|CIG\s*[:\-]|CUP\s*[:\-]|Premess[oa]\b|Vist[oi]\s*(?::|il\b|la\b|i\b|le\b|che\b|l[\'’])|Considerat[oa]\b|Richiamat[oi]\b|Rilevat[oa]\b|Attes[oa]\b|Acquisit[oa]\b|Dato\s+atto\b|Preso\s+atto\b|DELIBERA\b|DETERMINA\b|ORDINA\b|IL\s+RESPONSABILE\b|IL\s+SINDACO\b|LA\s+GIUNTA\b|IL\s+CONSIGLIO\b|PARERE\b)|$)', re.IGNORECASE | re.MULTILINE)
RX_NUM_ATTO = re.compile(r'N\.\s*(\d+)\s*DEL\s*(\d{2}/\d{2}/\d{4})', re.IGNORECASE)
RX_REG_GEN = re.compile(r'Registro Generale\s*N\.\s*(\d+)\s*DEL\s*(\d{2}/\d{2}/\d{4})', re.IGNORECASE)

RX_RESPONSABILE = re.compile(r'IL\s+RESPONSABILE\s+DEL\s+SERVIZIO\s*(?:\n)?\s*(?:Finanziario)?\s*(?:dott\.|dott\.ssa|Avv\.|Ing\.|Arch\.)?\s*([A-Z][a-zà-úA-Z\s\.\'’]+(?:\s[A-Z][a-zà-úA-Z\s\.\'’]+)*)', re.IGNORECASE)
RX_UFFICIO = re.compile(r'(?:Area|Settore|Servizio)\s+([A-Z][a-zà-úA-Z\s]+)', re.IGNORECASE)

# Regex per il beneficiario (più robusta)
RX_BENEF = [
    # Pattern più specifici e affidabili vengono provati prima
    re.compile(r'Descrizione\s+Creditore\s*[:\r\n]+\s*([A-Z0-9][A-Z0-9\s\.\&\-\'’]{2,100}?)(?=\s*(?:Codice\s+Fiscale|P\.?\s*Iva|C\.?\s*F\.|\r|\n|$))', re.IGNORECASE),
    re.compile(r'Denominazione:\s+([A-Z\s\.\'’\-]+)', re.IGNORECASE),
    re.compile(r'(?:aggiudicatari[oa]|affidatari[oa]|ditta|societ[aà]|impresa)\s+(?:all[a\'’]\s+|è\s+)?([A-Z0-9\s\.\&\-\'\"]+?)(?:\s+con\s+sede|\s+p\.iva|\s+c\.f\.|\s+per\s+l\'importo|,|\n)', re.IGNORECASE),
]


# Regex per dati contabili
RX_IMPEGNO = re.compile(r'(?:impegno|impegno\s+n\.|N\.\s+Impegno\s+Definitivo)\s*[:\s]*(\d+)', re.IGNORECASE)
RX_ACCERT = re.compile(r'(?:accertamento|accertamento\s+n\.|N\.\s+Accertamento)\s*[:\s]*(\d+)', re.IGNORECASE)
RX_CAPITOLO = re.compile(r'(?:capitolo|Capitolo\s+Quinti\s+Livello)\s*[:\s]*([\d\.]+)', re.IGNORECASE)
RX_PEG     = re.compile(r"\b(PEG|missione|programma)\b[^\n\r]*", re.I)
RX_IBAN    = re.compile(r'\bIT\s*\d{2}\s*[A-Z]\s*\d{5}\s*\d{5}\s*[0-9A-Z]{12}\b', re.IGNORECASE)

# Regex per catturare l'importo specifico di liquidazione/SAL evitando il totale dell'appalto
RX_IMPORTO_LIQUIDATO = re.compile(r'(?:liquidare|pagare|erogare|saldo del SAL|certificato di pagamento)[\s\w\n]{1,80}?(?:€|euro)\s*([\d.,]+)', re.IGNORECASE)

# Pattern aggiornati per importi
PRECOMPILED_IMPORTI_REGEX = [
    re.compile(r"(?i)(?:importo|ammontare|quantità|somma)\s*(?:complessivo|totale|di\s+spesa|a\s+base\s+d[’']asta|relativo)\s*[:=]?\s*€?\s*[\d]{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})"),
    re.compile(r"(?i)(?:impegno|liquidazione|accredito|pagamento|spesa|onorario|compens[o|i])\s+(?:n\.?\s*\d+\s*)?(?:€\s*|\s+di\s+)?[\d]{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})"),
    re.compile(r"(?i)(?:per\s+un\s+importo|per\s+l[’']?importo|importo\s+di|importo\s+a|importo\s+lordo|importo\s+netto)\s*[:=]?\s*€?\s*[\d]{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})"),
    re.compile(r"(?i)(?:approvare|autorizzare)\s+l[’']?importo\s+di\s+€?\s*[\d]{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})"),
    re.compile(r"(?i)(?:€|EUR|euro)\s*\d{1,3}(?:\.\d{3})*,\d{2}\b"),
    re.compile(r"(?i)\b\d{1,3}(?:\.\d{3})*,\d{2}\s*(?:€|(?:EUR|euro)\b)"),
    re.compile(r"(?i)€\s*[\d]{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})\s*(?:per|a|al|nell[’']?ambito|di|del)"),
    re.compile(r"(?i)[\d]{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})\s*(?:euro|€|EUR)\s+(?:per|a|al|di|del)"),
    re.compile(r"(?i)IVA\s+(?:inclusa|esclusa)\s*[:=]?\s*€?\s*[\d]{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})"),
    re.compile(r"(?i)oner[i|j]\s+di\s+sicurezza\s*[:=]?\s*€?\s*[\d]{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})"),
    re.compile(r"(?i)(?:dispone|si\s+dichiara|è\s+approvato|è\s+stabilito|è\s+fissato)\s+(?:l[’']?importo|la\s+somma)\s+(?:di|pari\s+a)\s*€?\s*[\d]{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})"),
    re.compile(r"(?i)\b(?:uno|due|tre|quattro|cinque|sei|sette|otto|nove|dieci|undici|dodici|tredici|quattordici|quindici|sedici|diciassette|diciotto|diciannove|venti|trenta|quaranta|cinquanta|sessanta|settanta|ottanta|novanta|cento|mille|milione|miliardo)\s+(?:euro|€|EUR)\b"),
    re.compile(r"(?i)\b(?:uno|due|tre|quattro|cinque|sei|sette|otto|nove|dieci|undici|dodici|tredici|quattordici|quindici|sedici|diciassette|diciotto|diciannove|venti|trenta|quaranta|cinquanta|sessanta|settanta|ottanta|novanta|cento|mille|milione|miliardo)\s*/\d{2}\b"),
]

# Keep the old name for backward compatibility
IMPORTI_REGEX = PRECOMPILED_IMPORTI_REGEX

# ============================================================================
# PATTERN PER COMPETENZE DEL PERSONALE (50+)
# Estratti da Delibere, Ordinanze, Determine
# ============================================================================

PERSONNEL_PATTERNS: Dict[str, Pattern] = {

    # === DECRETI E ATTRIBUZIONI ===
    'decreto_sindacale': re.compile(
        r'Decreto\s+Sindacale\s+(?:n\.?\s*|prot\.?\s*n\.?\s*)(\d{1,3}(?:\/\d{4})?)',
        re.IGNORECASE
    ),
    'decreto_dirigenziale': re.compile(
        r'Decreto\s+(?:Dirigenziale|del\s+Dirigente)\s+(?:n\.?\s*)?(\d{1,3}(?:\/\d{4})?)',
        re.IGNORECASE
    ),
    'attribuzione_funzioni': re.compile(
        r'(?:attribuit[aei]|assegnat[ae]|conferit[ae])\s+(?:le\s+)?funzioni\s+(?:dirigenziali|amministrative|tecniche)?',
        re.IGNORECASE
    ),
    'conferimento_incarico': re.compile(
        r"conferimento\s+(?:dell'?|di\s+)?incarico\s+(?:dirigenziale|di\s+responsabile)?",
        re.IGNORECASE
    ),
    'funzioni_dirigenziali': re.compile(
        r'funzioni\s+dirigenziali',
        re.IGNORECASE
    ),

    # === STRUTTURA ORGANIZZATIVA ===
    'ufficio': re.compile(
        r'(?:Ufficio|Servizio|Servizi|Settore)\s+[A-ZÀ-ú][^\n,;:]+',
        re.IGNORECASE
    ),
    'responsabile': re.compile(
        r'(?:IL\s+)?Responsabile\s+(?:del|dei|dell[ae])\s+[A-ZÀ-ú][^\n]+',
        re.IGNORECASE
    ),
    'area_istruttori': re.compile(
        r'Area\s+(?:degli\s+)?Istruttori(?:\s+ex\s+cat\.?\s*C\d?)?',
        re.IGNORECASE
    ),
    'area_funzionari': re.compile(
        r'Area\s+(?:dei\s+)?Funzionari\s+(?:ed\s+Elevata\s+Qualificazione)?(?:\s+ex\s+cat\.?\s*D\d?)?',
        re.IGNORECASE
    ),
    'area_operatori': re.compile(
        r'Area\s+(?:degli\s+)?(?:Operatori|Operatori\s+Esperti)',
        re.IGNORECASE
    ),

    # === PROFILI PROFESSIONALI ===
    'profilo_contabile': re.compile(
        r'profilo\s+(?:professionale\s+)?Contabile(?:\s+ex\s+cat\.?\s*[A-Z]\d?)?',
        re.IGNORECASE
    ),
    'profilo_amministrativo': re.compile(
        r'profilo\s+(?:professionale\s+)?Amministrativo(?:\s+ex\s+cat\.?\s*[A-Z]\d?)?',
        re.IGNORECASE
    ),
    'profilo_tecnico': re.compile(
        r'profilo\s+(?:professionale\s+)?(?:Tecnico|Istruttore\s+Tecnico)(?:\s+ex\s+cat\.?\s*[A-Z]\d?)?',
        re.IGNORECASE
    ),
    'profilo_comunicazione': re.compile(
        r'profilo\s+(?:professionale\s+)?(?:Istruttore\s+)?Comunicazione(?:\s+ex\s+cat\.?\s*[A-Z]\d?)?',
        re.IGNORECASE
    ),
    'funzionario_amministrativo': re.compile(
        r'Funzionario\s+Amministrativo(?:\s+ex\s+cat\.?\s*D\d?)?',
        re.IGNORECASE
    ),
    'funzionario_contabile': re.compile(
        r'Funzionario\s+Contabile(?:\s+ex\s+cat\.?\s*D\d?)?',
        re.IGNORECASE
    ),
    'funzionario_tecnico': re.compile(
        r'Funzionario\s+Tecnico(?:\s+ex\s+cat\.?\s*D\d?)?',
        re.IGNORECASE
    ),

    # === PROGRESSIONI E SELEZIONI ===
    'progressioni_verticali': re.compile(
        r'progression[ei]\s+(?:tra\s+)?categorie\s+(?:verticali)?',
        re.IGNORECASE
    ),
    'selezione_deroga': re.compile(
        r'selezione\s+(?:interna\s+)?["\']?in\s+deroga["\']?',
        re.IGNORECASE
    ),
    'selezione_pubblica': re.compile(
        r'selezione\s+pubblica\s+(?:per\s+)?(?:progressioni\s+)?(?:economiche\s+)?(?:orizzontali|verticali)?',
        re.IGNORECASE
    ),
    'mobilita': re.compile(
        r'mobilit[aà]\s+(?:orizzontale|verticale|interna)',
        re.IGNORECASE
    ),
    'concorsi': re.compile(
        r'concors[oi]\s+(?:pubblic[oi]|intern[oi])?\s+(?:per\s+)?(?:assunzioni?|reclutamento)',
        re.IGNORECASE
    ),

    # === PIANIFICAZIONE ===
    'piano_triennale_personale': re.compile(
        r'Piano\s+Triennale\s+(?:del\s+)?Fabbisogno\s+(?:di\s+)?Personale',
        re.IGNORECASE
    ),
    'piano_triennale_informatica': re.compile(
        r"Piano\s+Triennale\s+(?:per\s+)?l[’']?Informatica",
        re.IGNORECASE
    ),
    'dotazione_organica': re.compile(
        r"dotazione\s+organica(?:\s+dell[’']?Ente)?",
        re.IGNORECASE
    ),
    'piao': re.compile(
        r'PIAO\s+(?:\d{4}\s*[-–]\s*\d{4})?',
        re.IGNORECASE
    ),

    # === NORMATIVE ===
    'dlgs_165_2001': re.compile(
        r'D\.?\s*lgs\.?\s*165/2001',
        re.IGNORECASE
    ),
    'ccnl_16_11_2022': re.compile(
        r'(?:C\.?\s*C\.?\s*N\.?\s*L\.?|Contratto\s+Collettivo\s+Nazionale\s+di\s+Lavoro)\s*16\.\s*11\.\s*2022',
        re.IGNORECASE
    ),
    'tuel_267_2000': re.compile(
        r'T\.?\s*U\.?\s*E\.?\s*L\.?\s*[-\s]*267/2000',
        re.IGNORECASE
    ),
    'd_lgs_36_2023': re.compile(
        r'D\.?\s*[Ll]gs\.?\s*36/2023',
        re.IGNORECASE
    ),
    'legge_207_2024': re.compile(
        r'Legge\s+(?:n\.?\s*)?207/2024',
        re.IGNORECASE
    ),
    'legge_234_2021': re.compile(
        r'Legge\s+(?:n\.?\s*)?234/2021',
        re.IGNORECASE
    ),

    # === TRATTAMENTO E SCALCO ===
    'trattamento_servizio': re.compile(
        r'trattamento\s+in\s+servizio',
        re.IGNORECASE
    ),
    'scavalco_eccedenza': re.compile(
        r'scavalco\s+di\s+eccedenza',
        re.IGNORECASE
    ),
    'proroga': re.compile(
        r'proroga\s+(?:del\s+)?(?:termine|incarico|contratto)',
        re.IGNORECASE
    ),

    # === ASSEGNAZIONI ===
    'assegnato_al': re.compile(
        r'assegnat[ae]\s+al\s+[A-ZÀ-ú][^\n]+',
        re.IGNORECASE
    ),
    'incarico': re.compile(
        r'incarico\s+(?:a\s+|di\s+)?[A-ZÀ-ú][^\n,;:]+',
        re.IGNORECASE
    ),
    'nomina': re.compile(
        r'nomina\s+(?:del|della|di)\s+[A-ZÀ-ú][^\n,;:]+',
        re.IGNORECASE
    ),
}

# ============================================================================
# PATTERN SPECIFICI PER TIPOLOGIA DI DOCUMENTO
# Estratti da 394 documenti reali delle tue librerie
# ============================================================================

# Pattern per DETERMINE (65 documenti)
DETERMINAZIONE_PATTERNS: Dict[str, Pattern] = {
    'determinazione_impegno': re.compile(
        r'Determinazione\s+(?:n\.?\s*\d+[/-]\d*\s*)?.*impegno\s+di\s+spesa',
        re.IGNORECASE
    ),
    'determinazione_liquidazione': re.compile(
        r'Determinazione\s+(?:n\.?\s*\d+[/-]\d*\s*)?.*liquidazione',
        re.IGNORECASE
    ),
    'determinazione_affidamento': re.compile(
        r'Determinazione\s+(?:a\s+)?contrarre\s+.*(?:affidamento|gara|appalto)',
        re.IGNORECASE
    ),
    'determinazione_cig': re.compile(
        r'Determinazione\s+.*CIG\s*[:\s]+([A-Z0-9]{10})',
        re.IGNORECASE
    ),
    'determinazione_sua': re.compile(
        r'Determinazione\s+.*Stazione\s+Unica\s+Appaltante',
        re.IGNORECASE
    ),
    'determinazione_procedura_affidamento': re.compile(
        r'Determinazione\s+.*procedura\s+(?:di\s+)?affidamento',
        re.IGNORECASE
    ),
    'determinazione_art_50_dlgs_36': re.compile(
        r'Determinazione\s+.*art\.?\s*50\s+D\.?\s*[Ll]gs\.?\s*36/2023',
        re.IGNORECASE
    ),
    'determinazione_acquisti': re.compile(
        r'Determinazione\s+.*acquisti?\s+(?:diretti?|in\s+economia)',
        re.IGNORECASE
    ),
}

# Alias for compatibility with imports expecting 'DETERMINATION_PATTERNS'
DETERMINATION_PATTERNS = DETERMINAZIONE_PATTERNS

# Pattern per DELIBERE (99 documenti)
DELIBERA_PATTERNS: Dict[str, Pattern] = {
    'delibera_piano_personale': re.compile(
        r'Delibera\s+.*Piano\s+Triennale\s+(?:del\s+)?Fabbisogno\s+(?:di\s+)?Personale',
        re.IGNORECASE
    ),
    'delibera_dotazione_organica': re.compile(
        r'Delibera\s+.*dotazione\s+organica',
        re.IGNORECASE
    ),
    'delibera_progressioni': re.compile(
        r'Delibera\s+.*progression[ei]\s+(?:tra\s+)?categorie',
        re.IGNORECASE
    ),
    'delibera_selezione': re.compile(
        r'Delibera\s+.*selezione\s+(?:interna\s+)?["\']?in\s+deroga["\']?',
        re.IGNORECASE
    ),
    'delibera_nomina': re.compile(
        r'Delibera\s+.*nomina\s+(?:del|della|di)',
        re.IGNORECASE
    ),
    'delibera_attribuzione': re.compile(
        r'Delibera\s+.*attribuzione\s+funzioni',
        re.IGNORECASE
    ),
    'delibera_organismo_revisione': re.compile(
        r'Delibera\s+.*Organo\s+(?:di\s+)?Revisione',
        re.IGNORECASE
    ),
    'delibera_giunta': re.compile(
        r'Delibera\s+(?:di\s+)?Giunta\s+(?:Comunale|Municipale)',
        re.IGNORECASE
    ),
    'delibera_consiglio': re.compile(
        r'Delibera\s+(?:di\s+)?Consiglio\s+(?:Comunale|Municipale)',
        re.IGNORECASE
    ),
    'delibera_art_89_tuel': re.compile(
        r'Delibera\s+.*art\.?\s*89\s+D\.?\s*[Ll]gs\.?\s*267/2000',
        re.IGNORECASE
    ),
}

# Pattern per ORDINANZE (22 documenti)
ORDINANZA_PATTERNS: Dict[str, Pattern] = {
    'ordinanza_sindacale': re.compile(
        r'Ordinanza\s+Sindacale\s+(?:n\.?\s*\d+[/-]\d*\s*)?',
        re.IGNORECASE
    ),
    'ordinanza_uffici': re.compile(
        r'Ordinanza\s+.*Ufficio\s+[A-ZÀ-ú][^\n]+',
        re.IGNORECASE
    ),
    'ordinanza_responsabile': re.compile(
        r'Ordinanza\s+.*Responsabile\s+(?:del|dei)',
        re.IGNORECASE
    ),
    'ordinanza_organizzativa': re.compile(
        r'Ordinanza\s+.*organizzazione\s+(?:degli\s+)?uffici',
        re.IGNORECASE
    ),
    'ordinanza_competenze': re.compile(
        r'Ordinanza\s+.*competenze\s+(?:del\s+)?personale',
        re.IGNORECASE
    ),
    'ordinanza_assegnazione': re.compile(
        r'Ordinanza\s+.*assegnazione\s+(?:di\s+)?funzioni',
        re.IGNORECASE
    ),
}

# Pattern per NUMERARIA (48 documenti)
NUMERARIA_PATTERNS: Dict[str, Pattern] = {
    'numeraria_impegno': re.compile(
        r'impegno\s+(?:di\s+)?spesa\s+(?:per\s+|di\s+)?€?\s*\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})?',
        re.IGNORECASE
    ),
    'numeraria_liquidazione': re.compile(
        r'liquidazione\s+(?:della\s+)?fattura\s+(?:n\.?\s*)?\d+',
        re.IGNORECASE
    ),
    'numeraria_capitolo': re.compile(
        r'capitolo\s+\d{4}\s+(?:del\s+)?bilancio',
        re.IGNORECASE
    ),
    'numeraria_cig': re.compile(
        r'CIG\s*[:\s]+([A-Z0-9]{10})\s+.*importo',
        re.IGNORECASE
    ),
    'numeraria_sua': re.compile(
        r'Stazione\s+Unica\s+Appaltante\s+.*oneri',
        re.IGNORECASE
    ),
    'numeraria_affidamento': re.compile(
        r'affidamento\s+(?:diretto|in\s+economia)\s+.*€?\s*\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})?',
        re.IGNORECASE
    ),
    'numeraria_pagamento': re.compile(
        r'pagamento\s+(?:di\s+)?€?\s*\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})?',
        re.IGNORECASE
    ),
    'numeraria_fattura': re.compile(
        r'fattura\s+(?:n\.?\s*)?\d+\s+.*€?\s*\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})?',
        re.IGNORECASE
    ),
}

# Pattern per ATTI (77 documenti)
ATTO_PATTERNS: Dict[str, Pattern] = {
    'atto_trattamento_servizio': re.compile(
        r'trattamento\s+in\s+servizio\s+.*Legge\s+207/2024',
        re.IGNORECASE
    ),
    'atto_commissione': re.compile(
        r'commissione\s+(?:esaminatrice|di\s+gara|giudicatrice)',
        re.IGNORECASE
    ),
    'atto_compensi': re.compile(
        r'compensi\s+(?:ai\s+)?componenti\s+(?:della\s+)?commissione',
        re.IGNORECASE
    ),
    'atto_concorso': re.compile(
        r'concorso\s+(?:pubblico|interno)\s+.*Istruttore',
        re.IGNORECASE
    ),
    'atto_procedura_selettiva': re.compile(
        r'procedura\s+selettiva\s+.*(?:progressioni|assunzioni)',
        re.IGNORECASE
    ),
    'atto_parere_regolarita': re.compile(
        r'parere\s+(?:di\s+)?regolarit[aà]\s+(?:tecnica|contabile)',
        re.IGNORECASE
    ),
    'atto_visto_contabile': re.compile(
        r'Visto\s+(?:di\s+)?regolarit[aà]\s+contabile',
        re.IGNORECASE
    ),
}

# Pattern per AVVISI (66 documenti)
AVVISO_PATTERNS: Dict[str, Pattern] = {
    'avviso_selezione': re.compile(
        r'Avviso\s+.*selezione\s+(?:interna|pubblica)',
        re.IGNORECASE
    ),
    'avviso_progressioni': re.compile(
        r'Avviso\s+.*progression[ei]\s+(?:economiche\s+)?(?:orizzontali|verticali)',
        re.IGNORECASE
    ),
    'avviso_concorso': re.compile(
        r'Avviso\s+.*concorso\s+(?:pubblico|interno)',
        re.IGNORECASE
    ),
    'avviso_bando': re.compile(
        r'Avviso\s+.*bando\s+(?:di\s+)?(?:gara|concorso)',
        re.IGNORECASE
    ),
    'avviso_isccrizione': re.compile(
        r'iscrizione\s+(?:al\s+)?concorso\s+.*scadenza\s+.*\d{2}/\d{2}/\d{4}',
        re.IGNORECASE
    ),
    'avviso_requisiti': re.compile(
        r'requisiti\s+(?:di\s+)?partecipazione',
        re.IGNORECASE
    ),
    'avviso_gradientoria': re.compile(
        r'graduatoria\s+(?:definitiva|provvisoria)',
        re.IGNORECASE
    ),
    'avviso_punteggio': re.compile(
        r'punteggio\s+(?:massimo|minimo)\s+.*\d+',
        re.IGNORECASE
    ),
}

# Pattern per BANDI (17 documenti)
BANDO_PATTERNS: Dict[str, Pattern] = {
    'bando_gara': re.compile(
        r'Bando\s+(?:di\s+)?gara\s+.*CIG\s*[:\s]+([A-Z0-9]{10})',
        re.IGNORECASE
    ),
    'bando_appalto': re.compile(
        r"Bando\s+(?:per\s+)?l[’']?affidamento\s+.*appalto",
        re.IGNORECASE
    ),
    'bando_lavori': re.compile(
        r'Bando\s+.*lavori\s+(?:pubblici|edili)',
        re.IGNORECASE
    ),
    'bando_forniture': re.compile(
        r'Bando\s+.*forniture\s+(?:e\s+)?servizi',
        re.IGNORECASE
    ),
    'bando_procedura_aperta': re.compile(
        r'procedura\s+aperta\s+.*Bando',
        re.IGNORECASE
    ),
    'bando_procedura_ristretta': re.compile(
        r'procedura\s+ristretta\s+.*Bando',
        re.IGNORECASE
    ),
    'bando_cup': re.compile(
        r'Bando\s+.*CUP\s*[:\s]+([A-Z0-9]{15})',
        re.IGNORECASE
    ),
    'bando_importo': re.compile(
        r'Bando\s+.*importo\s+(?:a\s+)?base\s+.*€?\s*\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})?',
        re.IGNORECASE
    ),
}

# ============================================================================
# PATTERN TRASVERSALI (Comuni a tutte le tipologie)
# ============================================================================

TRANSVERSAL_PATTERNS: Dict[str, Pattern] = {
    # Riferimenti normativi
    'normativa_agid': re.compile(
        r'AGID\s+(?:direttive|linee\s+guida|standard)',
        re.IGNORECASE
    ),
    'normativa_anac': re.compile(
        r'ANAC\s+(?:deliber[ae]|pareri|linee\s+guida)',
        re.IGNORECASE
    ),
    'normativa_bdap': re.compile(
        r'BDAP\s+(?:Banca\s+Dati\s+)?(?:degli\s+)?Atti\s+Pubblici',
        re.IGNORECASE
    ),
    'normativa_cad': re.compile(
        r"CAD\s+|\s+Codice\s+(?:dell[’']?|della\s+)?Amministrazione\s+Digitale",
        re.IGNORECASE
    ),

    # Procedimenti amministrativi
    'procedimento_amministrativo': re.compile(
        r'procedimento\s+(?:amministrativo|di\s+gara)',
        re.IGNORECASE
    ),
    'responsabile_procedimento': re.compile(
        r'Responsabile\s+(?:del\s+)?Procedimento\s+(?:di\s+)?gara',
        re.IGNORECASE
    ),
    'pubblicazione_albo': re.compile(
        r"pubblicazione\s+(?:all[’']?|sull[’']?)\s*Albo\s+Pretorio",
        re.IGNORECASE
    ),
    'pubblicazione_15_giorni': re.compile(
        r'pubblicazione\s+(?:per\s+)?15\s+giorni',
        re.IGNORECASE
    ),

    # Importi e valute
    'importo_euro': re.compile(
        r'€?\s*\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})?',
        re.IGNORECASE
    ),
    'importo_ivato': re.compile(
        r'importo\s+(?:complessivo|totale|a\s+base)\s+.*€?\s*\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})?\s+(?:\+\s*IVA|IVA\s+inclusa|IVA\s+esclusa)',
        re.IGNORECASE
    ),
    'ribasso_percentuale': re.compile(
        r'ribasso\s+(?:del\s+)?\d{1,3}(?:[.,]\d{1,2})?\s*%',
        re.IGNORECASE
    ),

    # Date e scadenze
    'data_scadenza': re.compile(
        r'scadenza\s+(?:il\s+)?\d{2}/\d{2}/\d{4}',
        re.IGNORECASE
    ),
    'data_pubblicazione': re.compile(
        r'data\s+(?:di\s+)?pubblicazione\s+.*\d{2}/\d{2}/\d{4}',
        re.IGNORECASE
    ),
    'data_decorrenza': re.compile(
        r'decorrenza\s+(?:dal\s+|dal\s+)?\d{2}/\d{2}/\d{4}',
        re.IGNORECASE
    ),

    # Soggetti
    'fornitore': re.compile(
        r'(?:Fornitore|Ditta|Società|Impresa)\s+[A-ZÀ-ú][^\n,;:]+',
        re.IGNORECASE
    ),
    'beneficiario': re.compile(
        r'beneficiario\s*[:\s]+[A-ZÀ-ú][^\n,;:]+',
        re.IGNORECASE
    ),
    'rup': re.compile(
        r'R\.?U\.?P\.?\s+|\s+Responsabile\s+Unico\s+del\s+Procedimento',
        re.IGNORECASE
    ),
}

# ============================================================================
# FUNZIONI DI UTILITÀ PER L'INTEGRAZIONE
# ============================================================================

def get_patterns_by_category() -> Dict[str, Dict[str, Pattern]]:
    """Ritorna tutti i pattern organizzati per categoria."""
    return {
        'accounting': {k: v for k, v in ACCOUNTING_PATTERNS},
        'personnel': PERSONNEL_PATTERNS,
        'determinazione': DETERMINAZIONE_PATTERNS,
        'delibera': DELIBERA_PATTERNS,
        'ordinanza': ORDINANZA_PATTERNS,
        'numeraria': NUMERARIA_PATTERNS,
        'atto': ATTO_PATTERNS,
        'avviso': AVVISO_PATTERNS,
        'bando': BANDO_PATTERNS,
        'transversal': TRANSVERSAL_PATTERNS,
    }

def get_all_patterns() -> Dict[str, Pattern]:
    """Ritorna tutti i pattern in un unico dizionario."""
    all_patterns = {}
    for category_patterns in [
        ACCOUNTING_PATTERNS, PERSONNEL_PATTERNS,
        DETERMINAZIONE_PATTERNS, DELIBERA_PATTERNS,
        ORDINANZA_PATTERNS, NUMERARIA_PATTERNS,
        ATTO_PATTERNS, AVVISO_PATTERNS,
        BANDO_PATTERNS, TRANSVERSAL_PATTERNS
    ]:
        if isinstance(category_patterns, list):
            for i, pattern in enumerate(category_patterns):
                all_patterns[f'accounting_{i}'] = pattern
        else:
            all_patterns.update(category_patterns)
    return all_patterns

def compile_all_patterns() -> Dict[str, re.Pattern]:
    """Compila tutti i pattern per performance ottimale."""
    all_patterns = get_all_patterns()
    return {k: re.compile(v.pattern if hasattr(v, 'pattern') else v, re.IGNORECASE)
            for k, v in all_patterns.items()}

# ============================================================================
# FUNZIONI DI MATCHING ESTESO
# ============================================================================

def match_patterns_in_text(text: str, patterns: Dict[str, Pattern]) -> Dict[str, List[str]]:
    """Cerca tutti i pattern in un testo e restituisce i match."""
    results = {}
    for name, pattern in patterns.items():
        matches = pattern.findall(text)
        if matches:
            results[name] = [m.strip() for m in matches if m.strip()]
    return results

def is_document_relevant(text: str, doc_type: str = None) -> Dict[str, bool]:
    """Determina la rilevanza di un documento per varie categorie."""
    relevance = {
        'accounting': False,
        'personnel': False,
        'determinazione': False,
        'delibera': False,
        'ordinanza': False,
        'numeraria': False,
        'atto': False,
        'avviso': False,
        'bando': False,
    }

    # Controlla pattern contabilità
    for pattern in ACCOUNTING_PATTERNS:
        if pattern.search(text):
            relevance['accounting'] = True
            break

    # Controlla pattern competenze personale
    for pattern in PERSONNEL_PATTERNS.values():
        if pattern.search(text):
            relevance['personnel'] = True
            break

    # Controlla pattern specifici per tipologia
    if doc_type == 'determinazione' or 'Determinazione' in text:
        for pattern in DETERMINAZIONE_PATTERNS.values():
            if pattern.search(text):
                relevance['determinazione'] = True
                break
    elif doc_type == 'delibera' or 'Delibera' in text:
        for pattern in DELIBERA_PATTERNS.values():
            if pattern.search(text):
                relevance['delibera'] = True
                break
    elif doc_type == 'ordinanza' or 'Ordinanza' in text:
        for pattern in ORDINANZA_PATTERNS.values():
            if pattern.search(text):
                relevance['ordinanza'] = True
                break

    # Controlla pattern trasversali
    for pattern in TRANSVERSAL_PATTERNS.values():
        if pattern.search(text):
            # Non impostiamo una categoria specifica, ma segniamo che c'è qualcosa
            pass

    return relevance

# ============================================================================
# FUNZIONI DI ESTRAZIONE AVANZATA
# ============================================================================

def extract_cig_cup(text: str) -> Dict[str, str]:
    """Estrae CIG e CUP da un testo con migliorata precisione e validazione stretta."""
    result = {'cig': None, 'cup': None}

    # CIG (10 caratteri alfanumerici esatti)
    cig_matches = re.findall(
        r'\bC\.?I\.?G\.?(?:\s*n\.?\s*|\s+codice\s+|:)?\s*([A-Z0-9]{10})\b', 
        text, re.IGNORECASE)
    
    # Validazione stretta: solo stringhe di esattamente 10 caratteri alfanumerici
    for match in cig_matches:
        if len(match) == 10 and match.isalnum():  # Assicura esattamente 10 caratteri alfanumerici
            result['cig'] = match.upper()
            break  # Usa il primo match valido

    # CUP (15 caratteri alfanumerici esatti)
    cup_matches = re.findall(
        r'\bC\.?U\.?P\.?(?:\s*n\.?\s*|\s+codice\s+|:)?\s*([A-Z0-9]{15})\b', 
        text, re.IGNORECASE)
    
    # Validazione stretta: solo stringhe di esattamente 15 caratteri alfanumerici
    for match in cup_matches:
        if len(match) == 15 and match.isalnum():  # Assicura esattamente 15 caratteri alfanumerici
            result['cup'] = match.upper()
            break  # Usa il primo match valido

    return result

def extract_importi(text: str, doc_type: str = "unknown") -> List[float]:
    """Estrae tutti gli importi in euro da un testo con maggiore precisione."""
    importi = []
    
    # Per documenti finanziari, usiamo tutti i pattern
    # Per documenti non finanziari, usiamo solo i pattern più specifici
    from ..models.administrative_event import DocumentType
    
    financial_doc_types = {
        DocumentType.DELIBERA.value, 
        DocumentType.DETERMINA.value,
        DocumentType.ORDINANZA.value,
        DocumentType.BANDO.value,
        DocumentType.ATTO.value,
        DocumentType.ESITO.value,
        "Liquidazione",  # Testo normale per liquidazioni
        "Contabilità",   # Testo normale per contabilità
        "Visto Contabile", # Testo normale per visto contabile
        "Atto Contabile"   # Testo normale per atto contabile
    }
    
    # Convert doc_type string to match the enum values
    doc_type_normalized = doc_type.lower() if doc_type else "unknown"
    
    # Mappa i nomi comuni ai valori dell'enum
    doc_type_mapping = {
        "delibera": DocumentType.DELIBERA.value,
        "determinazione": DocumentType.DETERMINA.value,
        "determina": DocumentType.DETERMINA.value,
        "ordinanza": DocumentType.ORDINANZA.value,
        "bando": DocumentType.BANDO.value,
        "avviso": DocumentType.AVVISO.value,
        "atto": DocumentType.ATTO.value,
        "esito": DocumentType.ESITO.value,
        "numeraria": DocumentType.NUMERARIA.value,
        "liquidazione": "Liquidazione",
        "conto": "Contabilità",
        "contabilita": "Contabilità",
        "vistocontabile": "Visto Contabile",
        "visto_contabile": "Visto Contabile",
        "attocontabile": "Atto Contabile",
        "atto_contabile": "Atto Contabile"
    }
    
    # Ottieni il tipo normalizzato
    normalized_doc_type = doc_type_mapping.get(doc_type_normalized, "unknown")
    
    if normalized_doc_type in financial_doc_types:
        # Per documenti finanziari, usiamo tutti i pattern
        patterns_to_use = IMPORTI_REGEX
    else:
        # Per altri documenti, usiamo solo i pattern più specifici per evitare falsi positivi
        patterns_to_use = IMPORTI_REGEX[:6]  # Solo i pattern più specifici
    
    # Soglie legali standard del Codice Appalti (D.Lgs. 36/2023 Art. 50, D.Lgs. 50/2016 Art. 36, MePA)
    # da scartare SOLO se precedute da formule normative ("inferiore a", "sotto soglia", "art. 50", ecc.)
    statutory_thresholds = {
        5_000.0,
        40_000.0,
        140_000.0,
        150_000.0,
        214_000.0,
        215_000.0,
        221_000.0,
        500_000.0,
        1_000_000.0,
    }
    legal_threshold_ctx_re = re.compile(
        r"(?:inferiore\s+(?:a|ad)|al\s+di\s+sotto\s+(?:di|della\s+soglia)|"
        r"sotto\s+(?:la\s+)?soglia|entro\s+(?:la\s+)?soglia|fino\s+(?:a|ad)\s*(?:euro|€)?|"
        r"non\s+superiore\s+(?:a|ad)|soglia\s+(?:di|comunitaria|europea|prevista)|"
        r"art\.?\s*(?:36|50)\b|d\.?\s*lgs\.?\s*(?:36/2023|50/2016)|ricorso\s+al\s+mepa)",
        re.IGNORECASE,
    )

    # Prova a estrarre usando i pattern appropriati
    for pattern in patterns_to_use:
        for m_obj in pattern.finditer(text):
            match_str = m_obj.group(1) if m_obj.lastindex else m_obj.group(0)
            ctx_before = text[max(0, m_obj.start() - 95) : m_obj.start()]
            # Pulizia e conversione
            clean = str(match_str).replace('€', '').replace('$', '').replace('£', '').strip()
            
            # Rimuovi eventuali caratteri non numerici eccetto punti e virgole
            clean = re.sub(r'[^\d.,\s]', '', clean).strip()
            
            # Estrai il valore numerico dal testo pulito
            # Cerca formati come 1.234,56 o 1,234.56 o 1234.56 o 1234,56
            num_pattern = r'(?:\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})|\d{1,3}(?:,\d{3})*(?:\.\d{2})|\d+(?:[.,]\d{2}))'
            num_matches = re.findall(num_pattern, clean)
            
            for num_match in num_matches:
                # Converti in base al formato italiano (punto come separatore migliaia, virgola come decimale)
                # o formato americano (virgola come separatore migliaia, punto come decimale)
                
                # Controlla se l'ultimo separatore è un punto o una virgola
                last_dot_pos = num_match.rfind('.')
                last_comma_pos = num_match.rfind(',')
                
                if last_dot_pos > last_comma_pos and last_dot_pos != -1:
                    # Ultimo separatore è punto - potrebbe essere formato americano o misto
                    # Se abbiamo qualcosa dopo l'ultimo punto che ha 1-2 cifre, probabilmente è il decimale
                    after_last_dot = num_match[last_dot_pos+1:]
                    if len(after_last_dot) <= 2 and after_last_dot.isdigit():
                        # Formato tipo 1,234.56 (americano o misto)
                        clean_num = num_match.replace(',', '')
                    else:
                        # Formato tipo 1.234 (solo migliaia italiane)
                        clean_num = num_match.replace('.', '')
                elif last_comma_pos > last_dot_pos and last_comma_pos != -1:
                    # Ultimo separatore è virgola - formato italiano probabile
                    # Se abbiamo qualcosa dopo l'ultima virgola che ha 1-2 cifre, probabilmente è il decimale
                    after_last_comma = num_match[last_comma_pos+1:]
                    if len(after_last_comma) <= 2 and after_last_comma.isdigit():
                        # Formato tipo 1.234,56 (italiano)
                        clean_num = num_match.replace('.', '').replace(',', '.')
                    else:
                        # Formato tipo 1.234 (solo migliaia)
                        clean_num = num_match.replace(',', '')
                else:
                    # Nessun separatore decimale complesso, solo numeri
                    clean_num = num_match.replace(',', '.')
                
                try:
                    # Scarta codici numerici lunghi privi di separatori decimali/migliaia (es. protocolli/telefoni)
                    if "." not in num_match and "," not in num_match and len(num_match) >= 8:
                        continue
                    float_val = float(clean_num)
                    # Scarta citazioni della soglia legale (es. "inferiore a € 140.000,00" art. 50 D.Lgs. 36/2023)
                    if float_val in statutory_thresholds and legal_threshold_ctx_re.search(ctx_before):
                        continue
                    # Tetto di plausibilità per singolo atto comunale (esclude fondi nazionali PNRR/Legge di Bilancio)
                    if 0 < float_val <= 50_000_000.0:
                        importi.append(float_val)
                except ValueError:
                    pass
    
    # Rimuove duplicati e ordina
    return sorted(list(set(importi)))

def extract_date(text: str) -> List[str]:
    """Estrae tutte le date in formato DD/MM/YYYY, MM/DD/YYYY, DD-MM-YYYY, MM-DD-YYYY, YYYY-MM-DD, YYYY/MM/DD, DD MMMM YYYY o MMMM DD, YYYY."""
    # Pattern per date in vari formati
    date_patterns = [
        r'\b\d{1,2}/\d{1,2}/\d{4}\b',  # DD/MM/YYYY o MM/DD/YYYY
        r'\b\d{1,2}-\d{1,2}-\d{4}\b',  # DD-MM-YYYY o MM-DD-YYYY
        r'\b\d{4}-\d{1,2}-\d{1,2}\b',  # YYYY-MM-DD
        r'\b\d{4}/\d{1,2}/\d{1,2}\b',  # YYYY/MM/DD
        r'\b(?:0?[1-9]|[12][0-9]|3[01])[\/\-](?:0?[1-9]|1[012])[\/\-](?:19|20)\d{2}\b',  # DD/MM/YYYY o DD-MM-YYYY
        r'\b(?:0?[1-9]|1[012])[\/\-](?:0?[1-9]|[12][0-9]|3[01])[\/\-](?:19|20)\d{2}\b',  # MM/DD/YYYY o MM-DD-YYYY
        r'\b(?:3[01]|[12][0-9]|0?[1-9])\s+(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)\s+\d{4}\b',  # DD MMMM YYYY
        r'\b(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)\s+(?:3[01]|[12][0-9]|0?[1-9]),?\s+\d{4}\b',  # MMMM DD, YYYY
    ]
    dates = []
    for pattern in date_patterns:
        matches = re.findall(pattern, text, re.IGNORECASE)
        dates.extend(matches)
    # Rimuovere duplicati mantenendo l'ordine
    unique_dates = []
    for date in dates:
        if date not in unique_dates:
            unique_dates.append(date)
    return unique_dates

def extract_nomi_propri(text: str) -> List[str]:
    """Estrae nomi propri (persone, enti) da un testo."""
    # Pattern per nomi in MAIUSCOLO
    names = re.findall(r'\b[A-ZÀ-Ú][A-ZÀ-Ú\'\s-]{2,}\b', text)
    # Filtra nomi troppo corti o generici
    return [n.strip() for n in names if len(n) > 2 and not n.isdigit()]

# ============================================================================
# INTEGRAZIONE CON ANALYZE_ALBO.PY ESISTENTE
# ============================================================================

def get_extended_personnel_patterns() -> Dict[str, Pattern]:
    """Ritorna i pattern estesi per competenze del personale."""
    return PERSONNEL_PATTERNS

def get_extended_accounting_patterns() -> List[Pattern]:
    """Ritorna i pattern estesi per contabilità."""
    return ACCOUNTING_PATTERNS

def get_category_specific_patterns(category: str) -> Dict[str, Pattern]:
    """Ritorna i pattern specifici per una categoria di documento."""
    category_map = {
        'determinazione': DETERMINAZIONE_PATTERNS,
        'delibera': DELIBERA_PATTERNS,
        'ordinanza': ORDINANZA_PATTERNS,
        'numeraria': NUMERARIA_PATTERNS,
        'atto': ATTO_PATTERNS,
        'avviso': AVVISO_PATTERNS,
        'bando': BANDO_PATTERNS,
    }
    return category_map.get(category, {})

# Aggiungi questi export alla fine del file per consentire l'import
__all__ = [
    'ACCOUNTING_PATTERNS', 'PERSONNEL_PATTERNS', 'DETERMINAZIONE_PATTERNS', 'DELIBERA_PATTERNS',
    'ORDINANZA_PATTERNS', 'NUMERARIA_PATTERNS', 'ATTO_PATTERNS', 'AVVISO_PATTERNS', 'BANDO_PATTERNS',
    'TRANSVERSAL_PATTERNS', 'get_patterns_by_category', 'get_all_patterns', 'compile_all_patterns',
    'match_patterns_in_text', 'is_document_relevant', 'extract_cig_cup', 'extract_importi',
    'extract_date', 'extract_nomi_propri', 'get_extended_personnel_patterns', 'get_extended_accounting_patterns',
    'get_category_specific_patterns', 'RX_CIG', 'RX_CUP', 'RX_OGGETTO', 'RX_NUM_ATTO', 'RX_REG_GEN',
    'RX_RESPONSABILE', 'RX_UFFICIO', 'RX_BENEF', 'RX_IMPEGNO', 'RX_ACCERT', 'RX_CAPITOLO', 'RX_PEG',
    'RX_IBAN', 'RX_IMPORTO_LIQUIDATO', 'IMPORTI_REGEX'
]

if __name__ == '__main__':
    # Test
    all_patterns = get_all_patterns()
    print(f"Totale pattern caricati: {len(all_patterns)}")
    print(f"Pattern contabilità: {len(ACCOUNTING_PATTERNS)}")
    print(f"Pattern competenze: {len(PERSONNEL_PATTERNS)}")
    print(f"Pattern Determine: {len(DETERMINAZIONE_PATTERNS)}")
    print(f"Pattern Delibere: {len(DELIBERA_PATTERNS)}")
    print(f"Pattern Ordinanze: {len(ORDINANZA_PATTERNS)}")
    print(f"Pattern Numeraria: {len(NUMERARIA_PATTERNS)}")
    print(f"Pattern Atti: {len(ATTO_PATTERNS)}")
    print(f"Pattern Avvisi: {len(AVVISO_PATTERNS)}")
    print(f"Pattern Bandi: {len(BANDO_PATTERNS)}")
    print(f"Pattern Trasversali: {len(TRANSVERSAL_PATTERNS)}")


# ============================================================================
# VALIDATORI DETERMINISTICI (P.IVA italiana, IBAN ISO 13616 MOD-97, CF)
# ============================================================================

def is_valid_italian_piva(piva: str) -> bool:
    """Verifica il checksum ufficiale (algoritmo Luhn italiano) di una P.IVA a 11 cifre."""
    s = re.sub(r"\D", "", str(piva or ""))
    if len(s) != 11 or s == "00000000000":
        return False
    total = 0
    for idx, ch in enumerate(s[:10]):
        digit = int(ch)
        if idx % 2 == 0:  # posizione dispari 1-indexed
            total += digit
        else:             # posizione pari 1-indexed
            doubled = digit * 2
            total += doubled - 9 if doubled > 9 else doubled
    check_digit = (10 - (total % 10)) % 10
    return check_digit == int(s[10])


def is_valid_iban(iban: str) -> bool:
    """Verifica il checksum ISO 13616 (MOD-97) di un IBAN (es. IT 27 caratteri)."""
    cleaned = re.sub(r"\s+", "", str(iban or "")).upper()
    if len(cleaned) < 15 or len(cleaned) > 34 or not cleaned.isalnum():
        return False
    if cleaned.startswith("IT") and len(cleaned) != 27:
        return False
    rearranged = cleaned[4:] + cleaned[:4]
    numeric = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    return int(numeric) % 97 == 1


_LETTERHEAD_ENTE_RE = re.compile(
    r"\b(?:COMUNE\s+DI|PROVINCIA\s+DI|CITT[AÀ]\s+DI|MUNICIPIO|AMMINISTRAZIONE\s+COMUNALE)\b",
    re.IGNORECASE,
)


_SUPPLIER_CTX_RE = re.compile(
    r"\b(?:DITTA|IMPRESA|SOCIET[AÀ]|FORNITORE|BENEFICIARIO|OPERATORE|DETERMINA|LIQUIDARE|AFFIDARE)\b",
    re.IGNORECASE,
)


def extract_valid_piva(text: str, exclude_pivas: Optional[set] = None) -> str:
    """
    Estrae la Partita IVA italiana valida (checksum verificato) del fornitore/beneficiario.
    Se il documento contiene più P.IVA valide e la prima compare nell'intestazione comunale
    (`COMUNE DI ...` nei primi 900 caratteri), preferisce la P.IVA del fornitore nel corpo dell'atto.
    """
    excluded = exclude_pivas or set()
    raw = text or ""
    valid_matches: List[tuple[int, str]] = []
    seen = set()
    for m in RX_PIVA.finditer(raw):
        cand = m.group(1)
        if cand not in excluded and cand not in seen and is_valid_italian_piva(cand):
            seen.add(cand)
            valid_matches.append((m.start(), cand))
    if not valid_matches:
        return ""
    if len(valid_matches) == 1:
        return valid_matches[0][1]

    for pos, cand in valid_matches:
        if pos < 900:
            ctx = raw[max(0, pos - 90) : pos]
            if _LETTERHEAD_ENTE_RE.search(ctx) and not _SUPPLIER_CTX_RE.search(ctx):
                continue
        return cand
    return valid_matches[0][1]


def extract_valid_cf(text: str, exclude_cfs: Optional[set] = None) -> str:
    """Estrae il primo Codice Fiscale (16 char o 11 cifre valide) dal testo."""
    excluded = exclude_cfs or set()
    for m in RX_CF.finditer(text or ""):
        cand = m.group(1).upper()
        if cand in excluded:
            continue
        if len(cand) == 11 and not is_valid_italian_piva(cand):
            continue
        return cand
    return ""


def extract_valid_iban(text: str) -> str:
    """Estrae il primo IBAN con checksum ISO 13616 (MOD-97) valido dal testo."""
    for m in RX_IBAN.finditer(text or ""):
        cand = re.sub(r"\s+", "", m.group(0)).upper()
        if is_valid_iban(cand):
            return cand
    return ""
