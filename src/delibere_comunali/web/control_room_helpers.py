"""
Helper testabili per la Control Room Streamlit (`app_control_room.py`):
- Risoluzione cross-platform (Windows/WSL/Linux) dei path PDF.
- Ponte dati v1 (`allegati_parsed.csv`) ↔ v2 (`data/territorial.db`).
- Normalizzazione sicura di `atti_audited.csv` senza KeyError.
- Aggregazione Benchmarking multi-comune da `TerritorialStore`.
- Costruzione del grafo interattivo Plotly dal Knowledge Graph Federato v2.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from delibere_comunali.ingestion.territorial_store import TerritorialStore


def resolve_pdf_path(raw_path: str, pdf_name: str, base_path: Path) -> Optional[Path]:
    """
    Risolve il path di un PDF in modo cross-platform (gestisce path Windows `C:\\...`
    salvati nei CSV legacy quando la Control Room gira su WSL/Linux).
    """
    candidates: List[Path] = []
    if raw_path and str(raw_path).strip() and str(raw_path).lower() != "nan":
        p_raw = Path(str(raw_path).strip())
        candidates.append(p_raw)
        # Estrai basename anche da path Windows con backslash
        win_base = str(raw_path).replace("\\", "/").split("/")[-1]
        if win_base:
            candidates.append(base_path / "pdf" / win_base)
            candidates.append(base_path / win_base)

    if pdf_name and str(pdf_name).strip() and str(pdf_name).lower() != "nan":
        clean_name = str(pdf_name).replace("\\", "/").split("/")[-1]
        candidates.append(base_path / "pdf" / clean_name)
        candidates.append(base_path / clean_name)

    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def discover_available_enti(
    data_dir: Path = Path("data"),
    db_path: Path = Path("data/territorial.db"),
) -> List[str]:
    """
    Restituisce gli enti reali disponibili (esclude la cartella legacy `albo_download`
    e cartelle completamente vuote) combinando cartelle locali e `territorial.db`.
    """
    enti = set()
    if data_dir.exists():
        for d in data_dir.iterdir():
            if not d.is_dir():
                continue
            if d.name.lower() == "albo_download" or d.name.startswith("."):
                continue
            albo = d / "albo_download"
            has_data = (
                (albo / "allegati_parsed.csv").exists()
                or (albo / "albo_metadati.csv").exists()
                or ((albo / "texts").is_dir() and any((albo / "texts").glob("*.txt")))
            )
            if has_data:
                enti.add(d.name)

    if db_path.exists():
        try:
            store = TerritorialStore(db_path=db_path)
            with store._connect() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT nome_comune FROM atti_metadati WHERE nome_comune != ''"
                ).fetchall()
            for r in rows:
                enti.add(str(r["nome_comune"]).strip().lower())
        except Exception:
            pass

    return sorted(enti) if enti else ["avella"]


def compute_municipality_benchmarks(
    store: TerritorialStore,
    provincia: Optional[str] = None,
    regione: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Calcola KPI comparativi per ogni Comune presente in `TerritorialStore`
    per la scheda `Benchmarking Comuni`.
    """
    clauses = ["1 = 1"]
    params: List[Any] = []
    if provincia:
        clauses.append("UPPER(provincia) = UPPER(?)")
        params.append(provincia.strip())
    if regione:
        clauses.append("LOWER(regione) = LOWER(?)")
        params.append(regione.strip())

    where_sql = " AND ".join(clauses)

    with store._connect() as conn:
        meta_rows = conn.execute(
            f"""
            SELECT
                codice_istat,
                nome_comune,
                provincia,
                COUNT(*) AS atti_metadati,
                SUM(CASE WHEN triage_level = 0 THEN 1 ELSE 0 END) AS l0_skip
            FROM atti_metadati
            WHERE {where_sql}
            GROUP BY codice_istat, nome_comune, provincia
            """,
            params,
        ).fetchall()

        ext_clauses = ["1 = 1"]
        ext_params: List[Any] = []
        if provincia:
            ext_clauses.append("UPPER(e.provincia) = UPPER(?)")
            ext_params.append(provincia.strip())
        if regione:
            ext_clauses.append("LOWER(e.regione) = LOWER(?)")
            ext_params.append(regione.strip())
        ext_where = " AND ".join(ext_clauses)

        ext_rows = conn.execute(
            f"""
            SELECT
                e.codice_istat,
                e.pdf_sha256,
                e.cig,
                e.piva,
                e.iban,
                e.importo_max,
                COALESCE(m.tipologia, '') AS tipologia,
                COALESCE(m.oggetto, '') AS oggetto
            FROM atti_estratti e
            LEFT JOIN atti_metadati m ON m.atto_uid = e.atto_uid
            WHERE {ext_where}
            """,
            ext_params,
        ).fetchall()

    # Aggregazione anti-double-counting per Comune:
    # dedup pdf_sha256 + max per CIG + esclusione atti macro-bilancio senza CIG + dedup (piva, importo)
    budget_re = re.compile(
        r"(?:stato\s+patrimoniale|bilancio\s+di\s+previsione|rendiconto|conto\s+consuntivo|"
        r"\bdup\b|documento\s+unico\s+di\s+programmazione|accordo\s+per\s+la\s+coesione|"
        r"fondo\s+di\s+rotazione|variazione\s+(?:al\s+)?bilancio|piano\s+economico\s+finanziario|"
        r"tariffe\s+tari|aliquote\s+imu)",
        re.IGNORECASE,
    )
    ext_by_istat: Dict[str, Dict[str, Any]] = {}
    by_istat_raw: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in ext_rows:
        by_istat_raw[r["codice_istat"]].append(dict(r))

    for istat, items in by_istat_raw.items():
        seen_shas = set()
        cig_bucket_max: Dict[str, float] = {}
        cig_amounts_by_piva: Dict[str, set] = defaultdict(set)
        non_cig_candidates: List[Tuple[str, float, str]] = []
        pivas = set()
        atti_cig = 0
        atti_iban = 0

        for it in items:
            piva = (it.get("piva") or "").strip()
            cig = (it.get("cig") or "").strip().upper()
            iban = (it.get("iban") or "").strip()
            if piva:
                pivas.add(piva)
            if cig:
                atti_cig += 1
            if iban:
                atti_iban += 1

            sha = (it.get("pdf_sha256") or "").strip()
            if sha:
                if sha in seen_shas:
                    continue
                seen_shas.add(sha)

            imp_raw = it.get("importo_max")
            if imp_raw is None:
                continue
            val = float(imp_raw)
            if val <= 0 or val > 50_000_000.0:
                continue
            if cig:
                if cig not in cig_bucket_max or val > cig_bucket_max[cig]:
                    cig_bucket_max[cig] = val
                if piva:
                    cig_amounts_by_piva[piva].add(round(val, 2))
            else:
                ctx_txt = f"{it.get('tipologia') or ''} {it.get('oggetto') or ''}"
                if budget_re.search(ctx_txt):
                    continue
                # Atti >5M€ senza CIG e senza P.IVA sono tipicamente bilanci/fondi regionali
                if not piva and val > 5_000_000.0:
                    continue
                non_cig_candidates.append((piva, val, ctx_txt))

        seen_non_cig_pairs = set()
        non_cig_total = 0.0
        for piva, val, _ in non_cig_candidates:
            rval = round(val, 2)
            if piva and rval in cig_amounts_by_piva.get(piva, ()):
                continue
            pair = (piva, rval)
            if pair in seen_non_cig_pairs:
                continue
            seen_non_cig_pairs.add(pair)
            non_cig_total += val

        spesa_netta = round(sum(cig_bucket_max.values()) + non_cig_total, 2)
        ext_by_istat[istat] = {
            "atti_estratti": len(items),
            "spesa_totale": spesa_netta,
            "fornitori_piva_unici": len(pivas),
            "atti_con_cig": atti_cig,
            "atti_con_iban": atti_iban,
        }

    results: List[Dict[str, Any]] = []
    for m in meta_rows:
        istat = m["codice_istat"]
        e = ext_by_istat.get(istat, {})
        atti_est = int(e.get("atti_estratti", 0))
        atti_cig = int(e.get("atti_con_cig", 0))
        results.append(
            {
                "Comune": m["nome_comune"] or istat,
                "ISTAT": istat,
                "Provincia": m["provincia"] or "",
                "Atti Metadati": int(m["atti_metadati"] or 0),
                "Atti Estratti": atti_est,
                "Spesa Estratta (€)": float(e.get("spesa_totale", 0.0) or 0.0),
                "Fornitori P.IVA Unici": int(e.get("fornitori_piva_unici", 0)),
                "Atti con CIG": atti_cig,
                "Copertura CIG (%)": round((atti_cig / atti_est) * 100.0, 1) if atti_est else 0.0,
                "Atti con IBAN": int(e.get("atti_con_iban", 0)),
            }
        )

    results.sort(key=lambda x: (x["Spesa Estratta (€)"], x["Atti Estratti"]), reverse=True)
    return results


def build_plotly_network_data(
    fed_kg: Dict[str, Any],
    mode: str = "suppliers_only",
    max_nodes: int = 140,
    include_isolated: bool = False,
) -> Dict[str, Any]:
    """
    Prepara coordinate (x, y), archi e metadati per il rendering interattivo Plotly
    del Knowledge Graph Federato (funziona sia con `networkx` che con layout radiale
    deterministico puro Python senza dipendenze esterne).

    Modes:
    - `cross_entity_only`: mostra SOLO i fornitori condivisi su >=2 Comuni (stelle rosse) e i relativi Comuni.
    - `suppliers_only`: collega direttamente `Comune -> P_IVA / Beneficiario` (vista regolatore).
    - `full`: include anche nodi `Atto`, `CIG`, `IBAN` fino a `max_nodes`.
    """
    raw_nodes = {n["id"]: n for n in fed_kg.get("nodes", [])}
    raw_edges = fed_kg.get("edges", [])

    nodes_out: Dict[str, Dict[str, Any]] = {}
    edges_out: List[Tuple[str, str, str]] = []

    if mode in ("suppliers_only", "cross_entity_only"):
        atto_to_comune: Dict[str, str] = {}
        atto_to_piva: Dict[str, str] = {}
        atto_to_benef: Dict[str, str] = {}
        piva_labels: Dict[str, str] = {}

        for e in raw_edges:
            rel = e.get("relation")
            src, dst = e.get("source", ""), e.get("target", "")
            if rel == "EMETTE":
                atto_to_comune[dst] = src
            elif rel == "IDENTIFICA_PIVA":
                atto_to_piva[src] = dst
            elif rel == "ASSEGNA_A":
                atto_to_benef[src] = dst

        for atto_id, piva_id in atto_to_piva.items():
            b_id = atto_to_benef.get(atto_id)
            if b_id and b_id in raw_nodes and piva_id not in piva_labels:
                piva_labels[piva_id] = raw_nodes[b_id].get("label", "")

        pair_counts: Dict[Tuple[str, str], int] = defaultdict(int)
        supplier_comuni: Dict[str, set] = defaultdict(set)

        for atto_id, com_id in atto_to_comune.items():
            sup_id = atto_to_piva.get(atto_id) or atto_to_benef.get(atto_id)
            if not sup_id or sup_id not in raw_nodes:
                continue
            pair_counts[(com_id, sup_id)] += 1
            supplier_comuni[sup_id].add(com_id)

        ranked_suppliers = sorted(
            supplier_comuni.keys(),
            key=lambda sid: (
                len(supplier_comuni[sid]),
                sum(cnt for (c, s), cnt in pair_counts.items() if s == sid),
            ),
            reverse=True,
        )
        if mode == "cross_entity_only":
            ranked_suppliers = [sid for sid in ranked_suppliers if len(supplier_comuni[sid]) >= 2]

        comuni_ids = [nid for nid, n in raw_nodes.items() if n.get("type") == "Comune"]
        budget_sup = max(10, max_nodes - len(comuni_ids))
        kept_suppliers = set(ranked_suppliers[:budget_sup])

        # Se include_isolated=False, tieni solo i Comuni effettivamente collegati ad almeno un fornitore
        connected_comuni = {cid for (cid, sid) in pair_counts if sid in kept_suppliers}
        comuni_to_keep = comuni_ids if include_isolated else [cid for cid in comuni_ids if cid in connected_comuni]

        for cid in comuni_to_keep:
            nodes_out[cid] = {**raw_nodes[cid], "cross_entity": False}
        for sid in kept_suppliers:
            base_node = raw_nodes[sid]
            extra_lbl = piva_labels.get(sid, "")
            lbl = f"{base_node.get('label', sid)} ({extra_lbl})" if extra_lbl else base_node.get("label", sid)
            nodes_out[sid] = {
                **base_node,
                "label": lbl[:42],
                "cross_entity": len(supplier_comuni[sid]) >= 2,
                "comuni_count": len(supplier_comuni[sid]),
            }
        for (cid, sid), cnt in pair_counts.items():
            if cid in nodes_out and sid in nodes_out:
                edges_out.append((cid, sid, f"{cnt} atti"))
    else:
        # Modalità `full`: costruisce un sottografo CONNESSO partendo dagli Atti più ricchi
        # (con P.IVA / CIG / IBAN) e includendo i rispettivi Comuni e entità collegate,
        # così il taglio `max_nodes` non lascia mai 0 archi.
        atto_neighbors: Dict[str, List[str]] = defaultdict(list)
        piva_comuni: Dict[str, set] = defaultdict(set)
        atto_comune: Dict[str, str] = {}
        for e in raw_edges:
            s, t, rel = e.get("source", ""), e.get("target", ""), e.get("relation", "")
            if s not in raw_nodes or t not in raw_nodes:
                continue
            if rel == "EMETTE" and raw_nodes[s].get("type") == "Comune":
                atto_comune[t] = s
                atto_neighbors[t].append(s)
            elif raw_nodes[s].get("type") == "Atto":
                atto_neighbors[s].append(t)
            elif raw_nodes[t].get("type") == "Atto":
                atto_neighbors[t].append(s)

        for aid, nbrs in atto_neighbors.items():
            cid = atto_comune.get(aid)
            if not cid:
                continue
            for nid in nbrs:
                if raw_nodes[nid].get("type") in ("P_IVA", "Beneficiario"):
                    piva_comuni[nid].add(cid)

        def _atto_score(aid: str) -> Tuple[int, int, str]:
            nbrs = atto_neighbors[aid]
            cross = sum(1 for n in nbrs if len(piva_comuni.get(n, ())) >= 2)
            return (cross, len(nbrs), aid)

        ranked_atti = sorted(atto_neighbors.keys(), key=_atto_score, reverse=True)
        kept: set = set()
        for aid in ranked_atti:
            cluster = [aid] + [n for n in atto_neighbors[aid] if n not in kept]
            if len(kept) + len(cluster) > max_nodes and kept:
                continue
            kept.update(cluster)
            if len(kept) >= max_nodes:
                break

        if not kept:
            # Fallback se non ci sono nodi Atto nel grafo
            for n in list(raw_nodes.values())[:max_nodes]:
                kept.add(n["id"])

        for nid in kept:
            n = raw_nodes[nid]
            is_cross = len(piva_comuni.get(nid, ())) >= 2
            nodes_out[nid] = {
                **n,
                "cross_entity": is_cross,
                "comuni_count": len(piva_comuni.get(nid, ())) if is_cross else 0,
            }
        for e in raw_edges:
            if e.get("source") in kept and e.get("target") in kept:
                edges_out.append((e["source"], e["target"], e.get("relation", "")))

    # Calcola posizioni 2D con spaziatura ariosa per evitare accavallamenti
    positions: Dict[str, Tuple[float, float]] = {}
    if nodes_out:
        try:
            import networkx as nx

            g = nx.Graph()
            for nid in nodes_out:
                g.add_node(nid)
            for s, t, _ in edges_out:
                g.add_edge(s, t)
            raw_pos = nx.spring_layout(
                g,
                seed=42,
                k=2.6 / max(1.0, math.sqrt(len(nodes_out))),
                iterations=100,
            )
            positions = {nid: (float(xy[0]), float(xy[1])) for nid, xy in raw_pos.items()}
        except ImportError:
            com_list = [nid for nid, n in nodes_out.items() if n.get("type") == "Comune"]
            other_list = [nid for nid in nodes_out if nid not in com_list]
            for i, nid in enumerate(com_list):
                ang = (2 * math.pi * i) / max(1, len(com_list))
                positions[nid] = (0.55 * math.cos(ang), 0.55 * math.sin(ang))
            for i, nid in enumerate(other_list):
                ang = (2 * math.pi * i) / max(1, len(other_list))
                r = 1.15 if nodes_out[nid].get("cross_entity") else 1.65
                positions[nid] = (r * math.cos(ang), r * math.sin(ang))

    return {
        "nodes": nodes_out,
        "edges": edges_out,
        "positions": positions,
    }


def sanitize_csv_columns_for_audit(df: Any) -> Any:
    """
    Garantisce che un DataFrame di audit (`atti_audited.csv` o fallback v2)
    abbia sempre colonne coerenti senza KeyError (`risk_score`, `importo_clean`,
    `anomalie_rilevate`, `beneficiario_norm`).
    """
    import pandas as pd

    if df is None or df.empty:
        return pd.DataFrame(
            columns=["risk_score", "importo_clean", "anomalie_rilevate", "beneficiario_norm", "data_atto", "pdf_name", "cig"]
        )

    out = df.copy()
    if "risk_score" not in out.columns:
        out["risk_score"] = 0.0
    out["risk_score"] = pd.to_numeric(out["risk_score"], errors="coerce").fillna(0.0)

    if "importo_clean" not in out.columns:
        src_col = next((c for c in ("importo_max", "importo", "importo_euro") if c in out.columns), None)
        if src_col:
            out["importo_clean"] = pd.to_numeric(out[src_col], errors="coerce").fillna(0.0)
        else:
            out["importo_clean"] = 0.0
    else:
        out["importo_clean"] = pd.to_numeric(out["importo_clean"], errors="coerce").fillna(0.0)

    if "anomalie_rilevate" not in out.columns:
        out["anomalie_rilevate"] = out["anomalie"].fillna("") if "anomalie" in out.columns else ""
    else:
        out["anomalie_rilevate"] = out["anomalie_rilevate"].fillna("").astype(str)

    if "beneficiario_norm" not in out.columns:
        src_b = "beneficiario" if "beneficiario" in out.columns else None
        out["beneficiario_norm"] = out[src_b].fillna("NON IDENTIFICATO").astype(str) if src_b else "NON IDENTIFICATO"
    else:
        out["beneficiario_norm"] = out["beneficiario_norm"].fillna("NON IDENTIFICATO").astype(str)

    return out


def load_ente_rows_from_store(
    db_path: Path,
    ente_name: str,
) -> List[Dict[str, Any]]:
    """
    Carica gli atti estratti di un singolo Comune da `territorial.db` in un formato
    compatibile con le viste della Control Room (fallback automatico quando manca
    `allegati_parsed.csv`).
    """
    if not db_path.exists() or not ente_name:
        return []
    try:
        store = TerritorialStore(db_path=db_path)
        with store._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    e.atto_uid,
                    e.nome_comune,
                    e.piva,
                    e.cf,
                    e.cig,
                    e.cup,
                    e.iban,
                    e.beneficiario_norm,
                    e.importo_max,
                    e.text_source,
                    m.numero_atto,
                    m.data_pubblicazione,
                    m.tipologia,
                    m.oggetto,
                    m.dettaglio_url
                FROM atti_estratti e
                JOIN atti_metadati m ON m.atto_uid = e.atto_uid
                WHERE LOWER(e.nome_comune) = LOWER(?)
                """,
                (ente_name.strip(),),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            ogg = d.get("oggetto") or ""
            pdf_name = f"{ogg}.pdf" if ogg and not ogg.lower().endswith(".pdf") else ogg
            out.append(
                {
                    "pdf_name": pdf_name,
                    "pdf_path": d.get("dettaglio_url") or "",
                    "doc_type": d.get("tipologia") or "Atto",
                    "category": d.get("tipologia") or "Amministrativo",
                    "oggetto": ogg,
                    "data_atto": d.get("data_pubblicazione") or "",
                    "numero_atto": d.get("numero_atto") or "",
                    "importo_max": d.get("importo_max"),
                    "importo_clean": float(d["importo_max"]) if d.get("importo_max") is not None else 0.0,
                    "cig": d.get("cig") or "",
                    "cup": d.get("cup") or "",
                    "iban": d.get("iban") or "",
                    "beneficiario": d.get("beneficiario_norm") or "NON IDENTIFICATO",
                    "piva_beneficiario": d.get("piva") or "",
                    "responsabile": "",
                    "capitolo": "",
                    "classification_confidence": "high",
                    "accounting_relevant": bool(d.get("importo_max") or d.get("cig") or d.get("piva")),
                    "is_personnel_competence_relevant": False,
                }
            )
        return out
    except Exception:
        return []


def build_evidentiary_dossier_html(
    title: str,
    subtitle: str,
    summary_kpis: Dict[str, Any],
    atti_rows: List[Dict[str, Any]],
) -> str:
    """
    Genera un Dossier Probatorio HTML auto-contenuto, pronto stampa/PDF (Ctrl+P),
    con impronta SHA-256 del dossier e tabella completa delle citazioni e hash PDF.
    """
    import hashlib
    import html as _html
    from datetime import datetime, timezone

    generated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    esc = _html.escape

    kpi_cards = "".join(
        f'<div class="kpi"><div class="kpi-label">{esc(str(k))}</div>'
        f'<div class="kpi-val">{esc(str(v))}</div></div>'
        for k, v in summary_kpis.items()
    )

    tr_rows = []
    for idx, r in enumerate(atti_rows, start=1):
        imp = r.get("importo_max")
        imp_str = f"€ {float(imp):,.2f}" if imp is not None else "-"
        sha = str(r.get("pdf_sha256") or "")[:16]
        url = str(r.get("dettaglio_url") or "")
        url_cell = (
            f'<a href="{esc(url)}" target="_blank">Fonte</a>'
            if url.lower().startswith(("http://", "https://"))
            else esc(url[:40])
        )
        tr_rows.append(
            "<tr>"
            f"<td>{idx}</td>"
            f"<td>{esc(str(r.get('nome_comune') or r.get('comune') or ''))}</td>"
            f"<td>{esc(str(r.get('data_pubblicazione') or ''))}</td>"
            f"<td>{esc(str(r.get('tipologia') or ''))}</td>"
            f"<td><code>{esc(str(r.get('cig') or ''))}</code></td>"
            f"<td><code>{esc(str(r.get('piva') or ''))}</code></td>"
            f"<td style='text-align:right;white-space:nowrap'>{esc(imp_str)}</td>"
            f"<td>{esc(str(r.get('oggetto') or '')[:140])}</td>"
            f"<td><code>{esc(sha)}</code></td>"
            f"<td>{url_cell}</td>"
            "</tr>"
        )

    body_material = f"{title}|{subtitle}|{generated_at}|{len(atti_rows)}|" + "|".join(
        str(r.get("atto_uid") or r.get("pdf_sha256") or "") for r in atti_rows
    )
    dossier_sha = hashlib.sha256(body_material.encode("utf-8", errors="ignore")).hexdigest()

    return f"""<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<title>{esc(title)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif; color: #1e293b; margin: 28px; line-height: 1.45; }}
  h1 {{ font-size: 22px; margin: 0 0 4px 0; color: #0f172a; }}
  .sub {{ color: #475569; font-size: 13px; margin-bottom: 18px; }}
  .meta {{ background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 6px; padding: 10px 14px; font-size: 12px; margin-bottom: 18px; }}
  .kpis {{ display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 20px; }}
  .kpi {{ flex: 1 1 150px; background: #ffffff; border: 1px solid #cbd5e1; border-radius: 6px; padding: 10px 12px; }}
  .kpi-label {{ font-size: 11px; text-transform: uppercase; color: #64748b; }}
  .kpi-val {{ font-size: 18px; font-weight: 700; color: #0f172a; margin-top: 2px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 6px 8px; text-align: left; vertical-align: top; }}
  th {{ background: #f1f5f9; font-weight: 600; }}
  code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; }}
  @media print {{ body {{ margin: 12px; }} a {{ color: #0f172a; text-decoration: none; }} }}
</style>
</head>
<body>
  <h1>{esc(title)}</h1>
  <div class="sub">{esc(subtitle)}</div>
  <div class="meta">
    <strong>Generato (UTC):</strong> {esc(generated_at)} &nbsp;|&nbsp;
    <strong>Atti inclusi:</strong> {len(atti_rows)} &nbsp;|&nbsp;
    <strong>Impronta Dossier SHA-256:</strong> <code>{esc(dossier_sha)}</code>
  </div>
  <div class="kpis">{kpi_cards}</div>
  <table>
    <thead>
      <tr>
        <th>#</th><th>Comune</th><th>Data</th><th>Tipologia</th><th>CIG</th>
        <th>P.IVA</th><th>Importo</th><th>Oggetto</th><th>SHA-256 PDF</th><th>Fonte</th>
      </tr>
    </thead>
    <tbody>
      {''.join(tr_rows) or '<tr><td colspan="10">Nessun atto collegato.</td></tr>'}
    </tbody>
  </table>
</body>
</html>"""


