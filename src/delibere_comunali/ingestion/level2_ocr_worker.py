"""
Worker Livello 2 — OCR mirato sui soli atti scansionati ad alta priorità (`queued_l2_ocr`).

Ottimizzazioni per scalabilità CPU:
- Processa esclusivamente la coda `queued_l2_ocr` prodotta da `Level1Worker` (~2-5% del corpus).
- Rendering a **180 DPI** (anziché 300 DPI) e selezione **pagine mirate**
  (`select_target_page_indices`: prime 2 pagine + ultime 2 pagine, dove risiedono
  intestazione, dispositivo e visto contabile, evitando di fare OCR su 40 pagine di allegati tecnici).
- Deduplica SHA-256 + estrazione entità validate (CIG, CUP, P.IVA, CF, IBAN MOD-97, importi)
  + indicizzazione automatica in SQLite FTS5 (`TerritorialHybridRAG`).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from delibere_comunali.ingestion.level0_harvester import PerDomainRateLimiter
from delibere_comunali.ingestion.level1_worker import (
    _PDFIUM_LOCK,
    AsyncBytesFetcher,
    _default_bytes_fetch,
    _select_pdf_url,
    extract_structured_entities_fast,
)
from delibere_comunali.ingestion.territorial_store import TerritorialStore

logger = logging.getLogger(__name__)

# OCR extractor signature: (pdf_bytes, dpi, max_pages) -> str
TargetedOCRExtractor = Callable[[bytes, int, int], str]


@dataclass
class Level2BatchResult:
    processed: int = 0
    parsed_l2: int = 0
    dedup_hits: int = 0
    empty_ocr: int = 0
    fts_chunks_indexed: int = 0
    failed: int = 0
    duration_sec: float = 0.0
    errors: Dict[str, str] = field(default_factory=dict)


def select_target_page_indices(total_pages: int, max_pages: int = 4) -> List[int]:
    """
    Seleziona gli indici di pagina (0-based) più informativi di un atto amministrativo:
    prime pagine (intestazione/premesse/dispositivo) + ultime pagine (dispositivo/visto contabile).
    """
    if total_pages <= 0 or max_pages <= 0:
        return []
    if total_pages <= max_pages:
        return list(range(total_pages))

    head_count = (max_pages + 1) // 2
    tail_count = max_pages - head_count
    head = list(range(head_count))
    tail = list(range(total_pages - tail_count, total_pages)) if tail_count > 0 else []
    return sorted(set(head + tail))


def _default_targeted_ocr(pdf_bytes: bytes, dpi: int = 180, max_pages: int = 4) -> str:
    """Esegue OCR mirato (Tesseract `ita`) solo sulle pagine selezionate via `pypdfium2` (thread-safe)."""
    if not pdf_bytes or not pdf_bytes[:1024].lstrip().startswith(b"%PDF-"):
        return ""
    try:
        import pypdfium2 as pdfium
        import pytesseract
    except ImportError as exc:
        raise RuntimeError(
            "pypdfium2 e pytesseract sono richiesti per Level2OCRWorker"
        ) from exc

    images = []
    with _PDFIUM_LOCK:
        doc = pdfium.PdfDocument(pdf_bytes)
        try:
            indices = select_target_page_indices(len(doc), max_pages=max_pages)
            scale = dpi / 72.0
            for idx in indices:
                page = doc[idx]
                try:
                    bitmap = page.render(scale=scale)
                    images.append(bitmap.to_pil().convert("L"))
                finally:
                    page.close()
        finally:
            doc.close()

    # Tesseract gira fuori dal lock PDFium così l'OCR resta parallelo sui thread
    parts: List[str] = []
    for pil_img in images:
        txt = pytesseract.image_to_string(pil_img, lang="ita") or ""
        if txt.strip():
            parts.append(txt.strip())
    return "\n\n".join(parts).strip()


class Level2OCRWorker:
    """Worker asincrono per OCR mirato sulla coda `queued_l2_ocr`."""

    def __init__(
        self,
        store: TerritorialStore,
        max_concurrency: int = 4,
        delay_per_domain: float = 1.0,
        dpi: int = 180,
        max_pages: int = 4,
        min_ocr_chars: int = 40,
        index_fts: bool = True,
        fetcher: Optional[AsyncBytesFetcher] = None,
        ocr_extractor: Optional[TargetedOCRExtractor] = None,
    ) -> None:
        self.store = store
        self.max_concurrency = max(1, int(max_concurrency))
        self.rate_limiter = PerDomainRateLimiter(delay_per_domain=delay_per_domain)
        self.dpi = int(dpi)
        self.max_pages = int(max_pages)
        self.min_ocr_chars = int(min_ocr_chars)
        self.index_fts = bool(index_fts)
        self.fetcher = fetcher
        self.ocr_extractor = ocr_extractor or _default_targeted_ocr

    async def _download(self, url: str) -> bytes:
        await self.rate_limiter.acquire(url)
        if self.fetcher is not None:
            return await self.fetcher(url)
        return await _default_bytes_fetch(url)

    async def _process_one(
        self,
        atto: Dict[str, Any],
        semaphore: asyncio.Semaphore,
    ) -> Dict[str, Any]:
        uid = atto["atto_uid"]
        url = _select_pdf_url(atto)
        if not url:
            self.store.update_ingestion_status(uid, "no_pdf_url")
            return {"outcome": "failed", "uid": uid, "error": "URL allegato mancante"}

        async with semaphore:
            try:
                pdf_bytes = await self._download(url)
                sha256 = hashlib.sha256(pdf_bytes).hexdigest()

                cached = self.store.find_extraction_by_sha256(sha256)
                if cached is not None:
                    self.store.save_extraction_result(
                        {
                            "atto_uid": uid,
                            "codice_istat": atto.get("codice_istat", ""),
                            "nome_comune": atto.get("nome_comune", ""),
                            "provincia": atto.get("provincia", ""),
                            "regione": atto.get("regione", ""),
                            "pdf_sha256": sha256,
                            "text_source": cached.get("text_source", "ocr_targeted"),
                            "text_len": cached.get("text_len", 0),
                            "cig": cached.get("cig", ""),
                            "cup": cached.get("cup", ""),
                            "iban": cached.get("iban", ""),
                            "piva": cached.get("piva", ""),
                            "cf": cached.get("cf", ""),
                            "beneficiario_norm": cached.get("beneficiario_norm", ""),
                            "importo_max": cached.get("importo_max"),
                            "importi": cached.get("importi_json", "[]"),
                        },
                        new_status="parsed_l2",
                    )
                    return {"outcome": "dedup", "uid": uid, "chunks": 0}

                text = await asyncio.to_thread(
                    self.ocr_extractor, pdf_bytes, self.dpi, self.max_pages
                )
                if len((text or "").strip()) < self.min_ocr_chars:
                    self.store.update_ingestion_status(uid, "ocr_empty")
                    return {"outcome": "empty_ocr", "uid": uid, "chunks": 0}

                entities = extract_structured_entities_fast(
                    text, doc_type=atto.get("tipologia", "")
                )
                self.store.save_extraction_result(
                    {
                        "atto_uid": uid,
                        "codice_istat": atto.get("codice_istat", ""),
                        "nome_comune": atto.get("nome_comune", ""),
                        "provincia": atto.get("provincia", ""),
                        "regione": atto.get("regione", ""),
                        "pdf_sha256": sha256,
                        "text_source": "ocr_targeted",
                        "text_len": len(text),
                        **entities,
                    },
                    new_status="parsed_l2",
                )

                chunks_indexed = 0
                if self.index_fts:
                    from delibere_comunali.rag.territorial_rag import TerritorialHybridRAG

                    rag = TerritorialHybridRAG(store=self.store)
                    chunks_indexed = rag.index_act_text(
                        atto_uid=uid,
                        codice_istat=atto.get("codice_istat", ""),
                        provincia=atto.get("provincia", ""),
                        regione=atto.get("regione", ""),
                        text=text,
                    )
                return {"outcome": "parsed_l2", "uid": uid, "chunks": chunks_indexed}
            except Exception as exc:
                self.store.update_ingestion_status(uid, "error_l2")
                logger.warning("Errore OCR Livello 2 su %s: %s", uid, exc)
                return {"outcome": "failed", "uid": uid, "error": str(exc), "chunks": 0}

    async def process_queue(
        self,
        provincia: Optional[str] = None,
        regione: Optional[str] = None,
        limit: int = 50,
    ) -> Level2BatchResult:
        t0 = time.monotonic()
        queued = self.store.get_queued_l2_ocr(
            provincia=provincia, regione=regione, limit=limit
        )
        semaphore = asyncio.Semaphore(self.max_concurrency)
        outcomes = await asyncio.gather(*(self._process_one(a, semaphore) for a in queued))

        res = Level2BatchResult(processed=len(queued))
        for out in outcomes:
            kind = out["outcome"]
            res.fts_chunks_indexed += int(out.get("chunks", 0))
            if kind == "parsed_l2":
                res.parsed_l2 += 1
            elif kind == "dedup":
                res.parsed_l2 += 1
                res.dedup_hits += 1
            elif kind == "empty_ocr":
                res.empty_ocr += 1
            else:
                res.failed += 1
                res.errors[out["uid"]] = out.get("error", "unknown")

        res.duration_sec = round(time.monotonic() - t0, 3)
        return res
