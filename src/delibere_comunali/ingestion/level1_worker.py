"""
Worker selettivo Livello 1 (download PDF + estrazione testo nativo + entità)
e accodamento mirato Livello 2 (OCR solo su atti scansionati ad alta priorità).

Caratteristiche per scalabilità territoriale:
- Processa SOLO gli atti passati dal Triage (`queued_l1` / `queued_l2`), ignorando
  completamente gli atti `L0_SKIP`.
- Deduplica binaria tramite SHA-256 (`find_extraction_by_sha256`): allegati identici
  pubblicati su più atti/enti non vengono mai ri-parsati.
- Estrazione testo nativo veloce con `pypdfium2` (~10 ms/PDF). Se il PDF è scansionato
  (testo < `min_native_chars`), scala a `queued_l2` SOLO se `triage_level == L2_PRIORITY`,
  altrimenti marca `needs_ocr_low_prio` per non bruciare CPU su atti a basso rischio.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

import requests

from delibere_comunali.ingestion.level0_harvester import PerDomainRateLimiter
from delibere_comunali.ingestion.territorial_store import TerritorialStore
from delibere_comunali.ingestion.triage import TriageLevel
from delibere_comunali.patterns.albo_patterns import (
    RX_BENEF,
    RX_CIG,
    RX_CUP,
    extract_importi,
    extract_valid_cf,
    extract_valid_iban,
    extract_valid_piva,
)

logger = logging.getLogger(__name__)

AsyncBytesFetcher = Callable[[str], Awaitable[bytes]]
NativeTextExtractor = Callable[[bytes], str]


@dataclass
class Level1BatchResult:
    processed: int = 0
    parsed_l1: int = 0
    dedup_hits: int = 0
    escalated_l2_ocr: int = 0
    skipped_low_prio_scan: int = 0
    failed: int = 0
    duration_sec: float = 0.0
    errors: Dict[str, str] = field(default_factory=dict)


_BENEF_FALSE_POSITIVES = {
    "DIVERSI",
    "DIVERSE",
    "DIVERSE DITTE",
    "DIVERSI BENEFICIARI",
    "APPALTATRICE",
    "OPERATORE ECONOMICO",
    "AGGIUDICATARI",
    "AGGIUDICATARIO",
    "DELLA CONVENZIONE CONSIP",
    "CONVENZIONE CONSIP",
    "IN REGOLA",
    "CHE HA PRESENTATO",
    "MAGGIORMENTE QUALIFICATA",
    "COMUNE DI AVELLA",
    "IL RESPONSABILE DEL SERVIZIO",
    "RESPONSABILE DEL SERVIZIO",
    "RESPONSABILE DEL PROCEDIMENTO",
    "SEGRETARIO COMUNALE",
    "SINDACO",
    "IL SINDACO",
    "UFFICIO TECNICO",
    "UFFICIO RAGIONERIA",
    "SETTORE",
    "SETTORE TECNICO",
    "SETTORE FINANZIARIO",
    "SETTORE AMMINISTRATIVO",
    "SOSTIENE",
    "ESECUTRICE DEI LAVORI",
    "ESECUTRICE",
    "PROVINCIALE",
    "DI CUI INNANZI",
    "PER",
}

_BENEF_NOISE_SUBSTRINGS = (
    "PROGRESSIVO FORNITORE",
    "CONVENZIONE CONSIP",
    "RESPONSABILE DEL SERVIZIO",
    "RESPONSABILE DEL PROCEDIMENTO",
    "RIBASSO NELLA MISURA",
    "SEGRETARIO COMUNALE",
    "PARTECIPATE",
    "AGGIUDICATARIA",
    "ESECUTRICE DEI LAVORI",
    "DI CUI INNANZI",
    "NELLE MORE DELLA STIPULA",
)


def normalize_beneficiario(nome: str) -> str:
    """Normalizza la denominazione del beneficiario per il matching cross-ente."""
    if not isinstance(nome, str) or not nome.strip():
        return ""
    s = nome.upper().strip()
    # Rimuovi suffisso burocratico Halleyweb ("- Progressivo Fornitore 123...")
    s = re.sub(r"[-–]?\s*PROGRESSIVO\s+FORNITORE.*$", "", s, flags=re.IGNORECASE)
    # Rimuovi clausole descrittive e codici accodati
    s = re.sub(
        r"\s+(?:CIG|CUP|PER\s+(?:ACQUISTO|FORNITURA|SERVIZI[OI]?|LAVORI|AFFIDAMENTO|"
        r"LIQUIDAZIONE|INTERVENTO|MANUTENZIONE|IL|LA|LO|L['’]|I|LE|GLI))\b.*$",
        "",
        s,
        flags=re.IGNORECASE,
    )
    stopwords = [
        r"\bDITTA\b",
        r"\bIMPRESA\b",
        r"\bSOCIET[AÀ]\b",
        r"\bS\.?R\.?L\.?S?\b",
        r"\bS\.?P\.?A\.?\b",
        r"\bS\.?N\.?C\.?\b",
        r"\bS\.?A\.?S\.?\b",
    ]
    for sw in stopwords:
        s = re.sub(sw, "", s, flags=re.IGNORECASE)
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Rimuovi artefatti di colonna/checkbox Halley
    s = re.sub(
        r"^(?:H\s+(?=[A-Z0-9]{3,}\b)|[A-Z0-9]\s+(?=(?:COOPERATIVA|CONSORZIO|ASSOCIAZIONE|"
        r"FONDAZIONE|STUDIO|COMUNE|PROVINCIA|REGIONE|ISTITUTO)\b))",
        "",
        s,
    )
    tokens = s.split()
    # Scarta artefatti frammentati dove nessuna parola supera i 2 caratteri (es. "H SO ME")
    if not tokens or all(len(t) <= 2 for t in tokens):
        return ""
    if (
        len(s) < 3
        or s.isdigit()
        or s in _BENEF_FALSE_POSITIVES
        or any(fp in s for fp in _BENEF_NOISE_SUBSTRINGS)
    ):
        return ""
    return s


def extract_structured_entities_fast(text: str, doc_type: str = "") -> Dict[str, Any]:
    """Estrae rapidamente CIG, CUP, IBAN (MOD-97), P.IVA (checksum), CF, beneficiario e importi."""
    m_cig = RX_CIG.search(text)
    m_cup = RX_CUP.search(text)
    iban = extract_valid_iban(text)
    piva = extract_valid_piva(text)
    cf = extract_valid_cf(text)

    benef_raw = ""
    for rx in RX_BENEF:
        m_b = rx.search(text)
        if m_b:
            cand = m_b.group(1).strip(" :;-|")
            if 2 < len(cand) < 150:
                benef_raw = cand
                break

    importi = _extract_dispositivo_importi(text, doc_type or "unknown")
    importo_max = max(importi) if importi else None

    return {
        "cig": m_cig.group(1).upper() if m_cig else "",
        "cup": m_cup.group(1).upper() if m_cup else "",
        "iban": iban,
        "piva": piva,
        "cf": cf,
        "beneficiario_norm": normalize_beneficiario(benef_raw),
        "importi": importi,
        "importo_max": importo_max,
    }


_PREAMBLE_MACRO_FUND_RE = re.compile(
    r"(?:pnrr|piano\s+nazionale\s+di\s+ripresa|fondo\s+nazionale|dotazione\s+finanziaria|"
    r"decreto\s+ministeriale|d\.?\s*m\.?\s+n\.?|d\.?\s*p\.?\s*c\.?\s*m\.?|legge\s+di\s+bilancio|"
    r"bilancio\s+di\s+previsione|rendiconto\s+della\s+gestione|stato\s+patrimoniale|"
    r"accordo\s+per\s+la\s+coesione|fondo\s+di\s+rotazione|stanziamento\s+(?:regionale|nazionale|complessivo))",
    re.IGNORECASE,
)

_DISPOSITIVO_SPLIT_RE = re.compile(
    r"(?:^|\n)\s*(?:DETERMINA|DELIBERA|DISPONE|DECRETA)\b|\b(?:DETERMINA\s+DI|DELIBERA\s+DI)\b",
    re.IGNORECASE,
)


def _extract_dispositivo_importi(text: str, doc_type: str = "unknown") -> List[float]:
    """
    Estrae gli importi privilegiando la sezione Dispositivo (`DETERMINA` / `DELIBERA` / `DISPONE`)
    rispetto alla Premessa, così i richiami a fondi PNRR o bilanci da decine di milioni
    nella premessa non sovrascrivono l'importo reale dell'affidamento/liquidazione.
    """
    if not text:
        return []

    # 1. Prova prima la sezione Dispositivo (ultimo blocco dopo DETERMINA/DELIBERA/DISPONE)
    matches = list(_DISPOSITIVO_SPLIT_RE.finditer(text))
    if matches:
        start = matches[-1].start()
        disp_text = text[start:]
        disp_vals = extract_importi(disp_text, doc_type)
        # Escludi macro-fondi >5M citati comunque in coda se c'è un contesto macro-fondo
        if disp_vals:
            filtered_disp = [
                v
                for v in disp_vals
                if not (v >= 5_000_000.0 and _PREAMBLE_MACRO_FUND_RE.search(disp_text))
            ]
            if filtered_disp:
                return filtered_disp
            return disp_vals

    # 2. Fallback sull'intero testo, rimuovendo macro-fondi >1M se il testo cita decreti/fondi/bilanci
    all_vals = extract_importi(text, doc_type)
    if not all_vals:
        return []
    if _PREAMBLE_MACRO_FUND_RE.search(text):
        smaller = [v for v in all_vals if v < 5_000_000.0]
        if smaller:
            return smaller
    return all_vals


_PDFIUM_LOCK = threading.Lock()


def _unwrap_p7m_bytes(payload: bytes) -> bytes:
    """Estrae il PDF interno da un file CAdES `.p7m`."""
    if not payload:
        return payload
    if payload[:1024].lstrip().startswith(b"%PDF-"):
        return payload
    # 1. Estrazione veloce diretta da busta DER/CAdES non compressa (%PDF- ... %%EOF)
    start = payload.find(b"%PDF-")
    if start != -1:
        end = payload.rfind(b"%%EOF")
        if end != -1 and end > start:
            end += 5
            return payload[start:end]
        return payload[start:]
    return payload


def _default_native_pdf_text(pdf_bytes: bytes) -> str:
    """Estrae testo nativo da PDF o P7M usando `pypdfium2` in modo thread-safe."""
    pdf_bytes = _unwrap_p7m_bytes(pdf_bytes)
    if not pdf_bytes or not pdf_bytes[:1024].lstrip().startswith(b"%PDF-"):
        return ""
    try:
        import pypdfium2 as pdfium

        with _PDFIUM_LOCK:
            doc = pdfium.PdfDocument(pdf_bytes)
            parts: List[str] = []
            try:
                for idx in range(len(doc)):
                    page = doc[idx]
                    textpage = None
                    try:
                        textpage = page.get_textpage()
                        parts.append(textpage.get_text_range() or "")
                    finally:
                        if textpage is not None:
                            textpage.close()
                        page.close()
            finally:
                doc.close()
        return "\n".join(parts).strip()
    except ImportError:
        return ""
    except Exception as exc:
        logger.debug("Estrazione testo nativo fallita: %s", exc)
        return ""


async def _default_bytes_fetch(
    url: str,
    timeout: float = 25.0,
    session: Any = None,
    referer: Optional[str] = None,
) -> bytes:
    headers = {"User-Agent": "AlboPretorioRegTechBot/2.0"}
    request_headers = dict(headers)
    if referer:
        request_headers["Referer"] = referer
    try:
        import aiohttp

        if session is not None:
            async with session.get(url, headers=request_headers) as resp:
                resp.raise_for_status()
                return await resp.read()
        client_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(
            timeout=client_timeout, headers=request_headers
        ) as own_session:
            async with own_session.get(url) as resp:
                resp.raise_for_status()
                return await resp.read()
    except ImportError:

        def _sync_get() -> bytes:
            response = requests.get(
                url,
                headers=request_headers,
                timeout=timeout,
            )
            response.raise_for_status()
            return response.content

        return await asyncio.to_thread(_sync_get)


def is_html_error_bytes(payload: bytes) -> bool:
    """Rileva HTML e XML restituiti al posto di un PDF, anche dopo commenti iniziali."""
    if not payload:
        return True
    head = payload[:8192].lstrip()
    if head.startswith(b"%PDF-") or b"%PDF-" in head:
        return False
    low = head.lower()
    if any(
        marker in low
        for marker in (
            b"<!doctype html",
            b"<html",
            b"<?xml",
            b"var openweb_csrf",
            b"si devono abilitare i javascript",
            b"mc_p_dettaglio",
            b"mc_gridev_dettaglio",
        )
    ):
        return True
    return b"detail-label" in low and b"detail-value" in low


def _extract_pdf_urls_from_detail_html(html_bytes: bytes, base_url: str) -> List[str]:
    """Estrae e ordina per priorità i link diretti PDF/allegati da una pagina HTML di dettaglio."""
    import urllib.parse as _up

    text = html_bytes.decode("utf-8", errors="replace")
    high_prio: List[str] = []
    low_prio: List[str] = []

    def _add(raw_url: str, is_high: bool) -> None:
        u = raw_url.strip()
        low = u.lower()
        if not u or low.startswith(("javascript:", "mailto:", "#")):
            return
        if "doc.php" in low and "&info" in low:
            return
        if low.endswith(
            (".css", ".js", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico")
        ):
            return
        full = _up.urljoin(base_url, u)
        target = high_prio if is_high else low_prio
        if full not in high_prio and full not in low_prio:
            target.append(full)

    # 1. Cerca href espliciti (alta priorità per endpoint documento, bassa per generico "download")
    for m in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', text, re.IGNORECASE):
        href = m.group(1).strip()
        low = href.lower()
        if any(
            p in low
            for p in (
                "getdoc.php",
                "doc.php",
                "mc_attachment.php",
                "mc_gridev_attachment.php",
                "download-allegato",
                "allegato/download",
                "scarica-allegato",
                "trasparenza/index/download",
                ".pdf",
                ".p7m",
            )
        ):
            _add(href, is_high=True)
        elif "download" in low:
            _add(href, is_high=False)

    # 2. Cerca link con testo "Scarica" (pagina intermedia "Dettagli file" di OpenWeb)
    for m in re.finditer(
        r'<a[^>]+href\s*=\s*["\']([^"\']+)["\'][^>]*>\s*(?:<[^>]+>\s*)*scarica\b',
        text,
        re.IGNORECASE,
    ):
        _add(m.group(1), is_high=True)

    # 3. Cerca onclick="window.open('...')" (Halleyweb mc_attachment / mc_gridev_dettaglio / getDoc.php)
    for m in re.finditer(
        r"window\.open\(\s*['\"]([^'\"]+)['\"]",
        text,
        re.IGNORECASE,
    ):
        cand = m.group(1).strip()
        cand_low = cand.lower()
        if any(
            bad in cand_low
            for bad in ("infocert", "dike", "guida_p7m", "privacy", "cookie")
        ):
            continue
        if any(
            k in cand_low
            for k in (
                "mc_attachment",
                "mc_gridev",
                "mc_download",
                "getdoc",
                "doc.php",
                "allegat",
                "download",
                "scarica",
                ".pdf",
                ".p7m",
            )
        ):
            _add(cand, is_high=True)

    for m in re.finditer(
        r"['\"]([^'\"]*(?:mc_attachment\.php|mc_gridev_attachment\.php|getDoc\.php|"
        r"[^'\"]+\.pdf(?:\.p7m)?)[^'\"]*)['\"]",
        text,
        re.IGNORECASE,
    ):
        _add(m.group(1), is_high=True)

    return high_prio + low_prio


def _select_pdf_url(atto_row: Dict[str, Any]) -> str:
    allegati_raw = atto_row.get("allegati_json") or "[]"
    try:
        allegati = (
            json.loads(allegati_raw)
            if isinstance(allegati_raw, str)
            else list(allegati_raw)
        )
    except Exception:
        allegati = []
    for url in allegati:
        if isinstance(url, str) and url.strip():
            return url.strip()
    return str(atto_row.get("dettaglio_url") or "").strip()


def _extract_structured_html_detail_text(html_bytes: bytes) -> str:
    """Estrae `detail-label` e `detail-value` da schede HTML senza PDF."""
    if not html_bytes:
        return ""
    text = html_bytes.decode("utf-8", errors="replace")
    if "detail-label" not in text.lower() or "detail-value" not in text.lower():
        return ""
    pairs = re.findall(
        r'class=["\'][^"\']*detail-label[^"\']*["\'][^>]*>(.*?)</div>\s*'
        r'<div[^>]*class=["\'][^"\']*detail-value[^"\']*["\'][^>]*>(.*?)</div>',
        text,
        re.IGNORECASE | re.DOTALL,
    )
    lines: List[str] = []
    for raw_k, raw_v in pairs:
        k = " ".join(re.sub(r"<[^>]+>", " ", raw_k).split())
        v = " ".join(re.sub(r"<[^>]+>", " ", raw_v).split())
        if k and v:
            lines.append(f"{k}: {v}")
    return "\n".join(lines).strip()


class Level1Worker:
    """Worker asincrono per download selettivo PDF ed estrazione testo nativo (Livello 1)."""

    def __init__(
        self,
        store: TerritorialStore,
        max_concurrency: int = 20,
        delay_per_domain: float = 1.0,
        min_native_chars: int = 80,
        fetcher: Optional[AsyncBytesFetcher] = None,
        text_extractor: Optional[NativeTextExtractor] = None,
    ) -> None:
        self.store = store
        self.max_concurrency = max(1, int(max_concurrency))
        self.rate_limiter = PerDomainRateLimiter(delay_per_domain=delay_per_domain)
        self.min_native_chars = int(min_native_chars)
        self.fetcher = fetcher
        self.text_extractor = text_extractor or _default_native_pdf_text

    async def _download(
        self,
        url: str,
        session: Any = None,
        referer: Optional[str] = None,
    ) -> bytes:
        await self.rate_limiter.acquire(url)
        if self.fetcher is not None:
            return await self.fetcher(url)
        return await _default_bytes_fetch(url, session=session, referer=referer)

    async def _resolve_pdf_bytes(self, url: str, session: Any = None) -> bytes:
        """Segui al massimo tre passaggi HTML e sei download prima del fallback."""
        initial_payload = await self._download(url, session=session)
        if not is_html_error_bytes(initial_payload):
            return initial_payload

        visited = {url}
        attempts = 0

        async def resolve_html(
            payload: bytes,
            current_url: str,
            depth: int,
        ) -> Optional[bytes]:
            nonlocal attempts
            if depth >= 3:
                return None
            candidates = _extract_pdf_urls_from_detail_html(payload, current_url)
            for candidate in candidates[:3]:
                if attempts >= 6:
                    break
                if candidate in visited:
                    continue
                visited.add(candidate)
                attempts += 1
                try:
                    candidate_bytes = await self._download(
                        candidate,
                        session=session,
                        referer=current_url,
                    )
                except Exception:
                    continue
                if not is_html_error_bytes(candidate_bytes):
                    return candidate_bytes
                resolved = await resolve_html(candidate_bytes, candidate, depth + 1)
                if resolved is not None:
                    return resolved
            return None

        resolved = await resolve_html(initial_payload, url, 0)
        return resolved if resolved is not None else initial_payload

    async def _process_one(
        self,
        atto: Dict[str, Any],
        semaphore: asyncio.Semaphore,
        session: Any = None,
    ) -> Dict[str, Any]:
        uid = atto["atto_uid"]
        url = _select_pdf_url(atto)
        if not url:
            self.store.update_ingestion_status(uid, "no_pdf_url")
            return {"outcome": "failed", "uid": uid, "error": "URL allegato mancante"}

        async with semaphore:
            try:
                pdf_bytes = await self._resolve_pdf_bytes(url, session=session)
                if is_html_error_bytes(pdf_bytes):
                    # Schede dettaglio PA valide ma senza PDF (pubblicazione scaduta per privacy, es. Halleyweb ZF)
                    detail_txt = _extract_structured_html_detail_text(pdf_bytes)
                    if len(detail_txt) >= 30:
                        sha256 = hashlib.sha256(
                            detail_txt.encode("utf-8", errors="ignore")
                        ).hexdigest()
                        entities = extract_structured_entities_fast(
                            detail_txt, doc_type=atto.get("tipologia") or "unknown"
                        )
                        self.store.save_extraction_result(
                            {
                                "atto_uid": uid,
                                "codice_istat": atto.get("codice_istat", ""),
                                "nome_comune": atto.get("nome_comune", ""),
                                "provincia": atto.get("provincia", ""),
                                "regione": atto.get("regione", ""),
                                "pdf_sha256": sha256,
                                "text_source": "html_detail_no_pdf",
                                "text_len": len(detail_txt),
                                **entities,
                            },
                            new_status="parsed_l1",
                        )
                        return {"outcome": "parsed_l1", "uid": uid}
                    self.store.update_ingestion_status(uid, "invalid_html_stub")
                    return {
                        "outcome": "failed",
                        "uid": uid,
                        "error": "Risposta HTML di errore al posto del PDF",
                    }

                sha256 = hashlib.sha256(pdf_bytes).hexdigest()

                # Deduplica binaria globale: riusa entità se PDF identico già processato
                cached = self.store.find_extraction_by_sha256(sha256)
                if cached is not None:
                    reused = {
                        "atto_uid": uid,
                        "codice_istat": atto.get("codice_istat", ""),
                        "nome_comune": atto.get("nome_comune", ""),
                        "provincia": atto.get("provincia", ""),
                        "regione": atto.get("regione", ""),
                        "pdf_sha256": sha256,
                        "text_source": cached.get("text_source", "native_pdf"),
                        "text_len": cached.get("text_len", 0),
                        "cig": cached.get("cig", ""),
                        "cup": cached.get("cup", ""),
                        "iban": cached.get("iban", ""),
                        "piva": cached.get("piva", ""),
                        "cf": cached.get("cf", ""),
                        "beneficiario_norm": cached.get("beneficiario_norm", ""),
                        "importo_max": cached.get("importo_max"),
                        "importi": cached.get("importi_json", "[]"),
                    }
                    self.store.save_extraction_result(reused, new_status="parsed_l1")
                    return {"outcome": "dedup", "uid": uid}

                text = await asyncio.to_thread(self.text_extractor, pdf_bytes)
                if len(text.strip()) < self.min_native_chars:
                    # PDF scansionato: scala a L2 OCR solo se ad alta priorità regolatore
                    triage_level = int(atto.get("triage_level", 1))
                    if triage_level >= int(TriageLevel.L2_PRIORITY):
                        self.store.update_ingestion_status(uid, "queued_l2_ocr")
                        return {"outcome": "escalated_l2", "uid": uid}
                    self.store.update_ingestion_status(uid, "needs_ocr_low_prio")
                    return {"outcome": "low_prio_scan", "uid": uid}

                from delibere_comunali.ingestion.document_classifier_v2 import (
                    classify_document_v2,
                )

                cls_v2 = classify_document_v2(
                    text,
                    metadata_tipologia=atto.get("tipologia", ""),
                    metadata_oggetto=atto.get("oggetto", ""),
                    metadata_date=atto.get("data_pubblicazione", ""),
                )
                entities = extract_structured_entities_fast(
                    text, doc_type=cls_v2.doc_type or atto.get("tipologia", "")
                )
                self.store.save_extraction_result(
                    {
                        "atto_uid": uid,
                        "codice_istat": atto.get("codice_istat", ""),
                        "nome_comune": atto.get("nome_comune", ""),
                        "provincia": atto.get("provincia", ""),
                        "regione": atto.get("regione", ""),
                        "pdf_sha256": sha256,
                        "text_source": "native_pdf",
                        "text_len": len(text),
                        **entities,
                    },
                    new_status="parsed_l1",
                )
                return {"outcome": "parsed_l1", "uid": uid}
            except Exception as exc:
                self.store.update_ingestion_status(uid, "error_l1")
                return {"outcome": "failed", "uid": uid, "error": str(exc)}

    async def process_queue(
        self,
        provincia: Optional[str] = None,
        limit: int = 100,
        min_triage_level: int = 1,
    ) -> Level1BatchResult:
        t0 = time.monotonic()
        queued = self.store.get_queued_atti(
            min_triage_level=min_triage_level,
            provincia=provincia,
            limit=limit,
        )
        semaphore = asyncio.Semaphore(self.max_concurrency)
        aio_session = None
        if self.fetcher is None:
            try:
                import aiohttp

                connector = aiohttp.TCPConnector(
                    limit=self.max_concurrency, ttl_dns_cache=300
                )
                aio_session = aiohttp.ClientSession(
                    connector=connector,
                    timeout=aiohttp.ClientTimeout(total=25.0),
                    headers={"User-Agent": "AlboPretorioRegTechBot/2.0"},
                )
            except ImportError:
                aio_session = None
        try:
            outcomes = await asyncio.gather(
                *(self._process_one(a, semaphore, session=aio_session) for a in queued)
            )
        finally:
            if aio_session is not None:
                await aio_session.close()

        res = Level1BatchResult(processed=len(queued))
        for out in outcomes:
            kind = out["outcome"]
            if kind == "parsed_l1":
                res.parsed_l1 += 1
            elif kind == "dedup":
                res.parsed_l1 += 1
                res.dedup_hits += 1
            elif kind == "escalated_l2":
                res.escalated_l2_ocr += 1
            elif kind == "low_prio_scan":
                res.skipped_low_prio_scan += 1
            else:
                res.failed += 1
                res.errors[out["uid"]] = out.get("error", "unknown")

        res.duration_sec = round(time.monotonic() - t0, 3)
        return res
