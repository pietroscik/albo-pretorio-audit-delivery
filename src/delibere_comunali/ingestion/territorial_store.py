"""
Store territoriale unificato per la vigilanza multi-comune (v2).

Utilizza SQLite in modalità WAL (zero infrastruttura esterna in locale,
concorrenza sicura in lettura/scrittura e schema SQL ANSI facilmente
portabile su PostgreSQL).
"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS comuni (
    codice_istat TEXT PRIMARY KEY,
    nome_comune TEXT NOT NULL,
    provincia TEXT,
    regione TEXT,
    codice_belfiore TEXT,
    url_albo_pretorio TEXT,
    homepage_url TEXT,
    scraper_adapter TEXT,
    is_active INTEGER NOT NULL DEFAULT 1,
    last_ingested_at TEXT,
    last_status TEXT
);

CREATE TABLE IF NOT EXISTS atti_metadati (
    atto_uid TEXT PRIMARY KEY,
    codice_istat TEXT NOT NULL,
    nome_comune TEXT,
    provincia TEXT,
    regione TEXT,
    numero_atto TEXT,
    data_pubblicazione TEXT,
    tipologia TEXT,
    oggetto TEXT,
    dettaglio_url TEXT,
    allegati_json TEXT,
    triage_level INTEGER NOT NULL DEFAULT 0,
    triage_score INTEGER NOT NULL DEFAULT 0,
    triage_reason TEXT,
    ingestion_status TEXT NOT NULL DEFAULT 'metadata_only',
    first_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (codice_istat) REFERENCES comuni(codice_istat)
);

CREATE TABLE IF NOT EXISTS ingestion_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    scope TEXT,
    comuni_total INTEGER NOT NULL DEFAULT 0,
    comuni_ok INTEGER NOT NULL DEFAULT 0,
    comuni_failed INTEGER NOT NULL DEFAULT 0,
    atti_seen INTEGER NOT NULL DEFAULT 0,
    atti_new INTEGER NOT NULL DEFAULT 0,
    atti_l1_queued INTEGER NOT NULL DEFAULT 0,
    atti_l2_queued INTEGER NOT NULL DEFAULT 0,
    duration_sec REAL
);

CREATE TABLE IF NOT EXISTS atti_estratti (
    atto_uid TEXT PRIMARY KEY,
    codice_istat TEXT NOT NULL,
    nome_comune TEXT,
    provincia TEXT,
    regione TEXT,
    pdf_sha256 TEXT,
    text_source TEXT NOT NULL DEFAULT 'native_pdf',
    text_len INTEGER NOT NULL DEFAULT 0,
    cig TEXT,
    cup TEXT,
    iban TEXT,
    piva TEXT,
    cf TEXT,
    beneficiario_norm TEXT,
    importo_max REAL,
    importi_json TEXT,
    extracted_at TEXT NOT NULL,
    FOREIGN KEY (atto_uid) REFERENCES atti_metadati(atto_uid)
);

CREATE INDEX IF NOT EXISTS idx_comuni_prov_reg ON comuni(provincia, regione);
CREATE INDEX IF NOT EXISTS idx_atti_istat_data ON atti_metadati(codice_istat, data_pubblicazione);
CREATE INDEX IF NOT EXISTS idx_atti_prov_reg ON atti_metadati(provincia, regione);
CREATE INDEX IF NOT EXISTS idx_atti_triage_status ON atti_metadati(triage_level, ingestion_status);
CREATE INDEX IF NOT EXISTS idx_estratti_benef_prov ON atti_estratti(beneficiario_norm, provincia);
CREATE INDEX IF NOT EXISTS idx_estratti_piva ON atti_estratti(piva);
CREATE INDEX IF NOT EXISTS idx_estratti_iban ON atti_estratti(iban);
CREATE INDEX IF NOT EXISTS idx_estratti_cig ON atti_estratti(cig);
CREATE INDEX IF NOT EXISTS idx_estratti_sha256 ON atti_estratti(pdf_sha256);
CREATE INDEX IF NOT EXISTS idx_meta_prov_status_triage ON atti_metadati(provincia, ingestion_status, triage_level, triage_score DESC);
CREATE INDEX IF NOT EXISTS idx_estratti_prov_istat ON atti_estratti(provincia, codice_istat);

CREATE VIRTUAL TABLE IF NOT EXISTS atti_chunks_fts USING fts5(
    atto_uid UNINDEXED,
    codice_istat UNINDEXED,
    provincia UNINDEXED,
    regione UNINDEXED,
    section_type UNINDEXED,
    chunk_index UNINDEXED,
    content,
    tokenize='unicode61 remove_diacritics 2'
);
"""


def compute_atto_uid(
    codice_istat: str,
    dettaglio_url: str = "",
    numero_atto: str = "",
    data_pubblicazione: str = "",
    oggetto: str = "",
) -> str:
    """Genera una chiave deterministica SHA-256 per deduplicare gli atti per ente."""
    istat = normalize_istat(codice_istat or "")
    url_clean = (dettaglio_url or "").strip()
    url_low = url_clean.lower()
    # Se l'URL è un link HTTP univoco di atto (es. id_pubbl=, albo_dettagli.php?id=),
    # ancora la chiave a (codice_istat, url) così variazioni di maiuscole/testo non creano duplicati.
    if url_low.startswith(("http://", "https://")) and any(
        tok in url_low
        for tok in ("id_pubbl=", "albo_dettagli", "mc_p_dettaglio", "getdoc.php", "doc.php", "dettaglio_atto", "id=")
    ):
        key_material = f"{istat}|{url_clean}"
    else:
        key_material = "|".join(
            [
                istat,
                url_clean,
                (numero_atto or "").strip(),
                (data_pubblicazione or "").strip(),
                (oggetto or "").strip().lower()[:200],
            ]
        )
    return hashlib.sha256(key_material.encode("utf-8", errors="ignore")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_istat(code: str) -> str:
    """Normalizza il codice ISTAT a 6 cifre con zero-padding (es. '64007' -> '064007')."""
    s = (code or "").strip()
    return s.zfill(6) if s.isdigit() and len(s) < 6 else s


def _is_wsl_drvfs_path(path: Path) -> bool:
    """Rileva percorsi Windows montati via DrvFs/9p in WSL (`/mnt/<drive>/...`), dove SQLite WAL/SHM può corrompersi."""
    try:
        resolved = str(path.resolve())
    except Exception:
        resolved = str(path)
    return len(resolved) >= 7 and resolved.startswith("/mnt/") and resolved[5].isalpha() and resolved[6] == "/"


class TerritorialStore:
    """Repository SQL territoriale per anagrafica comuni, metadati atti e code di triage."""

    def __init__(self, db_path: str | Path = "data/territorial.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._use_safe_journal = _is_wsl_drvfs_path(self.db_path)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        if self._use_safe_journal:
            conn.execute("PRAGMA journal_mode=DELETE;")
            conn.execute("PRAGMA synchronous=FULL;")
        else:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def upsert_comuni_from_csv(self, csv_path: str | Path) -> int:
        """Importa o aggiorna l'anagrafica comuni da `mappatura_comuni_integrata.csv`."""
        path = Path(csv_path)
        rows_to_upsert: List[Tuple[Any, ...]] = []
        with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                codice_istat = normalize_istat(row.get("codice_istat") or "")
                nome_comune = (row.get("nome_comune") or "").strip()
                if not codice_istat or not nome_comune:
                    continue
                is_active_raw = str(row.get("is_active", "1")).strip().lower()
                is_active = 0 if is_active_raw in ("0", "false", "no") else 1
                rows_to_upsert.append(
                    (
                        codice_istat,
                        nome_comune,
                        (row.get("provincia") or "").strip().upper(),
                        (row.get("regione") or "").strip(),
                        (row.get("codice_belfiore") or "").strip().upper(),
                        (row.get("url_albo_pretorio") or "").strip(),
                        (row.get("homepage_url") or "").strip(),
                        (row.get("scraper_adapter") or "").strip(),
                        is_active,
                    )
                )

        sql = """
        INSERT INTO comuni (
            codice_istat, nome_comune, provincia, regione, codice_belfiore,
            url_albo_pretorio, homepage_url, scraper_adapter, is_active
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(codice_istat) DO UPDATE SET
            nome_comune = excluded.nome_comune,
            provincia = excluded.provincia,
            regione = excluded.regione,
            codice_belfiore = excluded.codice_belfiore,
            url_albo_pretorio = CASE
                WHEN excluded.url_albo_pretorio != '' THEN excluded.url_albo_pretorio
                ELSE comuni.url_albo_pretorio
            END,
            homepage_url = CASE
                WHEN excluded.homepage_url != '' THEN excluded.homepage_url
                ELSE comuni.homepage_url
            END,
            scraper_adapter = CASE
                WHEN excluded.scraper_adapter != '' AND LOWER(excluded.scraper_adapter) != 'unknown' THEN excluded.scraper_adapter
                ELSE comuni.scraper_adapter
            END,
            is_active = excluded.is_active
        """
        with self._connect() as conn:
            conn.executemany(sql, rows_to_upsert)
        return len(rows_to_upsert)

    def get_comuni_targets(
        self,
        provincia: Optional[str] = None,
        regione: Optional[str] = None,
        only_with_url: bool = True,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Restituisce i comuni filtrati per ambito territoriale pronti per l'ingestion."""
        clauses = ["is_active = 1"]
        params: List[Any] = []
        if only_with_url:
            clauses.append("url_albo_pretorio IS NOT NULL AND TRIM(url_albo_pretorio) != ''")
        if provincia:
            clauses.append("UPPER(provincia) = UPPER(?)")
            params.append(provincia.strip())
        if regione:
            clauses.append("LOWER(regione) = LOWER(?)")
            params.append(regione.strip())

        query = f"SELECT * FROM comuni WHERE {' AND '.join(clauses)} ORDER BY nome_comune"
        if limit is not None and limit > 0:
            query += " LIMIT ?"
            params.append(int(limit))

        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def mark_comune_ingested(self, codice_istat: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE comuni SET last_ingested_at = ?, last_status = ? WHERE codice_istat = ?",
                (_utc_now_iso(), status, codice_istat),
            )

    def upsert_atti_batch(self, records: Iterable[Dict[str, Any]]) -> Tuple[int, int]:
        """
        Inserisce/aggiorna un batch di atti in modo idempotente (delta upsert).

        Returns:
            Tupla `(new_count, updated_count)`.
        """
        now = _utc_now_iso()
        prepared: List[Dict[str, Any]] = []
        for rec in records:
            codice_istat = normalize_istat(rec.get("codice_istat", ""))
            uid = rec.get("atto_uid") or compute_atto_uid(
                codice_istat=codice_istat,
                dettaglio_url=rec.get("dettaglio_url", ""),
                numero_atto=rec.get("numero_atto", ""),
                data_pubblicazione=rec.get("data_pubblicazione", ""),
                oggetto=rec.get("oggetto", ""),
            )
            allegati = rec.get("allegati", [])
            allegati_json = (
                allegati if isinstance(allegati, str) else json.dumps(allegati, ensure_ascii=False)
            )
            prepared.append(
                {
                    "atto_uid": uid,
                    "codice_istat": codice_istat,
                    "nome_comune": rec.get("nome_comune", ""),
                    "provincia": (rec.get("provincia") or "").upper(),
                    "regione": rec.get("regione", ""),
                    "numero_atto": rec.get("numero_atto", ""),
                    "data_pubblicazione": rec.get("data_pubblicazione", ""),
                    "tipologia": rec.get("tipologia", ""),
                    "oggetto": rec.get("oggetto", ""),
                    "dettaglio_url": rec.get("dettaglio_url", ""),
                    "allegati_json": allegati_json,
                    "triage_level": int(rec.get("triage_level", 0)),
                    "triage_score": int(rec.get("triage_score", 0)),
                    "triage_reason": rec.get("triage_reason", ""),
                    "ingestion_status": rec.get("ingestion_status", "metadata_only"),
                }
            )

        if not prepared:
            return (0, 0)

        new_count = 0
        updated_count = 0
        with self._connect() as conn:
            existing_uids = set()
            uids = [p["atto_uid"] for p in prepared]
            for i in range(0, len(uids), 500):
                chunk = uids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT atto_uid FROM atti_metadati WHERE atto_uid IN ({placeholders})",
                    chunk,
                ).fetchall()
                existing_uids.update(r["atto_uid"] for r in rows)

            for p in prepared:
                if p["atto_uid"] in existing_uids:
                    updated_count += 1
                else:
                    new_count += 1
                    existing_uids.add(p["atto_uid"])

            conn.executemany(
                """
                INSERT INTO atti_metadati (
                    atto_uid, codice_istat, nome_comune, provincia, regione,
                    numero_atto, data_pubblicazione, tipologia, oggetto,
                    dettaglio_url, allegati_json, triage_level, triage_score,
                    triage_reason, ingestion_status, first_seen_at, updated_at
                ) VALUES (
                    :atto_uid, :codice_istat, :nome_comune, :provincia, :regione,
                    :numero_atto, :data_pubblicazione, :tipologia, :oggetto,
                    :dettaglio_url, :allegati_json, :triage_level, :triage_score,
                    :triage_reason, :ingestion_status, :now, :now
                )
                ON CONFLICT(atto_uid) DO UPDATE SET
                    tipologia = COALESCE(NULLIF(excluded.tipologia, ''), atti_metadati.tipologia),
                    oggetto = COALESCE(NULLIF(excluded.oggetto, ''), atti_metadati.oggetto),
                    allegati_json = CASE
                        WHEN excluded.allegati_json != '[]' THEN excluded.allegati_json
                        ELSE atti_metadati.allegati_json
                    END,
                    triage_level = MAX(atti_metadati.triage_level, excluded.triage_level),
                    triage_score = MAX(atti_metadati.triage_score, excluded.triage_score),
                    triage_reason = COALESCE(NULLIF(excluded.triage_reason, ''), atti_metadati.triage_reason),
                    updated_at = excluded.updated_at
                """,
                [{**p, "now": now} for p in prepared],
            )
        return (new_count, updated_count)

    def get_queued_atti(
        self,
        min_triage_level: int = 1,
        provincia: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Restituisce la coda prioritaria di atti da scaricare/parsare (Livello 1/2)."""
        clauses = ["triage_level >= ?", "ingestion_status IN ('queued_l1', 'queued_l2')"]
        params: List[Any] = [int(min_triage_level)]
        if provincia:
            clauses.append("UPPER(provincia) = UPPER(?)")
            params.append(provincia.strip())
        params.append(int(limit))
        query = (
            f"SELECT * FROM atti_metadati WHERE {' AND '.join(clauses)} "
            "ORDER BY triage_level DESC, triage_score DESC, data_pubblicazione DESC LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def record_run(self, summary: Dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO ingestion_runs (
                    run_id, started_at, finished_at, scope,
                    comuni_total, comuni_ok, comuni_failed,
                    atti_seen, atti_new, atti_l1_queued, atti_l2_queued, duration_sec
                ) VALUES (
                    :run_id, :started_at, :finished_at, :scope,
                    :comuni_total, :comuni_ok, :comuni_failed,
                    :atti_seen, :atti_new, :atti_l1_queued, :atti_l2_queued, :duration_sec
                )
                """,
                summary,
            )

    def get_territorial_summary(
        self,
        provincia: Optional[str] = None,
        regione: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Calcola KPI territoriali aggregati istantanei per il regolatore."""
        c_clauses: List[str] = ["is_active = 1"]
        a_clauses: List[str] = ["1 = 1"]
        c_params: List[Any] = []
        a_params: List[Any] = []

        if provincia:
            c_clauses.append("UPPER(provincia) = UPPER(?)")
            a_clauses.append("UPPER(provincia) = UPPER(?)")
            c_params.append(provincia.strip())
            a_params.append(provincia.strip())
        if regione:
            c_clauses.append("LOWER(regione) = LOWER(?)")
            a_clauses.append("LOWER(regione) = LOWER(?)")
            c_params.append(regione.strip())
            a_params.append(regione.strip())

        with self._connect() as conn:
            comuni_row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS comuni_totali,
                    SUM(CASE WHEN url_albo_pretorio IS NOT NULL AND TRIM(url_albo_pretorio) != '' THEN 1 ELSE 0 END) AS comuni_mappati,
                    SUM(CASE WHEN last_ingested_at IS NOT NULL THEN 1 ELSE 0 END) AS comuni_ingeriti
                FROM comuni
                WHERE {' AND '.join(c_clauses)}
                """,
                c_params,
            ).fetchone()

            atti_row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS atti_totali,
                    SUM(CASE WHEN triage_level = 0 THEN 1 ELSE 0 END) AS atti_l0_skip,
                    SUM(CASE WHEN triage_level = 1 THEN 1 ELSE 0 END) AS atti_l1_native,
                    SUM(CASE WHEN triage_level = 2 THEN 1 ELSE 0 END) AS atti_l2_priority
                FROM atti_metadati
                WHERE {' AND '.join(a_clauses)}
                """,
                a_params,
            ).fetchone()

        atti_totali = int(atti_row["atti_totali"] or 0)
        atti_skip = int(atti_row["atti_l0_skip"] or 0)
        pdf_reduction_pct = round((atti_skip / atti_totali) * 100.0, 1) if atti_totali else 0.0

        return {
            "scope": {"provincia": provincia, "regione": regione},
            "comuni_totali": int(comuni_row["comuni_totali"] or 0),
            "comuni_mappati": int(comuni_row["comuni_mappati"] or 0),
            "comuni_ingeriti": int(comuni_row["comuni_ingeriti"] or 0),
            "atti_totali": atti_totali,
            "atti_l0_skip": atti_skip,
            "atti_l1_native": int(atti_row["atti_l1_native"] or 0),
            "atti_l2_priority": int(atti_row["atti_l2_priority"] or 0),
            "pdf_reduction_pct": pdf_reduction_pct,
        }

    def find_extraction_by_sha256(self, pdf_sha256: str) -> Optional[Dict[str, Any]]:
        """Deduplica globale: verifica se un PDF con lo stesso SHA-256 è già stato estratto."""
        if not pdf_sha256:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM atti_estratti WHERE pdf_sha256 = ? LIMIT 1",
                (pdf_sha256,),
            ).fetchone()
        return dict(row) if row else None

    def update_ingestion_status(self, atto_uid: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE atti_metadati SET ingestion_status = ?, updated_at = ? WHERE atto_uid = ?",
                (status, _utc_now_iso(), atto_uid),
            )

    def save_extraction_result(self, extraction: Dict[str, Any], new_status: str = "parsed_l1") -> None:
        """Salva le entità estratte in `atti_estratti` e aggiorna lo stato in `atti_metadati`."""
        now = _utc_now_iso()
        importi = extraction.get("importi", [])
        importi_json = (
            importi if isinstance(importi, str) else json.dumps(importi, ensure_ascii=False)
        )
        payload = {
            "atto_uid": extraction["atto_uid"],
            "codice_istat": normalize_istat(extraction.get("codice_istat", "")),
            "nome_comune": extraction.get("nome_comune", ""),
            "provincia": (extraction.get("provincia") or "").upper(),
            "regione": extraction.get("regione", ""),
            "pdf_sha256": extraction.get("pdf_sha256", ""),
            "text_source": extraction.get("text_source", "native_pdf"),
            "text_len": int(extraction.get("text_len", 0)),
            "cig": (extraction.get("cig") or "").upper(),
            "cup": (extraction.get("cup") or "").upper(),
            "iban": (extraction.get("iban") or "").upper(),
            "piva": (extraction.get("piva") or "").strip(),
            "cf": (extraction.get("cf") or "").upper().strip(),
            "beneficiario_norm": (extraction.get("beneficiario_norm") or "").upper().strip(),
            "importo_max": extraction.get("importo_max"),
            "importi_json": importi_json,
            "extracted_at": now,
        }
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO atti_estratti (
                    atto_uid, codice_istat, nome_comune, provincia, regione,
                    pdf_sha256, text_source, text_len, cig, cup, iban, piva, cf,
                    beneficiario_norm, importo_max, importi_json, extracted_at
                ) VALUES (
                    :atto_uid, :codice_istat, :nome_comune, :provincia, :regione,
                    :pdf_sha256, :text_source, :text_len, :cig, :cup, :iban, :piva, :cf,
                    :beneficiario_norm, :importo_max, :importi_json, :extracted_at
                )
                ON CONFLICT(atto_uid) DO UPDATE SET
                    pdf_sha256 = excluded.pdf_sha256,
                    text_source = excluded.text_source,
                    text_len = excluded.text_len,
                    cig = excluded.cig,
                    cup = excluded.cup,
                    iban = excluded.iban,
                    piva = excluded.piva,
                    cf = excluded.cf,
                    beneficiario_norm = excluded.beneficiario_norm,
                    importo_max = excluded.importo_max,
                    importi_json = excluded.importi_json,
                    extracted_at = excluded.extracted_at
                """,
                payload,
            )
            conn.execute(
                "UPDATE atti_metadati SET ingestion_status = ?, updated_at = ? WHERE atto_uid = ?",
                (new_status, now, payload["atto_uid"]),
            )

    def save_extraction_results_batch(
        self,
        extractions: Iterable[Dict[str, Any]],
        new_status: str = "parsed_l1",
    ) -> int:
        """Salva un batch di estrazioni in `atti_estratti` e aggiorna `atti_metadati` in una sola transazione."""
        now = _utc_now_iso()
        payloads: List[Dict[str, Any]] = []
        status_updates: List[Tuple[str, str, str]] = []
        for extraction in extractions:
            importi = extraction.get("importi", [])
            importi_json = (
                importi if isinstance(importi, str) else json.dumps(importi, ensure_ascii=False)
            )
            uid = extraction["atto_uid"]
            payloads.append(
                {
                    "atto_uid": uid,
                    "codice_istat": normalize_istat(extraction.get("codice_istat", "")),
                    "nome_comune": extraction.get("nome_comune", ""),
                    "provincia": (extraction.get("provincia") or "").upper(),
                    "regione": extraction.get("regione", ""),
                    "pdf_sha256": extraction.get("pdf_sha256", ""),
                    "text_source": extraction.get("text_source", "native_pdf"),
                    "text_len": int(extraction.get("text_len", 0)),
                    "cig": (extraction.get("cig") or "").upper(),
                    "cup": (extraction.get("cup") or "").upper(),
                    "iban": (extraction.get("iban") or "").upper(),
                    "piva": (extraction.get("piva") or "").strip(),
                    "cf": (extraction.get("cf") or "").upper().strip(),
                    "beneficiario_norm": (extraction.get("beneficiario_norm") or "").upper().strip(),
                    "importo_max": extraction.get("importo_max"),
                    "importi_json": importi_json,
                    "extracted_at": now,
                }
            )
            status_updates.append((new_status, now, uid))

        if not payloads:
            return 0

        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO atti_estratti (
                    atto_uid, codice_istat, nome_comune, provincia, regione,
                    pdf_sha256, text_source, text_len, cig, cup, iban, piva, cf,
                    beneficiario_norm, importo_max, importi_json, extracted_at
                ) VALUES (
                    :atto_uid, :codice_istat, :nome_comune, :provincia, :regione,
                    :pdf_sha256, :text_source, :text_len, :cig, :cup, :iban, :piva, :cf,
                    :beneficiario_norm, :importo_max, :importi_json, :extracted_at
                )
                ON CONFLICT(atto_uid) DO UPDATE SET
                    pdf_sha256 = excluded.pdf_sha256,
                    text_source = excluded.text_source,
                    text_len = excluded.text_len,
                    cig = excluded.cig,
                    cup = excluded.cup,
                    iban = excluded.iban,
                    piva = excluded.piva,
                    cf = excluded.cf,
                    beneficiario_norm = excluded.beneficiario_norm,
                    importo_max = excluded.importo_max,
                    importi_json = excluded.importi_json,
                    extracted_at = excluded.extracted_at
                """,
                payloads,
            )
            conn.executemany(
                "UPDATE atti_metadati SET ingestion_status = ?, updated_at = ? WHERE atto_uid = ?",
                status_updates,
            )
        return len(payloads)

    def get_extracted_atti(
        self,
        provincia: Optional[str] = None,
        regione: Optional[str] = None,
        nome_comune: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Restituisce tutti gli atti estratti nell'ambito territoriale (join con metadati)."""
        clauses = ["1 = 1"]
        params: List[Any] = []
        if provincia:
            clauses.append("UPPER(e.provincia) = UPPER(?)")
            params.append(provincia.strip())
        if regione:
            clauses.append("LOWER(e.regione) = LOWER(?)")
            params.append(regione.strip())
        if nome_comune:
            clauses.append("LOWER(e.nome_comune) = LOWER(?)")
            params.append(nome_comune.strip())

        query = f"""
            SELECT
                e.*,
                m.numero_atto,
                m.data_pubblicazione,
                m.tipologia,
                m.oggetto,
                m.dettaglio_url,
                m.triage_level,
                m.triage_score,
                m.triage_reason
            FROM atti_estratti e
            JOIN atti_metadati m ON m.atto_uid = e.atto_uid
            WHERE {' AND '.join(clauses)}
            ORDER BY e.provincia, e.nome_comune, m.data_pubblicazione DESC
        """
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def index_document_chunks(
        self,
        atto_uid: str,
        chunks: Iterable[Dict[str, Any]],
    ) -> int:
        """Indicizza (o re-indicizza) i chunk testuali di un atto nell'indice SQLite FTS5."""
        rows = [
            (
                atto_uid,
                normalize_istat(c.get("codice_istat", "")),
                (c.get("provincia") or "").upper(),
                c.get("regione", ""),
                c.get("section_type", "FULL_TEXT"),
                int(c.get("chunk_index", idx)),
                c.get("content", ""),
            )
            for idx, c in enumerate(chunks)
            if (c.get("content") or "").strip()
        ]
        with self._connect() as conn:
            conn.execute("DELETE FROM atti_chunks_fts WHERE atto_uid = ?", (atto_uid,))
            if rows:
                conn.executemany(
                    """
                    INSERT INTO atti_chunks_fts (
                        atto_uid, codice_istat, provincia, regione,
                        section_type, chunk_index, content
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
        return len(rows)

    def index_document_chunks_batch(
        self,
        doc_chunks: Iterable[Tuple[str, Iterable[Dict[str, Any]]]],
    ) -> int:
        """Indicizza (o re-indicizza) un batch di atti in FTS5 in una singola transazione SQLite."""
        uids_to_clear: List[Tuple[str]] = []
        all_rows: List[Tuple[str, str, str, str, str, int, str]] = []
        for atto_uid, chunks in doc_chunks:
            uids_to_clear.append((atto_uid,))
            for idx, c in enumerate(chunks):
                content = c.get("content") or ""
                if not content.strip():
                    continue
                all_rows.append(
                    (
                        atto_uid,
                        normalize_istat(c.get("codice_istat", "")),
                        (c.get("provincia") or "").upper(),
                        c.get("regione", ""),
                        c.get("section_type", "FULL_TEXT"),
                        int(c.get("chunk_index", idx)),
                        content,
                    )
                )
        if not uids_to_clear:
            return 0
        with self._connect() as conn:
            conn.executemany("DELETE FROM atti_chunks_fts WHERE atto_uid = ?", uids_to_clear)
            if all_rows:
                conn.executemany(
                    """
                    INSERT INTO atti_chunks_fts (
                        atto_uid, codice_istat, provincia, regione,
                        section_type, chunk_index, content
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    all_rows,
                )
        return len(all_rows)

    def search_fts(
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
        Ricerca lessicale BM25 su SQLite FTS5 con filtri territoriali e join sui metadati/entità
        per produrre citazioni strutturate e auditabili.
        """
        import re as _re

        tokens = _re.findall(r"[0-9A-Za-zÀ-ÿ]+", (query or "").strip())
        if not tokens:
            return []
        fts_query = " AND ".join(f'"{t}"' for t in tokens)

        clauses = ["atti_chunks_fts MATCH ?"]
        params: List[Any] = [fts_query]
        if provincia:
            clauses.append("UPPER(f.provincia) = UPPER(?)")
            params.append(provincia.strip())
        if regione:
            clauses.append("LOWER(f.regione) = LOWER(?)")
            params.append(regione.strip())
        if codice_istat:
            clauses.append("f.codice_istat = ?")
            params.append(normalize_istat(codice_istat))
        if nome_comune:
            clauses.append("LOWER(m.nome_comune) = LOWER(?)")
            params.append(nome_comune.strip())
        if section_type:
            clauses.append("UPPER(f.section_type) = UPPER(?)")
            params.append(section_type.strip())
        params.append(int(limit))

        sql = f"""
            SELECT
                f.atto_uid,
                f.codice_istat,
                f.provincia,
                f.regione,
                f.section_type,
                CAST(f.chunk_index AS INTEGER) AS chunk_index,
                snippet(atti_chunks_fts, 6, '[', ']', '...', 24) AS snippet,
                bm25(atti_chunks_fts) AS bm25_rank,
                m.nome_comune,
                m.numero_atto,
                m.data_pubblicazione,
                m.tipologia,
                m.oggetto,
                m.dettaglio_url,
                e.cig,
                e.piva,
                e.beneficiario_norm,
                e.importo_max
            FROM atti_chunks_fts f
            LEFT JOIN atti_metadati m ON m.atto_uid = f.atto_uid
            LEFT JOIN atti_estratti e ON e.atto_uid = f.atto_uid
            WHERE {' AND '.join(clauses)}
            ORDER BY bm25_rank ASC
            LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_queued_l2_ocr(
        self,
        provincia: Optional[str] = None,
        regione: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Restituisce gli atti scansionati ad alta priorità in coda per OCR mirato (Livello 2)."""
        clauses = ["ingestion_status = 'queued_l2_ocr'"]
        params: List[Any] = []
        if provincia:
            clauses.append("UPPER(provincia) = UPPER(?)")
            params.append(provincia.strip())
        if regione:
            clauses.append("LOWER(regione) = LOWER(?)")
            params.append(regione.strip())
        params.append(int(limit))
        query = (
            f"SELECT * FROM atti_metadati WHERE {' AND '.join(clauses)} "
            "ORDER BY triage_score DESC, data_pubblicazione DESC LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def requeue_invalid_html_stubs(self, provincia: Optional[str] = None) -> int:
        """Rimette in coda `queued_l1` gli atti precedentemente falliti come `invalid_html_stub`."""
        clauses = ["ingestion_status = 'invalid_html_stub'"]
        params: List[Any] = []
        if provincia:
            clauses.append("UPPER(provincia) = UPPER(?)")
            params.append(provincia.strip())
        sql = f"UPDATE atti_metadati SET ingestion_status = 'queued_l1' WHERE {' AND '.join(clauses)}"
        with self._connect() as conn:
            cur = conn.execute(sql, params)
            conn.commit()
            return int(cur.rowcount)

