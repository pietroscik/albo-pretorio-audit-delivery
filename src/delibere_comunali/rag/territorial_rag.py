"""
RAG Territoriale Ibrido v2 (Regolatore / SupTech):
- Chunking semantico per sezioni logiche tramite `DocumentSegmenter`
  (Intestazione / Premesse / Dispositivo / Visto Contabile) invece di tagli fissi.
- Ricerca ibrida (Hybrid Search): SQLite FTS5 BM25 (match esatto su CIG, P.IVA,
  CF, IBAN, riferimenti normativi, ditte) + retriever denso opzionale fusi tramite
  Reciprocal Rank Fusion (RRF).
- Citazioni strutturate e auditabili per ogni risultato (Comune, Atto, Data,
  Sezione, CIG, P.IVA, Importo, URL, Estratto).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from delibere_comunali.ingestion.territorial_store import TerritorialStore

logger = logging.getLogger(__name__)

# Optional dense retriever signature: (query, scope_dict, limit) -> List[(atto_uid, section_type, snippet, dense_score)]
DenseRetriever = Callable[[str, Dict[str, Optional[str]], int], List[Dict[str, Any]]]


@dataclass(frozen=True)
class DocumentChunk:
    section_type: str
    chunk_index: int
    text: str


def _split_long_text(text: str, max_chars: int = 1500, overlap: int = 150) -> List[str]:
    clean = (text or "").strip()
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]
    chunks: List[str] = []
    step = max(1, max_chars - overlap)
    start = 0
    while start < len(clean):
        end = min(len(clean), start + max_chars)
        chunks.append(clean[start:end].strip())
        if end >= len(clean):
            break
        start += step
    return chunks


def chunk_document_by_sections(
    text: str,
    max_chunk_chars: int = 1500,
    overlap: int = 150,
) -> List[DocumentChunk]:
    """
    Suddivide il testo di un atto amministrativo rispettando le sezioni logiche
    identificate da `DocumentSegmenter` (Intestazione, Premesse, Dispositivo,
    Visto Contabile, ecc.), evitando di spezzare clausole e dispositivi a metà.
    """
    if not text or not text.strip():
        return []

    chunks: List[DocumentChunk] = []
    idx = 0
    try:
        from delibere_comunali.parsing.document_segmenter import DocumentSegmenter

        segmenter = DocumentSegmenter()
        sections = segmenter.segment(text)
        for sec in sections:
            sec_text = (sec.text or "").strip()
            if not sec_text:
                continue
            sec_label = getattr(sec.section_type, "value", str(sec.section_type))
            for part in _split_long_text(sec_text, max_chars=max_chunk_chars, overlap=overlap):
                chunks.append(DocumentChunk(section_type=sec_label, chunk_index=idx, text=part))
                idx += 1
    except Exception as exc:
        logger.debug("Fallback chunking piatto (DocumentSegmenter non disponibile): %s", exc)

    if not chunks:
        for part in _split_long_text(text, max_chars=max_chunk_chars, overlap=overlap):
            chunks.append(DocumentChunk(section_type="FULL_TEXT", chunk_index=idx, text=part))
            idx += 1

    return chunks


class TerritorialHybridRAG:
    """
    Motore di ricerca e retrieval ibrido multi-comune su `TerritorialStore`.
    Combina SQLite FTS5 (BM25) con un retriever vettoriale opzionale via RRF.
    """

    def __init__(
        self,
        store: TerritorialStore,
        dense_retriever: Optional[DenseRetriever] = None,
        rrf_k: int = 60,
    ) -> None:
        self.store = store
        self.dense_retriever = dense_retriever
        self.rrf_k = int(rrf_k)

    def index_act_text(
        self,
        atto_uid: str,
        codice_istat: str,
        provincia: str,
        regione: str,
        text: str,
        max_chunk_chars: int = 1500,
        overlap: int = 150,
    ) -> int:
        """Indicizza un atto suddividendolo per sezioni logiche nello store FTS5."""
        chunks = chunk_document_by_sections(
            text, max_chunk_chars=max_chunk_chars, overlap=overlap
        )
        if not chunks:
            return 0
        rows = [
            {
                "atto_uid": atto_uid,
                "codice_istat": codice_istat,
                "provincia": provincia,
                "regione": regione,
                "section_type": c.section_type,
                "chunk_index": c.chunk_index,
                "content": c.text,
            }
            for c in chunks
        ]
        return self.store.index_document_chunks(atto_uid, rows)

    def index_acts_batch(
        self,
        acts: Iterable[Dict[str, Any]],
        max_chunk_chars: int = 1500,
        overlap: int = 150,
    ) -> int:
        """
        Indicizza un batch di atti in un'unica transazione SQLite FTS5
        (riduce drasticamente l'overhead di I/O rispetto alle chiamate singole).
        """
        batch: List[Tuple[str, List[Dict[str, Any]]]] = []
        for act in acts:
            chunks = chunk_document_by_sections(
                act.get("text") or "",
                max_chunk_chars=max_chunk_chars,
                overlap=overlap,
            )
            if not chunks:
                continue
            uid = act["atto_uid"]
            rows = [
                {
                    "atto_uid": uid,
                    "codice_istat": act.get("codice_istat", ""),
                    "provincia": act.get("provincia", ""),
                    "regione": act.get("regione", ""),
                    "section_type": c.section_type,
                    "chunk_index": c.chunk_index,
                    "content": c.text,
                }
                for c in chunks
            ]
            batch.append((uid, rows))
        if not batch:
            return 0
        return self.store.index_document_chunks_batch(batch)

    def search(
        self,
        query: str,
        provincia: Optional[str] = None,
        regione: Optional[str] = None,
        codice_istat: Optional[str] = None,
        nome_comune: Optional[str] = None,
        section_type: Optional[str] = None,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """
        Esegue ricerca ibrida (FTS5 BM25 + dense opzionale via Reciprocal Rank Fusion)
        restituendo citazioni strutturate e auditabili.
        """
        fetch_k = max(limit * 3, 20)
        fts_hits = self.store.search_fts(
            query=query,
            provincia=provincia,
            regione=regione,
            codice_istat=codice_istat,
            nome_comune=nome_comune,
            section_type=section_type,
            limit=fetch_k,
        )

        dense_hits: List[Dict[str, Any]] = []
        if self.dense_retriever is not None:
            scope = {"provincia": provincia, "regione": regione, "codice_istat": codice_istat}
            try:
                dense_hits = self.dense_retriever(query, scope, fetch_k) or []
            except Exception as exc:
                logger.warning("Dense retriever fallback a solo FTS5: %s", exc)

        # Reciprocal Rank Fusion keyed by (atto_uid, chunk_index) or atto_uid
        fused: Dict[Tuple[str, int], Dict[str, Any]] = {}

        for rank, hit in enumerate(fts_hits, start=1):
            key = (hit["atto_uid"], int(hit.get("chunk_index", 0)))
            rrf_add = 1.0 / (self.rrf_k + rank)
            entry = fused.get(key)
            if entry is None:
                fused[key] = {**hit, "rrf_score": rrf_add, "retrieval_sources": ["fts5"]}
            else:
                entry["rrf_score"] += rrf_add
                entry["retrieval_sources"].append("fts5")

        for rank, hit in enumerate(dense_hits, start=1):
            key = (hit["atto_uid"], int(hit.get("chunk_index", 0)))
            rrf_add = 1.0 / (self.rrf_k + rank)
            entry = fused.get(key)
            if entry is None:
                fused[key] = {**hit, "rrf_score": rrf_add, "retrieval_sources": ["dense"]}
            else:
                entry["rrf_score"] += rrf_add
                if "dense" not in entry["retrieval_sources"]:
                    entry["retrieval_sources"].append("dense")

        ranked = sorted(fused.values(), key=lambda x: x["rrf_score"], reverse=True)[:limit]
        for item in ranked:
            item["rrf_score"] = round(float(item["rrf_score"]), 6)
        return ranked
