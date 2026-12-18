"""
Importer locale per popolare rapidamente `TerritorialStore` (`data/territorial.db`)
a partire dalle cartelle `data/<comune>/albo_download/` già scaricate in locale
(senza dover rifare lo scraping HTTP).

Supporta:
- Risoluzione automatica del nome cartella (es. `avella`, `baiano`, `mugnano_del_cardinale`)
  contro l'anagrafica nazionale ISTAT (`mappatura_comuni_integrata.csv`).
- Import dei metadati (`albo_metadati.csv`) con Triage v2.
- Estrazione veloce delle entità validate (`P.IVA`, `CF`, `IBAN` MOD-97, `CIG`, `CUP`,
  `beneficiario_norm`, `importi`) da tutti i file `texts/*.txt`.
- Indicizzazione opzionale in SQLite FTS5 (`TerritorialHybridRAG` + `DocumentSegmenter`).
"""

from __future__ import annotations

import csv
import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from delibere_comunali.ingestion.level1_worker import extract_structured_entities_fast
from delibere_comunali.ingestion.territorial_store import (
    TerritorialStore,
    normalize_istat,
)
from delibere_comunali.ingestion.triage import triage_atto
from delibere_comunali.rag.territorial_rag import TerritorialHybridRAG

logger = logging.getLogger(__name__)


@dataclass
class LocalImportReport:
    enti_found: int = 0
    enti_imported: int = 0
    metadati_rows: int = 0
    texts_extracted: int = 0
    fts_chunks_indexed: int = 0
    duration_sec: float = 0.0
    per_ente: Dict[str, Dict[str, Any]] = field(default_factory=dict)


def _norm_comune_name(name: str) -> str:
    s = re.sub(r"[_\-]+", " ", (name or "").strip().lower())
    s = re.sub(r"\s+", " ", s)
    return s


def _resolve_comune(
    store: TerritorialStore,
    folder_name: str,
    lookup: Dict[str, Dict[str, Any]],
) -> Tuple[str, str, str, str]:
    """
    Risolve il nome cartella locale in `(codice_istat, nome_comune, provincia, regione)`.
    Se non presente nell'anagrafica ISTAT, registra un record fallback `LOCAL_<NAME>`
    per garantire l'integrità referenziale SQLite.
    """
    norm = _norm_comune_name(folder_name)
    match = lookup.get(norm)
    if match:
        return (
            normalize_istat(match["codice_istat"]),
            match["nome_comune"],
            match.get("provincia") or "",
            match.get("regione") or "",
        )

    # Fallback: registra un comune locale così le FK non falliscono mai
    safe_code = "LOCAL_" + re.sub(r"[^A-Z0-9]+", "_", norm.upper()).strip("_")[:24]
    display_name = norm.title()
    with store._connect() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO comuni (
                codice_istat, nome_comune, provincia, regione, is_active
            ) VALUES (?, ?, '', '', 1)
            """,
            (safe_code, display_name),
        )
    return (safe_code, display_name, "", "")


def _build_comuni_lookup(store: TerritorialStore) -> Dict[str, Dict[str, Any]]:
    lookup: Dict[str, Dict[str, Any]] = {}
    with store._connect() as conn:
        rows = conn.execute(
            "SELECT codice_istat, nome_comune, provincia, regione FROM comuni"
        ).fetchall()
    for r in rows:
        d = dict(r)
        lookup[_norm_comune_name(d["nome_comune"])] = d
    return lookup


def _infer_tipologia_from_stem(stem: str) -> str:
    low = (stem or "").lower()
    if "vistocontabile" in low or "visto_contabile" in low:
        return "Visto Contabile"
    if "liquidaz" in low:
        return "Liquidazione"
    if "determina" in low:
        return "Determinazione"
    if "delibera" in low:
        return "Delibera"
    if "ordinanz" in low:
        return "Ordinanza"
    if "decreto" in low:
        return "Decreto"
    if "bando" in low or "avviso" in low:
        return "Avviso"
    return ""


def _is_html_error_stub(text: str) -> bool:
    if len(text) > 1800:
        return False
    low = text.lower()
    return (
        "var openweb_csrf" in low
        or "si devono abilitare i javascript" in low
    )


def import_local_data_dir(
    store: TerritorialStore,
    data_dir: str | Path = "data",
    mapping_csv: Optional[str | Path] = "mappatura_comuni_integrata.csv",
    index_fts: bool = True,
    max_texts_per_ente: Optional[int] = None,
) -> LocalImportReport:
    """
    Scansiona tutte le sottocartelle ente in `data_dir` (es. `data/avella/albo_download/`)
    e importa metadati, entità estratte da `texts/*.txt` e indice FTS5 in `store`.
    """
    t0 = time.monotonic()
    base = Path(data_dir)
    if mapping_csv:
        m_path = Path(mapping_csv)
        if not m_path.exists():
            alt_path = base / m_path.name
            if alt_path.exists():
                m_path = alt_path
        if m_path.exists():
            store.upsert_comuni_from_csv(m_path)

    lookup = _build_comuni_lookup(store)
    rag = TerritorialHybridRAG(store=store) if index_fts else None

    report = LocalImportReport()
    if not base.exists():
        return report

    # Supporta sia `data/<ente>/albo_download/` sia una singola cartella `albo_download/`
    candidate_dirs: List[Tuple[str, Path]] = []
    if (base / "albo_metadati.csv").exists() or (base / "texts").is_dir():
        candidate_dirs.append((base.parent.name or "ente", base))
    else:
        for child in sorted(base.iterdir()):
            if not child.is_dir():
                continue
            # Evita di importare una cartella legacy `data/albo_download/` come finto comune
            if child.name.lower() == "albo_download":
                continue
            albo_dir = child / "albo_download" if (child / "albo_download").is_dir() else child
            if (albo_dir / "albo_metadati.csv").exists() or (albo_dir / "texts").is_dir():
                candidate_dirs.append((child.name, albo_dir))

    report.enti_found = len(candidate_dirs)

    for folder_name, albo_dir in candidate_dirs:
        codice_istat, nome_comune, provincia, regione = _resolve_comune(store, folder_name, lookup)
        ente_meta_count = 0
        ente_txt_count = 0
        ente_fts_count = 0

        # 1. Import metadati (`albo_metadati.csv`)
        meta_csv = albo_dir / "albo_metadati.csv"
        if meta_csv.exists():
            import ast as _ast

            meta_records: List[Dict[str, Any]] = []
            with meta_csv.open("r", encoding="utf-8", errors="replace", newline="") as f:
                for row in csv.DictReader(f):
                    tip = row.get("tipologia") or ""
                    ogg = row.get("oggetto") or row.get("titolo") or ""
                    det_url = row.get("dettaglio_url") or row.get("page_url") or ""
                    raw_all = (row.get("allegati") or "").strip()
                    parsed_allegati: List[str] = []
                    if raw_all and raw_all != "[]":
                        try:
                            val = _ast.literal_eval(raw_all)
                            if isinstance(val, (list, tuple)):
                                parsed_allegati = [str(u).strip() for u in val if str(u).strip()]
                        except Exception:
                            if raw_all.startswith("http"):
                                parsed_allegati = [raw_all]
                    hint = f"{det_url} {raw_all}"
                    dec = triage_atto(
                        tipologia=tip,
                        oggetto=ogg,
                        has_attachments=bool(parsed_allegati),
                        filename_hint=hint,
                    )
                    meta_records.append(
                        {
                            "codice_istat": codice_istat,
                            "nome_comune": nome_comune,
                            "provincia": provincia,
                            "regione": regione,
                            "numero_atto": row.get("numero") or "",
                            "data_pubblicazione": row.get("data_pubblicazione") or "",
                            "tipologia": tip,
                            "oggetto": ogg,
                            "dettaglio_url": det_url,
                            "allegati": parsed_allegati,
                            "triage_level": int(dec.level),
                            "triage_score": dec.score,
                            "triage_reason": dec.reason_summary,
                            "ingestion_status": dec.ingestion_status,
                        }
                    )
            if meta_records:
                store.upsert_atti_batch(meta_records)
                ente_meta_count = len(meta_records)

        # 2. Import testi estratti (`texts/*.txt`) + PDF locali privi di `.txt` (`pdf/*.pdf`) -> entità validate + FTS5
        texts_dir = albo_dir / "texts"
        pdf_dir = albo_dir / "pdf"
        source_files: List[Tuple[Path, bool]] = []  # (path, is_pdf_direct)
        seen_stems = set()
        if texts_dir.is_dir():
            for tf in sorted(texts_dir.glob("*.txt")):
                source_files.append((tf, False))
                seen_stems.add(tf.stem)
        if pdf_dir.is_dir():
            for pf in sorted(pdf_dir.glob("*.pdf")):
                if pf.stem not in seen_stems:
                    source_files.append((pf, True))
                    seen_stems.add(pf.stem)

        if source_files:
            if max_texts_per_ente is not None and max_texts_per_ente > 0:
                source_files = source_files[: int(max_texts_per_ente)]

            txt_meta_batch: List[Dict[str, Any]] = []
            txt_ext_payloads: List[Tuple[Dict[str, Any], str]] = []

            for tf, is_pdf_direct in source_files:
                if is_pdf_direct:
                    from delibere_comunali.ingestion.level1_worker import (
                        _default_native_pdf_text,
                    )

                    raw_text = _default_native_pdf_text(tf.read_bytes())
                    if not raw_text.strip() or _is_html_error_stub(raw_text):
                        continue
                    text_source = "local_pdf_native"
                else:
                    raw_text = tf.read_text(encoding="utf-8", errors="replace")
                    if not raw_text.strip() or _is_html_error_stub(raw_text):
                        continue
                    text_source = "local_txt"
                    # Molti .txt legacy v1 risultano troncati a 1200 caratteri prima del DISPOSITIVO:
                    # se esiste il PDF nativo corrispondente in `pdf/`, estraiamo il testo integrale.
                    if len(raw_text.strip()) <= 1250 and pdf_dir.is_dir():
                        cand_pdf = pdf_dir / f"{tf.stem}.pdf"
                        if cand_pdf.is_file():
                            from delibere_comunali.ingestion.level1_worker import (
                                _default_native_pdf_text,
                            )

                            pdf_txt = _default_native_pdf_text(cand_pdf.read_bytes())
                            if len(pdf_txt) > len(raw_text):
                                raw_text = pdf_txt
                                text_source = "local_pdf_native"

                uid = hashlib.sha256(f"{codice_istat}|local_txt|{tf.name}".encode("utf-8")).hexdigest()
                text_sha = hashlib.sha256(raw_text.encode("utf-8", errors="ignore")).hexdigest()
                from delibere_comunali.ingestion.document_classifier_v2 import classify_document_v2

                cls_v2 = classify_document_v2(raw_text, filename=tf.name)
                tip_inf = cls_v2.doc_type
                ent = extract_structured_entities_fast(raw_text, doc_type=tip_inf)

                txt_meta_batch.append(
                    {
                        "atto_uid": uid,
                        "codice_istat": codice_istat,
                        "nome_comune": nome_comune,
                        "provincia": provincia,
                        "regione": regione,
                        "numero_atto": tf.stem[:40],
                        "data_pubblicazione": cls_v2.extracted_date,
                        "tipologia": tip_inf,
                        "oggetto": cls_v2.extracted_oggetto,
                        "dettaglio_url": str(tf),
                        "allegati": [],
                        "triage_level": 2 if cls_v2.is_key_document else 1,
                        "triage_score": 65 if cls_v2.is_key_document else 20,
                        "triage_reason": cls_v2.key_doc_category,
                        "ingestion_status": "parsed_l1",
                    }
                )
                txt_ext_payloads.append(
                    (
                        {
                            "atto_uid": uid,
                            "codice_istat": codice_istat,
                            "nome_comune": nome_comune,
                            "provincia": provincia,
                            "regione": regione,
                            "pdf_sha256": text_sha,
                            "text_source": text_source,
                            "text_len": len(raw_text),
                            **ent,
                        },
                        raw_text,
                    )
                )

            if txt_meta_batch:
                store.upsert_atti_batch(txt_meta_batch)
                store.save_extraction_results_batch(
                    [ext_row for ext_row, _ in txt_ext_payloads],
                    new_status="parsed_l1",
                )
                if rag is not None:
                    ente_fts_count += rag.index_acts_batch(
                        [
                            {
                                "atto_uid": ext_row["atto_uid"],
                                "codice_istat": codice_istat,
                                "provincia": provincia,
                                "regione": regione,
                                "text": raw_text,
                            }
                            for ext_row, raw_text in txt_ext_payloads
                        ]
                    )
                ente_txt_count = len(txt_ext_payloads)

        store.mark_comune_ingested(codice_istat, "local_import_ok")
        report.enti_imported += 1
        report.metadati_rows += ente_meta_count
        report.texts_extracted += ente_txt_count
        report.fts_chunks_indexed += ente_fts_count
        report.per_ente[nome_comune] = {
            "codice_istat": codice_istat,
            "provincia": provincia,
            "metadati_rows": ente_meta_count,
            "texts_extracted": ente_txt_count,
            "fts_chunks_indexed": ente_fts_count,
        }

    report.duration_sec = round(time.monotonic() - t0, 3)
    return report
