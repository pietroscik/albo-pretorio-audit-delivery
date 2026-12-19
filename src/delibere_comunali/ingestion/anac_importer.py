"""
Importer pluriennale ANAC Open Data / BDNCP (`dati.anticorruzione.it`) per `TerritorialStore`.

Consente di caricare 3–5+ anni di serie storiche ufficiali di appalti pubblici (CIG, CUP,
Stazione Appaltante, Aggiudicatario, P.IVA/CF, importo lotto/aggiudicazione, procedura, anno)
da file locali (`.csv`, `.csv.zip`, `.json`, `.jsonl`, `.ndjson`), cartelle o URL diretti,
fondendoli nativamente nello stesso schema SQLite degli atti dell'Albo Pretorio.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
import time
import unicodedata
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from delibere_comunali.ingestion.level1_worker import normalize_beneficiario
from delibere_comunali.ingestion.territorial_store import TerritorialStore, compute_atto_uid
from delibere_comunali.patterns.albo_patterns import is_valid_italian_piva

logger = logging.getLogger(__name__)


@dataclass
class AnacImportResult:
    rows_read: int = 0
    rows_matched: int = 0
    rows_imported: int = 0
    comuni_matched: int = 0
    years_covered: List[int] = field(default_factory=list)
    duration_sec: float = 0.0


def _norm_comune_key(name: str) -> str:
    """Normalizza il nome di un Comune italiano per il matching robusto con ANAC BDNCP."""
    if not name:
        return ""
    s = unicodedata.normalize("NFKD", str(name))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.upper().strip()
    # Rimuove eventuali sigle provincia tra parentesi es. "(AV)"
    s = re.sub(r"\([A-Z]{2}\)", " ", s)
    # Rimuove prefissi istituzionali ANAC ("COMUNE DI ", "AMMINISTRAZIONE COMUNALE DI ", "CITTA DI ")
    s = re.sub(
        r"^(?:AMMINISTRAZIONE\s+COMUNALE\s+DI|COMUNE\s+DI|CITTA\s+DI|MUNICIPIO\s+DI)\s+",
        "",
        s,
    )
    # Rimuove eventuali suffissi tipo "- AREA TECNICA", "- UFFICIO ..."
    s = re.split(r"\s+[-–]\s+", s, maxsplit=1)[0]
    s = re.sub(r"[^A-Z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _parse_anac_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if 0.0 < val <= 50_000_000.0 else None
    s = str(raw).strip().replace("€", "").replace(" ", "")
    if not s:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) <= 2:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    try:
        val = float(s)
        return val if 0.0 < val <= 50_000_000.0 else None
    except ValueError:
        return None


def _extract_year(date_str: str, fallback_year: Any = None) -> Optional[int]:
    if fallback_year is not None:
        m_y = re.search(r"(20\d{2}|19\d{2})", str(fallback_year))
        if m_y:
            return int(m_y.group(1))
    if date_str:
        m = re.search(r"(20\d{2}|19\d{2})", str(date_str))
        if m:
            return int(m.group(1))
    return None


def _first_non_empty(d: Dict[str, Any], keys: Tuple[str, ...]) -> str:
    for k in keys:
        v = d.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _extract_anac_record(raw: Dict[str, Any]) -> Dict[str, Any]:
    """
    Normalizza un record ANAC (CSV BDNCP, XML/JSON L.190 o OCDS) nei campi canonici
    compatibili con `TerritorialStore`.
    """
    # Normalizza chiavi in lowercase per tollerare varianti ANAC (CIG vs cig vs codice_cig)
    low: Dict[str, Any] = {str(k).strip().lower(): v for k, v in raw.items()}

    cig = _first_non_empty(low, ("cig", "codice_cig", "id_cig")).upper()
    cup = _first_non_empty(low, ("cup", "codice_cup", "cod_cup")).upper()
    oggetto = _first_non_empty(
        low,
        ("oggetto_lotto", "oggetto_gara", "oggetto", "descrizione", "title"),
    )

    sa_name = _first_non_empty(
        low,
        (
            "denominazione_amministrazione_appaltante",
            "denominazione_stazione_appaltante",
            "stazione_appaltante",
            "amministrazione_appaltante",
            "ente",
        ),
    )
    if not sa_name and isinstance(low.get("stazioneappaltante"), dict):
        sa_name = str(low["stazioneappaltante"].get("denominazione") or "").strip()

    procedura = _first_non_empty(
        low,
        ("tipo_scelta_contraente", "scelta_contraente", "modalita_realizzazione", "procedura"),
    ) or "Appalto ANAC"

    data_pub = _first_non_empty(
        low,
        (
            "data_pubblicazione",
            "datapubblicazione",
            "data_creazione",
            "datacreazione",
            "data_comunicazione",
            "data_aggiudicazione",
            "dataaggiudicazione",
            "data_inizio",
        ),
    )
    anno = _extract_year(data_pub, low.get("anno_pubblicazione") or low.get("anno"))

    # Importo: preferisci importo_aggiudicazione / somme_liquidate, altrimenti importo_lotto / gara
    importo: Optional[float] = None
    for imp_key in (
        "importo_aggiudicazione",
        "importoaggiudicazione",
        "importo_lotto",
        "importo_complessivo_gara",
        "importo_somme_liquidate",
        "importo",
    ):
        val = _parse_anac_float(low.get(imp_key))
        if val is not None:
            importo = val
            break

    # Aggiudicatario: supporta sia colonne piatte CSV sia lista JSON `aggiudicatari`
    benef_raw = _first_non_empty(
        low,
        (
            "denominazione_aggiudicatario",
            "ragione_sociale",
            "aggiudicatario",
            "denominazione_operatore",
            "beneficiario",
        ),
    )
    cf_piva_raw = _first_non_empty(
        low,
        (
            "piva_aggiudicatario",
            "cf_aggiudicatario",
            "codice_fiscale_aggiudicatario",
            "codice_fiscale_operatore",
            "piva",
            "cf",
        ),
    )
    agg_list = low.get("aggiudicatari")
    if (not benef_raw or not cf_piva_raw) and isinstance(agg_list, list) and agg_list:
        first_agg = agg_list[0]
        if isinstance(first_agg, dict):
            if not benef_raw:
                benef_raw = str(
                    first_agg.get("ragioneSociale")
                    or first_agg.get("denominazione")
                    or ""
                ).strip()
            if not cf_piva_raw:
                cf_piva_raw = str(
                    first_agg.get("codiceFiscale")
                    or first_agg.get("partitaIva")
                    or ""
                ).strip()

    cf_clean = re.sub(r"[^A-Z0-9]", "", cf_piva_raw.upper())
    piva = cf_clean if (len(cf_clean) == 11 and is_valid_italian_piva(cf_clean)) else ""
    cf = cf_clean if len(cf_clean) in (11, 16) else ""

    return {
        "cig": cig,
        "cup": cup,
        "oggetto": oggetto[:300],
        "sa_name": sa_name,
        "procedura": procedura[:120],
        "data_pubblicazione": data_pub[:20] if data_pub else (f"{anno}-01-01" if anno else ""),
        "anno": anno,
        "importo_max": importo,
        "piva": piva,
        "cf": cf,
        "beneficiario_norm": normalize_beneficiario(benef_raw),
    }


def _iter_csv_stream(text_stream: io.TextIOBase) -> Iterator[Dict[str, Any]]:
    sample = text_stream.read(4096)
    text_stream.seek(0)
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    reader = csv.DictReader(text_stream, delimiter=delimiter)
    for row in reader:
        if row:
            yield row


def _iter_json_stream(text_stream: io.TextIOBase) -> Iterator[Dict[str, Any]]:
    first_non_ws = ""
    pos = text_stream.tell()
    while True:
        ch = text_stream.read(1)
        if not ch:
            return
        if not ch.isspace():
            first_non_ws = ch
            break
    text_stream.seek(pos)

    if first_non_ws == "[":
        data = json.load(text_stream)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    yield item
    else:
        # JSONL / NDJSON oppure singolo oggetto con chiave "data"/"releases"/"rows"
        raw_txt = text_stream.read().strip()
        if not raw_txt:
            return
        try:
            obj = json.loads(raw_txt)
            if isinstance(obj, dict):
                for list_key in ("data", "releases", "rows", "items", "gare"):
                    if isinstance(obj.get(list_key), list):
                        for item in obj[list_key]:
                            if isinstance(item, dict):
                                yield item
                        return
                yield obj
                return
        except json.JSONDecodeError:
            pass
        for line in raw_txt.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    yield item
            except json.JSONDecodeError:
                continue


def _iter_source_records(source: str | Path) -> Iterator[Dict[str, Any]]:
    """Legge record grezzi da un file locale (`.csv`, `.json`, `.jsonl`, `.zip`), directory o URL HTTP."""
    src_str = str(source).strip()
    if src_str.lower().startswith(("http://", "https://")):
        req = urllib.request.Request(
            src_str, headers={"User-Agent": "AlboPretorioRegTechBot/2.0"}
        )
        with urllib.request.urlopen(req, timeout=60.0) as resp:
            payload = resp.read()
        low_u = src_str.lower()
        if low_u.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                for name in zf.namelist():
                    if name.lower().endswith((".csv", ".json", ".jsonl", ".ndjson")):
                        with zf.open(name) as member:
                            txt = io.TextIOWrapper(member, encoding="utf-8", errors="replace")
                            if name.lower().endswith(".csv"):
                                yield from _iter_csv_stream(txt)
                            else:
                                yield from _iter_json_stream(txt)
        elif low_u.endswith((".json", ".jsonl", ".ndjson")):
            yield from _iter_json_stream(io.StringIO(payload.decode("utf-8", errors="replace")))
        else:
            yield from _iter_csv_stream(io.StringIO(payload.decode("utf-8", errors="replace")))
        return

    path = Path(src_str)
    if path.is_dir():
        for child in sorted(path.rglob("*")):
            if child.is_file() and child.suffix.lower() in (".csv", ".json", ".jsonl", ".ndjson", ".zip"):
                yield from _iter_source_records(child)
        return

    suffix = path.suffix.lower()
    if suffix == ".zip":
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                if name.lower().endswith((".csv", ".json", ".jsonl", ".ndjson")):
                    with zf.open(name) as member:
                        txt = io.TextIOWrapper(member, encoding="utf-8", errors="replace")
                        if name.lower().endswith(".csv"):
                            yield from _iter_csv_stream(txt)
                        else:
                            yield from _iter_json_stream(txt)
    elif suffix in (".json", ".jsonl", ".ndjson"):
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            yield from _iter_json_stream(fh)
    else:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            yield from _iter_csv_stream(fh)


def _build_comuni_matcher(
    store: TerritorialStore,
    provincia: Optional[str] = None,
    regione: Optional[str] = None,
) -> Dict[str, Dict[str, str]]:
    """Costruisce la mappa `{nome_comune_normalizzato -> {codice_istat, nome_comune, provincia, regione}}`."""
    clauses = ["1 = 1"]
    params: List[Any] = []
    if provincia:
        clauses.append("UPPER(provincia) = UPPER(?)")
        params.append(provincia.strip())
    if regione:
        clauses.append("LOWER(regione) = LOWER(?)")
        params.append(regione.strip())

    with store._connect() as conn:
        rows = conn.execute(
            f"SELECT codice_istat, nome_comune, provincia, regione FROM comuni WHERE {' AND '.join(clauses)}",
            params,
        ).fetchall()

    lookup: Dict[str, Dict[str, str]] = {}
    for r in rows:
        key = _norm_comune_key(r["nome_comune"] or "")
        if key:
            lookup[key] = {
                "codice_istat": r["codice_istat"],
                "nome_comune": r["nome_comune"],
                "provincia": r["provincia"] or "",
                "regione": r["regione"] or "",
            }
    return lookup


def import_anac_dataset(
    store: TerritorialStore,
    source: str | Path,
    mapping_csv: Optional[str | Path] = None,
    provincia: Optional[str] = None,
    regione: Optional[str] = None,
    year_from: Optional[int] = None,
    year_to: Optional[int] = None,
) -> AnacImportResult:
    """
    Importa un dataset ANAC Open Data / BDNCP (CSV, ZIP, JSON/JSONL, cartella o URL)
    in `TerritorialStore` arricchendo la serie storica pluriennale dei Comuni filtrati.
    """
    t0 = time.monotonic()
    if mapping_csv and Path(mapping_csv).exists():
        store.upsert_comuni_from_csv(mapping_csv)

    comuni_lookup = _build_comuni_matcher(store, provincia=provincia, regione=regione)
    res = AnacImportResult()
    if not comuni_lookup:
        res.duration_sec = round(time.monotonic() - t0, 3)
        return res

    meta_batch: List[Dict[str, Any]] = []
    ext_batch: List[Dict[str, Any]] = []
    matched_comuni_set = set()
    years_seen = set()

    for raw in _iter_source_records(source):
        res.rows_read += 1
        rec = _extract_anac_record(raw)
        if not rec["cig"] and not rec["oggetto"]:
            continue

        if rec["anno"] is not None:
            if year_from is not None and rec["anno"] < year_from:
                continue
            if year_to is not None and rec["anno"] > year_to:
                continue

        sa_norm = _norm_comune_key(rec["sa_name"])
        comune = comuni_lookup.get(sa_norm)
        if comune is None:
            continue

        res.rows_matched += 1
        matched_comuni_set.add(comune["codice_istat"])
        if rec["anno"] is not None:
            years_seen.add(rec["anno"])

        det_url = f"anac://cig/{rec['cig']}" if rec["cig"] else f"anac://row/{res.rows_read}"
        uid = compute_atto_uid(
            comune["codice_istat"],
            dettaglio_url=det_url,
            numero_atto=rec["cig"],
            data_pubblicazione=rec["data_pubblicazione"],
            oggetto=rec["oggetto"],
        )
        sha_material = f"anac|{comune['codice_istat']}|{rec['cig']}|{rec['piva']}|{rec['importo_max']}"
        pseudo_sha = hashlib.sha256(sha_material.encode("utf-8")).hexdigest()

        meta_batch.append(
            {
                "atto_uid": uid,
                "codice_istat": comune["codice_istat"],
                "nome_comune": comune["nome_comune"],
                "provincia": comune["provincia"],
                "regione": comune["regione"],
                "numero_atto": rec["cig"],
                "data_pubblicazione": rec["data_pubblicazione"],
                "tipologia": rec["procedura"],
                "oggetto": rec["oggetto"],
                "dettaglio_url": det_url,
                "allegati": [],
                "triage_level": 2,
                "triage_score": 100.0,
                "triage_reason": "ANAC_BDNCP",
                "ingestion_status": "parsed_l1",
            }
        )
        ext_batch.append(
            {
                "atto_uid": uid,
                "codice_istat": comune["codice_istat"],
                "nome_comune": comune["nome_comune"],
                "provincia": comune["provincia"],
                "regione": comune["regione"],
                "pdf_sha256": pseudo_sha,
                "text_source": "anac_bdncp",
                "text_len": len(rec["oggetto"]),
                "cig": rec["cig"],
                "cup": rec["cup"],
                "iban": "",
                "piva": rec["piva"],
                "cf": rec["cf"],
                "beneficiario_norm": rec["beneficiario_norm"],
                "importo_max": rec["importo_max"],
                "importi": [rec["importo_max"]] if rec["importo_max"] is not None else [],
            }
        )

    if meta_batch:
        store.upsert_atti_batch(meta_batch)
        store.save_extraction_results_batch(ext_batch, new_status="parsed_l1")
        res.rows_imported = len(ext_batch)

    res.comuni_matched = len(matched_comuni_set)
    res.years_covered = sorted(years_seen)
    res.duration_sec = round(time.monotonic() - t0, 3)
    return res
