import base64
import csv
import io
import json
import logging
import os
import re
import subprocess
import sys
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from delibere_comunali.web.control_room_helpers import (
    build_plotly_network_data,
    compute_municipality_benchmarks,
    discover_available_enti,
    load_ente_rows_from_store,
    resolve_pdf_path,
    sanitize_csv_columns_for_audit,
)

# Suppressione avvisi specifici di PyTorch
warnings.filterwarnings("ignore", message=".*torch.classes.*")

# --- CONFIGURAZIONE PAGINA (deve essere la prima chiamata Streamlit) ---
st.set_page_config(
    page_title="Albo Pretorio Intelligence - Piattaforma Audit",
    page_icon="🏛️",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Import del modulo di autenticazione con gestione fail-closed
ALLOW_GUEST_MODE = os.getenv("ALLOW_GUEST_MODE", "").lower() == "true"
if ALLOW_GUEST_MODE:
    AUTH_AVAILABLE = False

    def authenticate_user():
        return True, "guest", "guest"
else:
    try:
        from delibere_comunali.web.auth import authenticate_user

        AUTH_AVAILABLE = True
    except (ImportError, RuntimeError) as e:
        AUTH_AVAILABLE = False
        st.error(
            f"🔒 Modulo di autenticazione non disponibile ({e}). "
            "Installa `bcrypt` (`pip install bcrypt`) oppure imposta `ALLOW_GUEST_MODE=true` "
            "solo in ambienti locali di sviluppo."
        )
        st.stop()

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
DEFAULT_TERRITORIAL_DB = Path("data/territorial.db")

# --- AUTENTICAZIONE ---
authenticated, user_name, user_role = authenticate_user()
if not authenticated:
    st.stop()

try:
    import matplotlib  # noqa: F401

    MATPLOTLIB_AVAILABLE = True
except ImportError:
    MATPLOTLIB_AVAILABLE = False

# --- CSS PERSONALIZZATO (v2.1) ---
st.markdown(
    """
    <style>
    .main-header { font-size: 2.2rem; color: #1E3A8A; font-weight: bold; margin-bottom: 0.4rem; }
    .sub-header { font-size: 1.1rem; color: #4B5563; margin-bottom: 1.5rem; }
    .kpi-card {
        background-color: #ffffff;
        padding: 20px;
        border-radius: 12px;
        box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.08);
        border-left: 5px solid #1E3A8A;
        margin-bottom: 16px;
    }
    .kpi-value { font-size: 1.8rem; font-weight: bold; color: #111827; }
    .kpi-label { font-size: 0.85rem; color: #6B7280; text-transform: uppercase; letter-spacing: 0.05em; }
    .status-active { color: #10B981; font-weight: bold; }
    .status-low { color: #EF4444; font-weight: bold; }
    .stTabs [data-baseweb="tab-list"] { gap: 20px; }
    .stTabs [data-baseweb="tab"] { height: 46px; font-weight: 600; }
    </style>
    """,
    unsafe_allow_html=True,
)


# --- UTILITIES ---
def _norm_pdf_key(v: Any) -> str:
    if pd.isna(v):
        return ""
    s = str(v).strip().lower().replace("\\", "/")
    s = s.split("/")[-1]
    s = re.sub(r"\.pdf$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def get_pdf_display(pdf_path: Path) -> str:
    """Genera un iframe per visualizzare il PDF in Streamlit."""
    try:
        with open(pdf_path, "rb") as f:
            base64_pdf = base64.b64encode(f.read()).decode("utf-8")
        return (
            f'<iframe src="data:application/pdf;base64,{base64_pdf}" '
            f'width="100%" height="760" type="application/pdf"></iframe>'
        )
    except Exception as e:
        return f"Impossibile caricare il PDF: {e}"


def render_plotly_knowledge_graph(
    fed_kg: Dict[str, Any],
    mode: str = "suppliers_only",
    max_nodes: int = 140,
    height: int = 680,
    include_isolated: bool = False,
) -> Optional[go.Figure]:
    """Costruisce una figura Plotly interattiva dal Knowledge Graph Federato v2."""
    net = build_plotly_network_data(
        fed_kg,
        mode=mode,
        max_nodes=max_nodes,
        include_isolated=include_isolated,
    )
    nodes = net["nodes"]
    edges = net["edges"]
    positions = net["positions"]
    if not nodes:
        return None

    edge_x, edge_y = [], []
    for src, dst, _ in edges:
        if src in positions and dst in positions:
            x0, y0 = positions[src]
            x1, y1 = positions[dst]
            edge_x.extend([x0, x1, None])
            edge_y.extend([y0, y1, None])

    edge_trace = go.Scatter(
        x=edge_x,
        y=edge_y,
        line=dict(width=1.0, color="#94A3B8"),
        hoverinfo="none",
        mode="lines",
        name="Relazioni",
        showlegend=False,
    )

    color_map = {
        "Comune": ("#1E3A8A", "diamond", 19),
        "P_IVA": ("#DC2626", "circle", 13),
        "Beneficiario": ("#D97706", "circle", 12),
        "IBAN": ("#7C3AED", "square", 11),
        "CIG": ("#0D9488", "triangle-up", 10),
        "Atto": ("#64748B", "circle", 8),
    }

    traces = [edge_trace]
    grouped: Dict[str, list] = {}
    for nid, meta in nodes.items():
        if nid not in positions:
            continue
        ntype = meta.get("type", "Atto")
        group_key = "Cross-Ente (≥2 Comuni)" if meta.get("cross_entity") else ntype
        grouped.setdefault(group_key, []).append((nid, meta))

    for group_key, items in grouped.items():
        if group_key == "Cross-Ente (≥2 Comuni)":
            color, symbol, size = "#B91C1C", "star", 15
        else:
            color, symbol, size = color_map.get(group_key, ("#64748B", "circle", 10))

        show_star_labels = (
            group_key == "Cross-Ente (≥2 Comuni)"
            and (mode == "cross_entity_only" or len(items) <= 12)
        )
        xs, ys, texts, hovers = [], [], [], []
        for nid, meta in items:
            x, y = positions[nid]
            xs.append(x)
            ys.append(y)
            lbl = str(meta.get("label", nid))
            if group_key == "Comune":
                show_lbl = lbl[:22] + ("…" if len(lbl) > 22 else "")
            elif show_star_labels:
                show_lbl = lbl[:18] + ("…" if len(lbl) > 18 else "")
            else:
                show_lbl = ""
            texts.append(show_lbl)
            extra = f" | Comuni: {meta['comuni_count']}" if meta.get("comuni_count") else ""
            hovers.append(f"<b>{lbl}</b><br>Tipo: {meta.get('type', '')}{extra}")

        traces.append(
            go.Scatter(
                x=xs,
                y=ys,
                mode="markers+text" if any(texts) else "markers",
                text=texts,
                textposition="top center",
                textfont=dict(size=10),
                hovertext=hovers,
                hoverinfo="text",
                name=f"{group_key} ({len(items)})",
                marker=dict(
                    color=color,
                    symbol=symbol,
                    size=size,
                    line=dict(width=1.2, color="#FFFFFF"),
                ),
            )
        )

    fig = go.Figure(
        data=traces,
        layout=go.Layout(
            title=dict(
                text=(
                    f"Grafo Relazionale ({len(nodes)} nodi, {len(edges)} archi) — "
                    "stelle rosse = fornitori condivisi su ≥2 Comuni"
                ),
                font=dict(size=15),
            ),
            showlegend=True,
            legend=dict(
                orientation="h",
                yanchor="top",
                y=-0.04,
                xanchor="center",
                x=0.5,
            ),
            hovermode="closest",
            margin=dict(b=65, l=10, r=10, t=48),
            xaxis=dict(showgrid=False, zeroline=False, showticklabels=False),
            yaxis=dict(showgrid=False, zeroline=False, showticklabels=False),
            height=height,
            plot_bgcolor="#F8FAFC",
        ),
    )
    return fig


@st.cache_data(ttl=60)
def get_enti():
    return discover_available_enti(Path("data"), DEFAULT_TERRITORIAL_DB)


@st.cache_data(ttl=60)
def load_and_clean_data(base_path_str: str, ente_name: str, db_path_str: str) -> pd.DataFrame:
    """
    Carica i dati del singolo ente da `allegati_parsed.csv` con fallback automatico
    a `data/territorial.db` quando il CSV legacy non è presente o è vuoto.
    Garantisce tutte le colonne richieste senza KeyError.
    """
    base_path = Path(base_path_str)
    csv_path = base_path / "allegati_parsed.csv"
    df = pd.DataFrame()
    data_source = "none"

    if csv_path.exists():
        try:
            df = pd.read_csv(csv_path, low_memory=False)
            if not df.empty:
                data_source = "csv_v1"
        except Exception as exc:
            logging.exception("Errore lettura %s: %s", csv_path, exc)
            df = pd.DataFrame()

    if df.empty:
        rows_v2 = load_ente_rows_from_store(Path(db_path_str), ente_name)
        if rows_v2:
            df = pd.DataFrame(rows_v2)
            data_source = "sqlite_v2"

    if df.empty:
        return df

    df["_data_source"] = data_source

    # Chiave documento robusta
    if "pdf_name" in df.columns:
        df["pdf_key"] = df["pdf_name"].apply(_norm_pdf_key)
    elif "pdf_path" in df.columns:
        df["pdf_key"] = df["pdf_path"].apply(_norm_pdf_key)
    else:
        df["pdf_key"] = ""

    # Colonne minime sempre presenti
    defaults = {
        "pdf_name": "",
        "pdf_path": "",
        "doc_type": "Atto",
        "category": "Non classificato",
        "oggetto": "",
        "data_atto": "",
        "numero_atto": "",
        "cig": "",
        "cup": "",
        "iban": "",
        "beneficiario": "NON IDENTIFICATO",
        "piva_beneficiario": "",
        "responsabile": "",
        "capitolo": "",
        "classification_confidence": "rules",
        "accounting_relevant": True,
        "is_personnel_competence_relevant": False,
    }
    for col, default_val in defaults.items():
        if col not in df.columns:
            df[col] = default_val
        elif isinstance(default_val, str):
            df[col] = df[col].fillna(default_val).astype(str)

    # 1. Normalizzazione Date (multi-formato italiano + ISO)
    dt_it = pd.to_datetime(df["data_atto"], format="%d/%m/%Y", errors="coerce")
    dt_iso = pd.to_datetime(df["data_atto"], format="%Y-%m-%d", errors="coerce")
    df["data_parsed"] = dt_it.fillna(dt_iso)

    # 2. Normalizzazione Importi
    candidate_cols = [
        c for c in ["importo_clean", "importo_xai", "importo_max", "importo", "importo_euro"]
        if c in df.columns
    ]
    if candidate_cols:
        src = candidate_cols[0]
        numeric_try = pd.to_numeric(df[src], errors="coerce")
        if numeric_try.notna().any():
            df["importo_clean"] = numeric_try.fillna(0.0)
        else:
            normalized = (
                df[src]
                .astype(str)
                .str.replace(r"[^\d,.\-]", "", regex=True)
                .str.replace(".", "", regex=False)
                .str.replace(",", ".", regex=False)
            )
            df["importo_clean"] = pd.to_numeric(normalized, errors="coerce").fillna(0.0)
    else:
        df["importo_clean"] = 0.0

    # 3. Normalizzazione Confidenza
    def parse_conf(val: Any) -> float:
        if pd.isna(val):
            return 0.40
        v_str = str(val).lower().strip()
        if v_str == "high":
            return 0.95
        if v_str == "ml_predicted":
            return 0.85
        if v_str == "ambiguous":
            return 0.10
        if v_str == "human_reviewed":
            return 1.0
        try:
            return float(val)
        except ValueError:
            return 0.40

    df["conf_numeric"] = df["classification_confidence"].apply(parse_conf)
    if "veridicità_score" in df.columns and "solidità_globale" in df.columns:
        ver_s = pd.to_numeric(df["veridicità_score"], errors="coerce") / 100.0
        sol_s = pd.to_numeric(df["solidità_globale"], errors="coerce") / 100.0
        df["conf_combined"] = ((ver_s * 0.6) + (sol_s * 0.4)).fillna(df["conf_numeric"])
    else:
        df["conf_combined"] = df["conf_numeric"]

    # 4. Anno/Mese pulito (esclude NaT)
    df["anno_mese"] = df["data_parsed"].dt.strftime("%Y-%m").fillna("")

    # 5. Arricchimento opzionale con atti_audited.csv
    audit_path = base_path / "atti_audited.csv"
    if audit_path.exists():
        try:
            df_audit_raw = pd.read_csv(audit_path, low_memory=False)
            if "pdf_name" in df_audit_raw.columns:
                df_audit_raw["pdf_key"] = df_audit_raw["pdf_name"].apply(_norm_pdf_key)
            elif "pdf_path" in df_audit_raw.columns:
                df_audit_raw["pdf_key"] = df_audit_raw["pdf_path"].apply(_norm_pdf_key)
            else:
                df_audit_raw["pdf_key"] = ""

            keep = [c for c in ["pdf_key", "risk_score", "anomalie_rilevate"] if c in df_audit_raw.columns]
            if "pdf_key" in keep and len(keep) > 1:
                df_audit = df_audit_raw[keep].copy()
                agg_map: Dict[str, Any] = {}
                if "risk_score" in df_audit.columns:
                    df_audit["risk_score"] = pd.to_numeric(df_audit["risk_score"], errors="coerce").fillna(0.0)
                    agg_map["risk_score"] = "max"
                if "anomalie_rilevate" in df_audit.columns:
                    agg_map["anomalie_rilevate"] = lambda s: " | ".join(
                        sorted({str(x).strip() for x in s.dropna() if str(x).strip()})
                    )
                df_audit = df_audit.groupby("pdf_key", as_index=False).agg(agg_map)
                df = pd.merge(df, df_audit, on="pdf_key", how="left", suffixes=("", "_audit"))
        except Exception as exc:
            logging.exception("Errore nel caricamento di atti_audited.csv: %s", exc)

    if "risk_score" not in df.columns:
        df["risk_score"] = 0.0
    else:
        df["risk_score"] = pd.to_numeric(df["risk_score"], errors="coerce").fillna(0.0)

    if "anomalie_rilevate" not in df.columns:
        df["anomalie_rilevate"] = ""
    else:
        df["anomalie_rilevate"] = df["anomalie_rilevate"].fillna("").astype(str)

    return df


# --- SIDEBAR DI CONTROLLO ---
st.sidebar.image(
    "https://upload.wikimedia.org/wikipedia/commons/thumb/0/03/Repubblica_Italiana_emblem.svg/512px-Repubblica_Italiana_emblem.svg.png",
    width=72,
)
st.sidebar.title("RegTech Intelligence")

if AUTH_AVAILABLE:
    st.sidebar.subheader(f"👤 Benvenuto, {user_name}")
    if user_role:
        st.sidebar.text(f"Ruolo: {user_role}")
    if st.sidebar.button("🔒 Logout"):
        from delibere_comunali.web.auth import SimpleAuthenticator

        SimpleAuthenticator().logout()
        st.rerun()
elif ALLOW_GUEST_MODE:
    st.sidebar.caption("🔓 Modalità locale guest (`ALLOW_GUEST_MODE=true`)")

enti_disponibili = get_enti()
ente_selezionato = st.sidebar.selectbox("🏛️ Ente Attivo", enti_disponibili)
scope_mode = st.sidebar.radio(
    "🎯 Ambito Visualizzazione:",
    ["🏛️ Solo Comune Selezionato", "🌍 Tutto il Territorio (Cross-Ente)"],
    help="In modalità Singolo Comune tutte le schede (Grafo, Ricerca, Alert, Dashboard) si discretizzano sull'Ente attivo.",
)
comune_scope: Optional[str] = ente_selezionato if scope_mode == "🏛️ Solo Comune Selezionato" else None

BASE_PATH = Path(f"data/{ente_selezionato}/albo_download")
if not BASE_PATH.exists():
    BASE_PATH = Path("albo_download")

st.sidebar.markdown("---")
menu = st.sidebar.radio(
    "📌 Navigazione:",
    [
        "🌍 Osservatorio Territoriale (v2)",
        "📈 Benchmarking Comuni",
        "🕸️ Knowledge Graph Relazionale",
        "📊 Dashboard Direzionale",
        "🔎 Esploratore Atti (Audit)",
        "💬 Assistente RAG (IA)",
        "🕵️ Analisi Antifrode & Anomalie",
        "🕵️ Audit HITL & Validazione",
        "⚙️ Intelligence & Manutenzione",
    ],
)

st.sidebar.markdown("---")
st.sidebar.subheader("🎯 Focus Dominio (Viste v1)")
focus_domain = st.sidebar.radio(
    "Filtra ambito di analisi:",
    ["📊 Tutti gli Atti", "💰 Solo Contabilità & Appalti", "👥 Solo Competenze Personale"],
    help="Filtra gli atti nelle viste del singolo Comune.",
)

# Carica i dati del singolo ente SOLO se necessari (mai bloccare le viste territoriali v2!)
SINGLE_ENTITY_VIEWS = {
    "📊 Dashboard Direzionale",
    "🔎 Esploratore Atti (Audit)",
    "🕵️ Analisi Antifrode & Anomalie",
    "🕵️ Audit HITL & Validazione",
}

df_all = load_and_clean_data(str(BASE_PATH), ente_selezionato, str(DEFAULT_TERRITORIAL_DB))
if not df_all.empty:
    if focus_domain == "💰 Solo Contabilità & Appalti":
        df_all = df_all[df_all["accounting_relevant"] == True].copy()  # noqa: E712
    elif focus_domain == "👥 Solo Competenze Personale":
        df_all = df_all[df_all["is_personnel_competence_relevant"] == True].copy()  # noqa: E712

if not df_all.empty:
    df_certified = df_all[
        (df_all["conf_combined"] >= 0.85) | (df_all["classification_confidence"] == "ml_predicted")
    ].copy()
    if df_certified.empty:
        df_certified = df_all.copy()
else:
    df_certified = pd.DataFrame()

if menu in SINGLE_ENTITY_VIEWS and df_all.empty:
    st.warning(
        f"⚠️ Nessun dataset trovato per **{ente_selezionato}** "
        f"(né `{BASE_PATH / 'allegati_parsed.csv'}` né record in `{DEFAULT_TERRITORIAL_DB}`)."
    )
    st.info(
        "Seleziona un altro Comune nella sidebar oppure esegui:\n\n"
        "`python run.py import-local-data --data-dir data --db data/territorial.db`"
    )
    st.stop()


# ==========================================
# 1. MODULO: OSSERVATORIO TERRITORIALE (v2)
# ==========================================
if menu == "🌍 Osservatorio Territoriale (v2)":
    scope_label = (
        f"🏛️ Focus su {ente_selezionato.upper()} (con relazioni cross-ente)"
        if comune_scope
        else "🌍 Tutto il Territorio (Cross-Ente)"
    )
    st.markdown(
        '<p class="main-header">🌍 Osservatorio Territoriale & Vigilanza Cross-Ente (v2)</p>',
        unsafe_allow_html=True,
    )
    st.caption(f"Ambito attivo: **{scope_label}** — cambia ente o ambito dalla sidebar.")

    col_cfg1, col_cfg2, col_cfg3, col_cfg4 = st.columns([2, 1, 1, 1])
    db_path_str = col_cfg1.text_input("Database Territoriale", value=str(DEFAULT_TERRITORIAL_DB))
    prov_filter = col_cfg2.text_input("Provincia (es. AV)", value="").strip() or None
    reg_filter = col_cfg3.text_input("Regione (es. Campania)", value="").strip() or None
    soglia_eur = col_cfg4.number_input("Soglia Sotto-Soglia (€)", min_value=1000.0, value=40000.0, step=5000.0)

    db_file = Path(db_path_str)
    if not db_file.exists():
        st.info(
            "Database territoriale non ancora inizializzato. Esegui da terminale:\n\n"
            "`python run.py import-local-data --data-dir data --db data/territorial.db`"
        )
    else:
        from delibere_comunali.ingestion import (
            TerritorialStore,
            build_federated_knowledge_graph,
            run_territorial_audit,
        )
        from delibere_comunali.rag.territorial_rag import TerritorialHybridRAG

        t_store = TerritorialStore(db_path=db_file)
        audit_report = run_territorial_audit(
            t_store,
            provincia=prov_filter,
            regione=reg_filter,
            sotto_soglia_threshold=float(soglia_eur),
        )
        t_sum = audit_report["territorial_summary"]

        # Discretizzazione su Ente Attivo quando è selezionato "Solo Comune Selezionato"
        if comune_scope:
            cs_low = comune_scope.lower()
            smurf_view = [
                x for x in audit_report["cross_entity_smurfing_alerts"]
                if any(c.lower() == cs_low for c in x.get("comuni", []))
            ]
            sup_view = [
                x for x in audit_report["cross_entity_suppliers"]
                if any(c.lower() == cs_low for c in x.get("comuni", []))
            ]
            iban_view = [
                x for x in audit_report["shared_iban_alerts"]
                if any(c.lower() == cs_low for c in x.get("comuni", []))
            ]
            cig_view = [
                x for x in audit_report["missing_cig_alerts"]
                if (x.get("comune") or "").lower() == cs_low
            ]
            fascicoli_view = [
                x for x in audit_report.get("fascicoli_procedurali", [])
                if (x.get("comune") or "").lower() == cs_low
            ]
            atti_comune_rows = t_store.get_extracted_atti(
                provincia=prov_filter, regione=reg_filter, nome_comune=comune_scope
            )
            atti_est_count = len(atti_comune_rows)
        else:
            smurf_view = audit_report["cross_entity_smurfing_alerts"]
            sup_view = audit_report["cross_entity_suppliers"]
            iban_view = audit_report["shared_iban_alerts"]
            cig_view = audit_report["missing_cig_alerts"]
            fascicoli_view = audit_report.get("fascicoli_procedurali", [])
            atti_est_count = audit_report["extracted_atti_analyzed"]

        fed_kg = build_federated_knowledge_graph(
            t_store, provincia=prov_filter, regione=reg_filter, nome_comune=comune_scope
        )

        k1, k2, k3, k4, k5 = st.columns(5)
        k1.metric(
            "Ente / Comuni",
            ente_selezionato.upper() if comune_scope else f"{t_sum['comuni_ingeriti']} / {t_sum['comuni_mappati']}",
        )
        k2.metric("Atti Totali (DB)", f"{t_sum['atti_totali']:,}")
        k3.metric("Atti Estratti (Ambito)", f"{atti_est_count:,}")
        k4.metric("Fornitori Cross-Ente", len(sup_view))
        k5.metric("Alert Smurfing", len(smurf_view))

        export_payload = json.dumps(
            {
                "scope_comune": comune_scope,
                "fascicoli_procedurali": fascicoli_view,
                "cross_entity_suppliers": sup_view,
                "cross_entity_smurfing_alerts": smurf_view,
                "shared_iban_alerts": iban_view,
                "missing_cig_alerts": cig_view,
                "federated_graph_stats": fed_kg["stats"],
            },
            indent=2,
            ensure_ascii=False,
        )
        st.download_button(
            "📥 Esporta Report Audit (JSON)",
            data=export_payload,
            file_name=f"report_{ente_selezionato if comune_scope else 'territoriale'}.json",
            mime="application/json",
        )

        st.markdown("---")
        tab_audit, tab_fascicoli, tab_search, tab_kg = st.tabs(
            [
                "🚨 Alert & Concentrazione",
                f"📂 Fascicoli CIG ({len(fascicoli_view)})",
                "🔎 Ricerca Ibrida FTS5 (Citazioni)",
                "🕸️ Grafo Relazionale Interattivo",
            ]
        )

        with tab_fascicoli:
            st.subheader("Fascicoli Procedurali per CIG (Anti-Double-Counting)")
            st.caption(
                "Unifica Determinazione, Visto Contabile e Liquidazione sullo stesso `(Comune, CIG)` "
                "evitando di sommare più volte lo stesso affidamento."
            )
            if fascicoli_view:
                tot_evitato = sum(float(x.get("double_counting_evitato", 0.0)) for x in fascicoli_view)
                st.metric("Double-Counting Evitato (Importo Lordo − Netto)", f"€ {tot_evitato:,.2f}")
                st.dataframe(pd.DataFrame(fascicoli_view), width="stretch")

                cig_opts = [f"{x['cig']} — {x['comune']} (€ {x['importo_fascicolo']:,.2f})" for x in fascicoli_view[:100]]
                sel_cig_idx = st.selectbox(
                    "📄 Esporta Dossier Probatorio Fascicolo CIG (HTML pronto stampa/PDF)",
                    range(len(cig_opts)),
                    format_func=lambda i: cig_opts[i],
                    key="sel_dossier_cig",
                )
                chosen_f = fascicoli_view[sel_cig_idx]
                from delibere_comunali.web.control_room_helpers import build_evidentiary_dossier_html

                all_ext_for_dossier = t_store.get_extracted_atti(
                    provincia=prov_filter, regione=reg_filter, nome_comune=comune_scope
                )
                cig_atti = [
                    r for r in all_ext_for_dossier
                    if (r.get("cig") or "").strip().upper() == chosen_f["cig"]
                    and (r.get("nome_comune") or "") == chosen_f["comune"]
                ]
                dossier_html = build_evidentiary_dossier_html(
                    title=f"Dossier Probatorio CIG {chosen_f['cig']} — Comune di {chosen_f['comune']}",
                    subtitle=f"Beneficiario: {chosen_f.get('beneficiario_norm') or 'N/D'} | P.IVA: {chosen_f.get('piva') or 'N/D'}",
                    summary_kpis={
                        "CIG": chosen_f["cig"],
                        "Atti Collegati": chosen_f["atti_collegati"],
                        "Importo Netto": f"€ {chosen_f['importo_fascicolo']:,.2f}",
                        "Double-Counting Evitato": f"€ {chosen_f['double_counting_evitato']:,.2f}",
                    },
                    atti_rows=cig_atti,
                )
                st.download_button(
                    label=f"📥 Scarica Dossier CIG {chosen_f['cig']} (HTML/PDF)",
                    data=dossier_html.encode("utf-8"),
                    file_name=f"dossier_cig_{chosen_f['cig']}.html",
                    mime="text/html",
                    key="dl_dossier_cig",
                )
            else:
                st.info("Nessun fascicolo con CIG rilevato nell'ambito selezionato.")

        with tab_audit:
            st.subheader("Frazionamento / Sotto-Soglia Cross-Ente")
            if smurf_view:
                st.dataframe(pd.DataFrame(smurf_view), width="stretch")
            else:
                st.success("Nessun alert di frazionamento cross-ente oltre soglia nell'ambito selezionato.")

            st.subheader("Concentrazione Soggetti Multi-Comune (per Ruolo Istituzionale)")
            if sup_view:
                inst_bd = audit_report.get("institutional_breakdown") or {}
                if inst_bd:
                    ic1, ic2, ic3 = st.columns(3)
                    op = inst_bd.get("Operatore Economico", {})
                    pa_part = inst_bd.get("Partecipata / In-House", {})
                    ente_p = inst_bd.get("Ente Pubblico / Stazione Appaltante", {})
                    ic1.metric(
                        "🏢 Operatori Economici",
                        f"{op.get('suppliers_count', 0)}",
                        f"€ {op.get('total_spend', 0.0):,.0f}",
                    )
                    ic2.metric(
                        "🏛️ Partecipate / In-House",
                        f"{pa_part.get('suppliers_count', 0)}",
                        f"€ {pa_part.get('total_spend', 0.0):,.0f}",
                    )
                    ic3.metric(
                        "⚖️ Enti Pubblici / Staz. Appaltanti",
                        f"{ente_p.get('suppliers_count', 0)}",
                        f"€ {ente_p.get('total_spend', 0.0):,.0f}",
                    )

                all_roles = sorted({s.get("entity_role", "Operatore Economico") for s in sup_view})
                sel_roles = st.multiselect(
                    "Filtra per Ruolo Istituzionale:",
                    options=all_roles,
                    default=all_roles,
                    key="v2_sup_role_filter",
                )
                sup_filtered = [
                    s for s in sup_view if s.get("entity_role", "Operatore Economico") in sel_roles
                ] if sel_roles else sup_view
                st.dataframe(pd.DataFrame(sup_filtered), width="stretch")

                sup_opts = [
                    f"[{s.get('entity_role', 'Operatore Economico')}] {s.get('piva') or 'NO-PIVA'} — {s['beneficiario_norm']} ({s['comuni_count']} comuni, € {s['total_spend']:,.2f})"
                    for s in sup_filtered[:60]
                ]
                sel_sup_idx = st.selectbox(
                    "📄 Esporta Dossier Probatorio Soggetto Cross-Ente (HTML pronto stampa/PDF)",
                    range(len(sup_opts)),
                    format_func=lambda i: sup_opts[i],
                    key="sel_dossier_sup",
                )
                chosen_s = sup_filtered[sel_sup_idx]
                from delibere_comunali.web.control_room_helpers import build_evidentiary_dossier_html

                all_ext_sup = t_store.get_extracted_atti(
                    provincia=prov_filter, regione=reg_filter, nome_comune=comune_scope
                )
                sup_piva = (chosen_s.get("piva") or "").strip()
                sup_atti = [
                    r for r in all_ext_sup
                    if (sup_piva and (r.get("piva") or "").strip() == sup_piva)
                    or (not sup_piva and (r.get("beneficiario_norm") or "").strip() == chosen_s["beneficiario_norm"])
                ]
                sup_html = build_evidentiary_dossier_html(
                    title=f"Dossier Soggetto Cross-Ente — {chosen_s['beneficiario_norm']}",
                    subtitle=(
                        f"Ruolo: {chosen_s.get('entity_role', 'Operatore Economico')} | "
                        f"Chiave: {chosen_s['supplier_key']} | Comuni: {', '.join(chosen_s.get('comuni', []))}"
                    ),
                    summary_kpis={
                        "Ruolo Istituzionale": chosen_s.get("entity_role", "Operatore Economico"),
                        "Comuni Coinvolti": chosen_s["comuni_count"],
                        "Atti Totali": chosen_s["atti_count"],
                        "Spesa Netta Territoriale": f"€ {chosen_s['total_spend']:,.2f}",
                    },
                    atti_rows=sup_atti,
                )
                st.download_button(
                    label=f"📥 Scarica Dossier Soggetto ({chosen_s.get('piva') or chosen_s['beneficiario_norm'][:20]})",
                    data=sup_html.encode("utf-8"),
                    file_name=f"dossier_fornitore_{(chosen_s.get('piva') or 'benef').replace(' ', '_')}.html",
                    mime="text/html",
                    key="dl_dossier_sup",
                )
            else:
                st.info("Nessun fornitore condiviso rilevato nell'ambito selezionato.")

            c_ib, c_cig = st.columns(2)
            with c_ib:
                st.subheader("IBAN Condivisi tra Beneficiari Distinti")
                if iban_view:
                    st.dataframe(pd.DataFrame(iban_view), width="stretch")
                else:
                    st.success("Nessun IBAN condiviso anomalo.")
            with c_cig:
                st.subheader("Atti ≥ €5.000 Privi di CIG")
                if cig_view:
                    st.dataframe(pd.DataFrame(cig_view), width="stretch")
                else:
                    st.success("Nessun atto rilevante privo di CIG.")

        with tab_search:
            st.subheader(
                f"Ricerca Lessicale/Ibrida ({f'Solo {ente_selezionato.upper()}' if comune_scope else 'Tutto il Territorio'})"
            )
            q_terr = st.text_input("Query (CIG, P.IVA, fornitore, norma o parole chiave)", value="")
            if q_terr.strip():
                t_rag = TerritorialHybridRAG(store=t_store)
                hits = t_rag.search(
                    q_terr.strip(),
                    provincia=prov_filter,
                    regione=reg_filter,
                    nome_comune=comune_scope,
                    limit=20,
                )
                if hits:
                    st.dataframe(pd.DataFrame(hits), width="stretch")
                else:
                    st.warning("Nessuna citazione trovata per la query inserita.")

        with tab_kg:
            c_m1, c_m2 = st.columns([2, 1])
            kg_mode = c_m1.radio(
                "Livello di dettaglio grafo:",
                ["cross_entity_only", "suppliers_only", "full"],
                index=1,
                format_func=lambda m: (
                    "⭐ Solo Fornitori Cross-Ente (≥2 Comuni)"
                    if m == "cross_entity_only"
                    else (
                        "🎯 Comuni ↔ Fornitori / P.IVA (consigliato)"
                        if m == "suppliers_only"
                        else "🌐 Grafo Completo (Comuni, Atti, P.IVA, CIG, IBAN)"
                    )
                ),
                horizontal=True,
                key="v2_kg_mode",
            )
            max_n = c_m2.slider("Max nodi visualizzati", 30, 250, 120, 10, key="v2_kg_max")
            show_iso_v2 = c_m2.checkbox(
                "Mostra Comuni isolati",
                value=False,
                key="v2_kg_isolated",
                help="Include i Comuni che non hanno ancora fornitori estratti nel grafo.",
            )
            fig_kg = render_plotly_knowledge_graph(
                fed_kg,
                mode=kg_mode,
                max_nodes=max_n,
                include_isolated=show_iso_v2,
            )
            if fig_kg is not None:
                st.plotly_chart(fig_kg, width="stretch")
            else:
                st.info("Nessun nodo disponibile nel grafo per l'ambito selezionato.")
            with st.expander("📊 Statistiche Grafo Federato"):
                st.json(fed_kg["stats"])


# ==========================================
# 2. MODULO: BENCHMARKING COMUNI
# ==========================================
elif menu == "📈 Benchmarking Comuni":
    st.markdown('<p class="main-header">📈 Benchmarking Multi-Comune</p>', unsafe_allow_html=True)
    st.caption("Confronto diretto tra tutti gli enti ingeriti in `data/territorial.db`.")

    if not DEFAULT_TERRITORIAL_DB.exists():
        st.info("Database territoriale non trovato. Esegui `python run.py import-local-data --data-dir data --db data/territorial.db`.")
    else:
        from delibere_comunali.ingestion import TerritorialStore

        c_b1, c_b2 = st.columns(2)
        b_prov = c_b1.text_input("Filtra Provincia (es. AV)", value="", key="bench_prov").strip() or None
        b_reg = c_b2.text_input("Filtra Regione (es. Campania)", value="", key="bench_reg").strip() or None

        b_store = TerritorialStore(db_path=DEFAULT_TERRITORIAL_DB)
        bench_rows = compute_municipality_benchmarks(b_store, provincia=b_prov, regione=b_reg)
        if not bench_rows:
            st.warning("Nessun comune trovato per i filtri selezionati.")
        else:
            df_bench = pd.DataFrame(bench_rows)
            st.dataframe(df_bench, width="stretch")

            max_chart_n = len(df_bench)
            top_n = (
                st.slider(
                    "Numero Comuni nei grafici (Top N)",
                    min_value=min(5, max_chart_n),
                    max_value=max_chart_n,
                    value=min(20, max_chart_n),
                    step=1,
                    key="bench_top_n",
                )
                if max_chart_n > 5
                else max_chart_n
            )
            df_chart_spesa = df_bench.head(top_n)
            df_chart_atti = df_bench.sort_values(
                ["Atti Estratti", "Atti con CIG"], ascending=False
            ).head(top_n)

            col_g1, col_g2 = st.columns(2)
            with col_g1:
                fig_spesa = px.bar(
                    df_chart_spesa,
                    x="Comune",
                    y="Spesa Estratta (€)",
                    color="Fornitori P.IVA Unici",
                    title=f"Top {top_n} Comuni per Spesa Netta (€)",
                )
                fig_spesa.update_layout(xaxis_tickangle=-40, margin=dict(b=110, r=20))
                st.plotly_chart(fig_spesa, width="stretch")
            with col_g2:
                fig_atti = px.bar(
                    df_chart_atti,
                    x="Comune",
                    y=["Atti Estratti", "Atti con CIG", "Fornitori P.IVA Unici"],
                    barmode="group",
                    title=f"Top {top_n} Comuni — Copertura Atti, CIG e P.IVA",
                )
                fig_atti.update_layout(
                    xaxis_tickangle=-40,
                    legend=dict(
                        orientation="h",
                        yanchor="top",
                        y=1.08,
                        xanchor="center",
                        x=0.5,
                        title_text="",
                    ),
                    margin=dict(b=110, r=20, t=70),
                )
                st.plotly_chart(fig_atti, width="stretch")

            st.download_button(
                "📥 Esporta Benchmarking (CSV)",
                data=df_bench.to_csv(index=False).encode("utf-8"),
                file_name="benchmarking_comuni.csv",
                mime="text/csv",
            )


# ==========================================
# 3. MODULO: KNOWLEDGE GRAPH RELAZIONALE
# ==========================================
elif menu == "🕸️ Knowledge Graph Relazionale":
    st.markdown('<p class="main-header">🕸️ Knowledge Graph Relazionale</p>', unsafe_allow_html=True)
    kg_scope_txt = f"🏛️ Comune di **{ente_selezionato.upper()}**" if comune_scope else "🌍 **Tutto il Territorio (Cross-Ente)**"
    st.caption(f"Ambito attivo: {kg_scope_txt} — cambia ente o ambito dalla sidebar.")

    tab_live, tab_legacy = st.tabs(["🌐 Grafo Interattivo Live (v2 SQLite)", "📄 Grafo Statico Legacy (HTML)"])

    with tab_live:
        if not DEFAULT_TERRITORIAL_DB.exists():
            st.info("Esegui `python run.py import-local-data` per popolare il grafo interattivo.")
        else:
            from delibere_comunali.ingestion import TerritorialStore, build_federated_knowledge_graph

            kg_store = TerritorialStore(db_path=DEFAULT_TERRITORIAL_DB)
            col_k1, col_k2, col_k3 = st.columns([1, 2, 1])
            kg_prov = col_k1.text_input("Provincia (vuoto = tutti)", value="", key="kg_tab_prov").strip() or None
            kg_mode_2 = col_k2.radio(
                "Modalità visualizzazione:",
                ["cross_entity_only", "suppliers_only", "full"],
                index=1,
                format_func=lambda m: (
                    "⭐ Solo Fornitori Cross-Ente (≥2 Comuni)"
                    if m == "cross_entity_only"
                    else (
                        "🎯 Comuni ↔ Fornitori / P.IVA"
                        if m == "suppliers_only"
                        else "🌐 Grafo Completo (Atti, P.IVA, CIG, IBAN)"
                    )
                ),
                horizontal=True,
                key="kg_tab_mode",
            )
            kg_max_2 = col_k3.slider("Max nodi", 30, 250, 140, 10, key="kg_tab_max")
            show_iso_tab = col_k3.checkbox(
                "Mostra Comuni isolati",
                value=False,
                key="kg_tab_isolated",
            )

            fed_kg_live = build_federated_knowledge_graph(
                kg_store, provincia=kg_prov, nome_comune=comune_scope
            )
            fig_live = render_plotly_knowledge_graph(
                fed_kg_live,
                mode=kg_mode_2,
                max_nodes=kg_max_2,
                height=720,
                include_isolated=show_iso_tab,
            )
            if fig_live is not None:
                st.plotly_chart(fig_live, width="stretch")
                s_kg = fed_kg_live["stats"]
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("Nodi Totali", s_kg["node_count"])
                m2.metric("Archi Totali", s_kg["edge_count"])
                m3.metric("Comuni", s_kg["comuni_count"])
                m4.metric("P.IVA Distinte", s_kg["piva_count"])
            else:
                st.warning("Nessun dato disponibile nel grafo per l'ambito selezionato.")

    with tab_legacy:
        graph_path = BASE_PATH / "report/knowledge_graph.html"
        if graph_path.exists():
            st.components.v1.html(graph_path.read_text(encoding="utf-8", errors="replace"), height=760, scrolling=True)
        else:
            st.info(
                f"Nessun file HTML statico legacy in `{graph_path}`. "
                "Usa la scheda **Grafo Interattivo Live (v2 SQLite)** oppure rigenera il grafo legacy in Manutenzione."
            )


# ==========================================
# 4. MODULO: DASHBOARD DIREZIONALE (Singolo Ente)
# ==========================================
elif menu == "📊 Dashboard Direzionale":
    st.markdown('<p class="main-header">📊 Dashboard Direzionale Intelligence</p>', unsafe_allow_html=True)
    src_badge = "SQLite Territoriale v2" if df_all["_data_source"].iloc[0] == "sqlite_v2" else "CSV v1 (allegati_parsed.csv)"
    st.markdown(
        f'<p class="sub-header">Comune di {ente_selezionato.upper()} — Fonte: {src_badge}</p>',
        unsafe_allow_html=True,
    )

    c1, c2, c3, c4 = st.columns(4)
    spesa_totale = float(pd.to_numeric(df_certified["importo_clean"], errors="coerce").fillna(0.0).sum())
    piva_valid = df_certified["piva_beneficiario"].astype(str).str.strip()
    piva_uniche = int(piva_valid[(piva_valid != "") & (piva_valid.str.upper() != "NON IDENTIFICATO")].nunique())

    if "veridicità_score" in df_all.columns and pd.to_numeric(df_all["veridicità_score"], errors="coerce").notna().any():
        alta_ver = (pd.to_numeric(df_all["veridicità_score"], errors="coerce").fillna(0) >= 50).sum()
        quota_certificata = alta_ver / len(df_all) if len(df_all) else 0.0
    else:
        quota_certificata = (len(df_certified) / len(df_all)) if len(df_all) else 0.0

    c1.markdown(
        f'<div class="kpi-card"><div class="kpi-label">Spesa Certificata</div>'
        f'<div class="kpi-value">€ {spesa_totale:,.2f}</div></div>',
        unsafe_allow_html=True,
    )
    c2.markdown(
        f'<div class="kpi-card"><div class="kpi-label">Atti Analizzati</div>'
        f'<div class="kpi-value">{len(df_all):,}</div></div>',
        unsafe_allow_html=True,
    )
    c3.markdown(
        f'<div class="kpi-card"><div class="kpi-label">Fornitori P.IVA Unici</div>'
        f'<div class="kpi-value">{piva_uniche}</div></div>',
        unsafe_allow_html=True,
    )
    status_cls = "status-active" if quota_certificata >= 0.70 else "status-low"
    c4.markdown(
        f'<div class="kpi-card"><div class="kpi-label">Indice Copertura/Veridicità</div>'
        f'<div class="kpi-value {status_cls}">{quota_certificata:.1%}</div></div>',
        unsafe_allow_html=True,
    )

    st.markdown("---")
    col_left, col_right = st.columns([2, 1])

    with col_left:
        st.subheader("📈 Trend Temporale della Spesa")
        df_dated = df_certified[df_certified["anno_mese"] != ""].copy()
        if not df_dated.empty:
            df_trend = df_dated.groupby("anno_mese")["importo_clean"].sum().reset_index().sort_values("anno_mese")
            fig_trend = px.line(
                df_trend,
                x="anno_mese",
                y="importo_clean",
                markers=True,
                title="Spesa Mensile (€)",
                labels={"importo_clean": "Euro", "anno_mese": "Mese"},
            )
            fig_trend.update_layout(height=380)
            st.plotly_chart(fig_trend, width="stretch")
        else:
            st.info("Date atto non disponibili per costruire la serie storica mensile.")

    with col_right:
        st.subheader("📁 Distribuzione Categorie")
        cat_counts = df_all["category"].replace("", "Non classificato").value_counts().reset_index()
        cat_counts.columns = ["category", "count"]
        if not cat_counts.empty:
            fig_pie = px.pie(cat_counts, names="category", values="count", hole=0.4)
            fig_pie.update_layout(height=380, showlegend=False)
            st.plotly_chart(fig_pie, width="stretch")

    st.markdown("---")
    c_ben, c_rup, c_cap = st.columns(3)
    with c_ben:
        st.subheader("🏆 Top 5 Beneficiari (Volume)")
        ben_clean = df_certified[
            (df_certified["beneficiario"].str.strip() != "")
            & (df_certified["beneficiario"].str.upper() != "NON IDENTIFICATO")
            & (df_certified["importo_clean"] > 0)
        ]
        if not ben_clean.empty:
            top_ben = ben_clean.groupby("beneficiario")["importo_clean"].sum().sort_values(ascending=False).head(5)
            st.bar_chart(top_ben)
        else:
            st.info("Nessun beneficiario con importo disponibile.")

    with c_rup:
        st.subheader("👤 Top 5 RUP (N. Atti)")
        rup_s = df_certified["responsabile"].replace(
            {"": np.nan, "NON IDENTIFICATO": np.nan, "DI ADOTTARE GLI ATTI": np.nan}
        ).dropna()
        if not rup_s.empty:
            st.bar_chart(rup_s.value_counts().head(5))
        else:
            st.info("Nessun RUP strutturato disponibile.")

    with c_cap:
        st.subheader("💰 Top 5 Capitoli di Spesa")
        df_cap = df_certified[
            (df_certified["capitolo"].str.strip() != "")
            & (df_certified["capitolo"].str.upper() != "NON IDENTIFICATO")
            & (df_certified["importo_clean"] > 0)
        ]
        if not df_cap.empty:
            top_cap = df_cap.groupby("capitolo")["importo_clean"].sum().sort_values(ascending=False).head(5)
            st.bar_chart(top_cap)
        else:
            st.info("Nessun capitolo di spesa strutturato disponibile.")


# ==========================================
# 5. MODULO: ESPLORATORE ATTI (DATA EXPLORER)
# ==========================================
elif menu == "🔎 Esploratore Atti (Audit)":
    st.markdown('<p class="main-header">🔎 Data Explorer Avanzato</p>', unsafe_allow_html=True)

    max_slider = max(1000, int(float(df_all["importo_clean"].max() or 0)))
    with st.expander("🛠️ Filtri di Audit", expanded=True):
        f1, f2, f3 = st.columns(3)
        with f1:
            q_search = st.text_input("Cerca per Oggetto, Fornitore, P.IVA o CIG:")
        with f2:
            cats = sorted([c for c in df_all["category"].dropna().unique() if str(c).strip()])
            sel_cat = st.multiselect("Filtra per Categoria:", cats)
        with f3:
            min_amt, max_amt = st.slider("Range Importo (€):", 0, max_slider, (0, max_slider))

    df_filtered = df_all.copy()
    if q_search:
        mask = (
            df_filtered["oggetto"].str.contains(q_search, case=False, na=False)
            | df_filtered["beneficiario"].str.contains(q_search, case=False, na=False)
            | df_filtered["cig"].str.contains(q_search, case=False, na=False)
            | df_filtered["piva_beneficiario"].str.contains(q_search, case=False, na=False)
        )
        df_filtered = df_filtered[mask]
    if sel_cat:
        df_filtered = df_filtered[df_filtered["category"].isin(sel_cat)]

    df_filtered = df_filtered[
        (df_filtered["importo_clean"] >= min_amt) & (df_filtered["importo_clean"] <= max_amt)
    ]

    st.markdown(f"Trovati **{len(df_filtered)}** atti corrispondenti.")

    cols_to_show = [
        "risk_score",
        "data_atto",
        "doc_type",
        "category",
        "oggetto",
        "beneficiario",
        "piva_beneficiario",
        "importo_clean",
        "cig",
        "responsabile",
    ]
    available_cols = [c for c in cols_to_show if c in df_filtered.columns]
    table_df = df_filtered[available_cols]

    if MATPLOTLIB_AVAILABLE and "risk_score" in available_cols and not table_df.empty:
        st.dataframe(
            table_df.style.background_gradient(subset=["risk_score"], cmap="Reds", vmin=0, vmax=100),
            width="stretch",
        )
    else:
        st.dataframe(table_df, width="stretch")

    st.download_button(
        "📥 Scarica Selezione (CSV)",
        data=table_df.to_csv(index=False).encode("utf-8"),
        file_name=f"export_audit_{ente_selezionato}_{datetime.now().strftime('%Y%m%d')}.csv",
        mime="text/csv",
    )


# ==========================================
# 6. MODULO: ASSISTENTE RAG (IA + FTS5 v2)
# ==========================================
elif menu == "💬 Assistente RAG (IA)":
    st.markdown('<p class="main-header">💬 Assistente Ispettivo Integrato</p>', unsafe_allow_html=True)

    rag_mode = st.radio(
        "Motore di ricerca:",
        ["fts5_v2", "llm_v1"],
        format_func=lambda m: (
            "🔎 Ricerca Territoriale FTS5 (v2 — Locale, Istantanea, Zero API Key)"
            if m == "fts5_v2"
            else f"🤖 RAG Generativo LLM (v1 — Corpus {ente_selezionato.upper()})"
        ),
        horizontal=True,
    )

    if rag_mode == "fts5_v2":
        if not DEFAULT_TERRITORIAL_DB.exists():
            st.warning("Database `data/territorial.db` non trovato. Esegui prima `python run.py import-local-data`.")
        else:
            from delibere_comunali.ingestion import TerritorialStore
            from delibere_comunali.rag.territorial_rag import TerritorialHybridRAG

            col_r1, col_r2 = st.columns([3, 1])
            scope_hint = f"Solo {ente_selezionato.upper()}" if comune_scope else "Tutto il Territorio"
            q_fts = col_r1.text_input(
                f"Domanda o parole chiave [{scope_hint}] (es. IRPINIAMBIENTE, 02626510644, affidamento diretto, CIG):"
            )
            prov_r = col_r2.text_input("Provincia (opz.)", value="").strip() or None
            if q_fts.strip():
                t_rag = TerritorialHybridRAG(store=TerritorialStore(db_path=DEFAULT_TERRITORIAL_DB))
                hits = t_rag.search(
                    q_fts.strip(),
                    provincia=prov_r,
                    nome_comune=comune_scope,
                    limit=15,
                )
                if hits:
                    st.success(f"Trovate **{len(hits)}** citazioni auditabili:")
                    for idx, h in enumerate(hits, start=1):
                        header = (
                            f"**{idx}. {h.get('nome_comune', '')}** ({h.get('provincia', '')}) — "
                            f"`{h.get('section_type', 'FULL_TEXT')}` | CIG: `{h.get('cig') or 'N/D'}` | "
                            f"P.IVA: `{h.get('piva') or 'N/D'}` | Importo: `€ {h.get('importo_max') or 0:,.2f}`"
                        )
                        with st.expander(header, expanded=(idx <= 3)):
                            st.write(h.get("snippet") or h.get("content") or "")
                            st.caption(f"Atto: {h.get('oggetto', '')} | Score RRF: {h.get('rrf_score', 0):.4f}")
                else:
                    st.warning("Nessun risultato trovato per la query inserita.")
    else:
        st.info(f"Modalità RAG generativo connessa al corpus locale di **{ente_selezionato.upper()}**.")
        filter_rag = st.radio(
            "Filtro di ricerca:",
            ["Nessuno", "Solo Contabilità & Appalti", "Solo Competenze Personale"],
            index=1,
            horizontal=True,
        )
        only_accounting = filter_rag == "Solo Contabilità & Appalti"
        only_personnel = filter_rag == "Solo Competenze Personale"

        chat_key = f"messages_{ente_selezionato}"
        if chat_key not in st.session_state:
            st.session_state[chat_key] = []

        for msg in st.session_state[chat_key]:
            with st.chat_message(msg["role"]):
                st.markdown(msg["content"])

        if prompt := st.chat_input("Fai una domanda ispettiva (es. Quali sono gli affidamenti sotto i 40k euro?)"):
            st.session_state[chat_key].append({"role": "user", "content": prompt})
            with st.chat_message("user"):
                st.markdown(prompt)

            with st.spinner("L'auditor virtuale sta analizzando i documenti..."):
                try:
                    from delibere_comunali.web.rag_chat import esegui_query_rag_core

                    try:
                        risposta = esegui_query_rag_core(
                            query=prompt,
                            ente=ente_selezionato,
                            only_accounting=only_accounting,
                            only_personnel_competence=only_personnel,
                        )
                    except TypeError:
                        risposta = esegui_query_rag_core(
                            query=prompt,
                            ente=ente_selezionato,
                            only_accounting=only_accounting,
                        )
                except Exception as exc:
                    logging.exception("Errore RAG LLM v1: %s", exc)
                    risposta = (
                        f"⚠️ **RAG Generativo LLM non disponibile**: `{exc}`\n\n"
                        "Suggerimento: verifica `GEMINI_API_KEY` / ChromaDB oppure usa la modalità "
                        "**🔎 Ricerca Territoriale FTS5 (v2)** qui sopra (funziona subito offline)."
                    )

                with st.chat_message("assistant"):
                    st.markdown(risposta)
                st.session_state[chat_key].append({"role": "assistant", "content": risposta})


# ==========================================
# 7. MODULO: ANTIFRODE & ANOMALIE (Singolo Ente)
# ==========================================
elif menu == "🕵️ Analisi Antifrode & Anomalie":
    st.markdown('<p class="main-header">🕵️ Investigazione Antifrode & Anomalie</p>', unsafe_allow_html=True)
    st.info(
        "Analizza gli alert statistici (`atti_audited.csv`) del singolo Comune, "
        "con integrazione automatica degli alert v2 (`territorial.db`)."
    )

    audit_file_path = BASE_PATH / "atti_audited.csv"
    df_audit = pd.DataFrame()
    if audit_file_path.exists():
        try:
            df_audit = sanitize_csv_columns_for_audit(pd.read_csv(audit_file_path, low_memory=False))
        except Exception as exc:
            logging.exception("Errore lettura atti_audited.csv: %s", exc)
            st.warning(f"⚠️ Errore nel caricamento di `atti_audited.csv`: {exc}")

    if not df_audit.empty:
        df_anomalies = df_audit[df_audit["risk_score"] > 0].copy()
        if not df_anomalies.empty:
            c1, c2, c3 = st.columns(3)
            c1.markdown(
                f'<div class="kpi-card"><div class="kpi-label">Atti Sospetti (Hit Rate)</div>'
                f'<div class="kpi-value status-low">{len(df_anomalies)} / {len(df_audit)}</div></div>',
                unsafe_allow_html=True,
            )
            c2.markdown(
                f'<div class="kpi-card"><div class="kpi-label">Rischio Medio</div>'
                f'<div class="kpi-value">{df_anomalies["risk_score"].mean():.1f}/100</div></div>',
                unsafe_allow_html=True,
            )
            c3.markdown(
                f'<div class="kpi-card"><div class="kpi-label">Valore Economico Sospetto</div>'
                f'<div class="kpi-value">€ {df_anomalies["importo_clean"].sum():,.2f}</div></div>',
                unsafe_allow_html=True,
            )

            st.markdown("---")
            col_chart1, col_chart2 = st.columns(2)
            with col_chart1:
                st.subheader("📊 Distribuzione Tipologie Anomalie")
                non_empty_anom = df_anomalies["anomalie_rilevate"].replace("", np.nan).dropna()
                if not non_empty_anom.empty:
                    anomalie_list = (
                        non_empty_anom.str.split(" | ", regex=False, expand=True)
                        .stack()
                        .str.strip()
                        .value_counts()
                        .reset_index()
                    )
                    anomalie_list.columns = ["Tipo Anomalia", "Frequenza"]
                    fig_anomalie = px.bar(
                        anomalie_list,
                        x="Frequenza",
                        y="Tipo Anomalia",
                        orientation="h",
                        color="Frequenza",
                        color_continuous_scale="Reds",
                    )
                    fig_anomalie.update_layout(height=350, yaxis={"categoryorder": "total ascending"})
                    st.plotly_chart(fig_anomalie, width="stretch")
                else:
                    st.info("Nessuna etichetta testuale di anomalia disponibile.")

            with col_chart2:
                st.subheader("🎯 Entità a Maggior Rischio")
                top_risk_ben = (
                    df_anomalies.groupby("beneficiario_norm")["risk_score"]
                    .max()
                    .sort_values(ascending=False)
                    .head(5)
                    .reset_index()
                )
                fig_risk = px.bar(
                    top_risk_ben,
                    x="beneficiario_norm",
                    y="risk_score",
                    title="Top 5 Beneficiari (Score Massimo)",
                    color="risk_score",
                    color_continuous_scale="Reds",
                )
                fig_risk.update_layout(height=350)
                st.plotly_chart(fig_risk, width="stretch")

            st.markdown("---")
            min_risk = st.slider("🎯 Filtra per Risk Score Minimo:", 0, 100, 25, 5)
            df_f_anom = df_anomalies[df_anomalies["risk_score"] >= min_risk].sort_values("risk_score", ascending=False)
            st.write(f"Mostrando **{len(df_f_anom)}** atti oltre la soglia di rischio.")
            cols_disp = [
                c
                for c in ["risk_score", "anomalie_rilevate", "beneficiario_norm", "importo_clean", "data_atto", "pdf_name", "cig"]
                if c in df_f_anom.columns
            ]
            st.dataframe(df_f_anom[cols_disp], width="stretch", height=400)
        else:
            st.success("🎉 Nessuna anomalia statistica rilevata in `atti_audited.csv`.")
    else:
        st.info(
            f"File legacy `{audit_file_path}` non presente per **{ente_selezionato}**. "
            "Consulta la vista **🌍 Osservatorio Territoriale (v2)** per gli alert cross-ente e missing-CIG."
        )


# ==========================================
# 8. MODULO: AUDIT HITL & VALIDAZIONE
# ==========================================
elif menu == "🕵️ Audit HITL & Validazione":
    st.markdown('<p class="main-header">🕵️ Audit HITL & Validazione (Active Learning)</p>', unsafe_allow_html=True)
    st.info("Correggi gli errori di estrazione o segnala falsi positivi; i feedback sono salvati in CSV strutturato.")

    col1, col2 = st.columns([1, 1])
    df_valid = df_all[df_all["pdf_name"].str.strip() != ""].copy()

    if df_valid.empty:
        st.warning("Nessun documento con nome file valido disponibile per la revisione HITL.")
    else:
        conf_crit = 1.0 - pd.to_numeric(df_valid["conf_combined"], errors="coerce").fillna(0.5)
        ver_crit = (
            (100.0 - pd.to_numeric(df_valid["veridicità_score"], errors="coerce").fillna(50.0)) / 100.0
            if "veridicità_score" in df_valid.columns
            else 0.0
        )
        sol_crit = (
            (100.0 - pd.to_numeric(df_valid["solidità_globale"], errors="coerce").fillna(50.0)) / 100.0
            if "solidità_globale" in df_valid.columns
            else 0.0
        )
        risk_crit = pd.to_numeric(df_valid["risk_score"], errors="coerce").fillna(0.0) / 100.0

        df_ordered = df_valid.copy()
        df_ordered["criticality_score"] = (conf_crit * 0.4) + (ver_crit * 0.2) + (sol_crit * 0.2) + (risk_crit * 0.2)
        df_ordered = df_ordered.sort_values(by="criticality_score", ascending=False).reset_index(drop=True)

        opzioni_idx = list(range(len(df_ordered)))
        sel_idx = st.selectbox(
            "Seleziona l'Atto da revisionare (ordinati per criticità):",
            opzioni_idx,
            format_func=lambda i: f"{df_ordered.loc[i, 'pdf_name']} — {str(df_ordered.loc[i, 'oggetto'])[:90]}",
            key="hitl_selector",
        )
        riga_atto = df_ordered.loc[sel_idx]
        nome_pdf = str(riga_atto["pdf_name"])

        with col1:
            st.write(f"**Valori attuali per `{nome_pdf}`:**")
            cats_list = sorted({c for c in df_ordered["category"].astype(str) if c.strip()}) or ["Amministrativo"]
            cur_cat = str(riga_atto.get("category", cats_list[0]))
            cur_idx = cats_list.index(cur_cat) if cur_cat in cats_list else 0

            with st.form("feedback_form"):
                nuova_cat = st.selectbox("Categoria:", cats_list, index=cur_idx)
                nuovo_tipo_doc = st.text_input("Tipo Documento:", value=str(riga_atto.get("doc_type", "")))
                nuovo_rup = st.text_input("RUP (Responsabile):", value=str(riga_atto.get("responsabile", "")))
                nuovo_benef = st.text_input("Beneficiario:", value=str(riga_atto.get("beneficiario", "")))
                nuovo_piva = st.text_input("P.IVA Beneficiario:", value=str(riga_atto.get("piva_beneficiario", "")))
                nuovo_importo = st.text_input("Importo (€):", value=str(riga_atto.get("importo_clean", "")))
                nuovo_cig = st.text_input("CIG:", value=str(riga_atto.get("cig", "")))
                nuovo_cup = st.text_input("CUP:", value=str(riga_atto.get("cup", "")))
                nuova_data = st.text_input("Data Atto:", value=str(riga_atto.get("data_atto", "")))
                nuovo_numero = st.text_input("Numero Atto:", value=str(riga_atto.get("numero_atto", "")))
                nuovo_iban = st.text_input("IBAN:", value=str(riga_atto.get("iban", "")))
                nuovo_oggetto = st.text_area("Oggetto:", value=str(riga_atto.get("oggetto", "")), height=90)
                falso_positivo = st.checkbox("Segnala questo Alert come FALSO POSITIVO")

                if st.form_submit_button("💾 Archivia Correzione"):
                    report_dir = BASE_PATH / "report"
                    report_dir.mkdir(exist_ok=True, parents=True)
                    feedback_file = report_dir / "feedback_operatore.csv"
                    write_header = not feedback_file.exists()
                    with open(feedback_file, "a", encoding="utf-8", newline="") as f:
                        writer = csv.writer(f)
                        if write_header:
                            writer.writerow(
                                [
                                    "pdf_name",
                                    "doc_type",
                                    "responsabile",
                                    "beneficiario",
                                    "piva_beneficiario",
                                    "importo_max",
                                    "cig",
                                    "cup",
                                    "data_atto",
                                    "numero_atto",
                                    "iban",
                                    "oggetto",
                                    "category",
                                    "falso_positivo",
                                    "timestamp",
                                ]
                            )
                        writer.writerow(
                            [
                                nome_pdf,
                                nuovo_tipo_doc,
                                nuovo_rup,
                                nuovo_benef,
                                nuovo_piva,
                                nuovo_importo,
                                nuovo_cig,
                                nuovo_cup,
                                nuova_data,
                                nuovo_numero,
                                nuovo_iban,
                                nuovo_oggetto,
                                nuova_cat,
                                "SI" if falso_positivo else "NO",
                                datetime.now().isoformat(),
                            ]
                        )
                    st.success(f"✅ Correzione salvata in `{feedback_file}`.")

        with col2:
            st.subheader("📄 Visualizzatore Documento")
            resolved = resolve_pdf_path(str(riga_atto.get("pdf_path", "")), nome_pdf, BASE_PATH)
            if resolved is not None:
                st.caption(f"File: `{resolved}`")
                st.markdown(get_pdf_display(resolved), unsafe_allow_html=True)
            else:
                st.warning(
                    f"PDF originale non trovato in `{BASE_PATH / 'pdf'}` per `{nome_pdf}` "
                    "(verifica che il file PDF sia presente nella cartella `pdf/` del Comune)."
                )


# ==========================================
# 9. MODULO: INTELLIGENCE & MANUTENZIONE
# ==========================================
elif menu == "⚙️ Intelligence & Manutenzione":
    st.markdown('<p class="main-header">⚙️ Gestione Sistema & Pipeline</p>', unsafe_allow_html=True)

    col1, col2 = st.columns(2)
    with col1:
        st.subheader("🔄 Aggiornamento Store Territoriale (v2)")
        if st.button("🌍 Rigenera DB Territoriale v2 (import-local-data)"):
            with st.spinner("Import locale di tutti i Comuni in `data/territorial.db`..."):
                try:
                    res = subprocess.run(
                        [
                            sys.executable,
                            str(PROJECT_ROOT / "run.py"),
                            "import-local-data",
                            "--data-dir",
                            "data",
                            "--db",
                            str(DEFAULT_TERRITORIAL_DB),
                        ],
                        check=True,
                        cwd=str(PROJECT_ROOT),
                        capture_output=True,
                        text=True,
                    )
                    st.cache_data.clear()
                    st.success("✅ Store territoriale v2 aggiornato!")
                    if res.stdout:
                        st.code(res.stdout)
                except subprocess.CalledProcessError as exc:
                    st.error(f"❌ Errore import v2: {exc}")
                    if exc.stderr:
                        st.code(exc.stderr)

        st.markdown("---")
        st.subheader(f"🛠️ Rigenera Report Legacy v1 ({ente_selezionato})")
        if st.button("🚀 Rigenera Report v1 (Grafo, Topologia, Audit)"):
            with st.spinner("Esecuzione pipeline v1 in corso..."):
                try:
                    for subcmd in ("build-kg", "analyze-topology", "audit"):
                        subprocess.run(
                            [sys.executable, str(PROJECT_ROOT / "run.py"), subcmd, "--base", str(BASE_PATH)],
                            check=True,
                            cwd=str(PROJECT_ROOT),
                            capture_output=True,
                            text=True,
                        )
                    st.cache_data.clear()
                    st.success("✅ Report v1 aggiornati!")
                except subprocess.CalledProcessError as exc:
                    logging.exception("Errore rigenerazione v1: %s", exc)
                    st.error(f"❌ Errore nel comando v1: {exc}")
                    if exc.stderr:
                        st.code(exc.stderr)

    with col2:
        st.subheader("🧼 Sincronizza Feedback Excel (Active Learning)")
        uploaded_excel = st.file_uploader("Carica Excel revisionato (`albo_analisi.xlsx`)", type=["xlsx"])
        if st.button("Applica Feedback Excel"):
            if uploaded_excel is None:
                st.warning("⚠️ Carica prima un file Excel.")
            else:
                csv_path = BASE_PATH / "allegati_parsed.csv"
                if not csv_path.exists():
                    st.error(f"Database `{csv_path}` non trovato.")
                else:
                    df_main = pd.read_csv(csv_path, low_memory=False)
                    updates = 0
                    try:
                        uploaded_excel.seek(0)
                        df_rev = pd.read_excel(uploaded_excel, sheet_name="revisione_ml").dropna(subset=["categoria_corretta"])
                        for _, r in df_rev.iterrows():
                            mask = df_main["pdf_name"] == r["pdf_name"]
                            df_main.loc[mask, "category"] = r["categoria_corretta"]
                            df_main.loc[mask, "classification_confidence"] = "human_reviewed"
                            updates += 1
                    except Exception as exc:
                        st.warning(f"Foglio `revisione_ml` non applicato: {exc}")

                    try:
                        uploaded_excel.seek(0)
                        df_an = pd.read_excel(uploaded_excel, sheet_name="anomalie_da_addestrare").dropna(
                            subset=["conferma_anomalia"]
                        )
                        for _, r in df_an.iterrows():
                            if str(r["conferma_anomalia"]).strip().upper() == "NO":
                                mask = df_main["pdf_name"] == r["pdf_name"]
                                df_main.loc[mask, "anomalie"] = "Falso Positivo (Validato Umanamente)"
                                updates += 1
                    except Exception as exc:
                        st.warning(f"Foglio `anomalie_da_addestrare` non applicato: {exc}")

                    if updates > 0:
                        df_main.to_csv(csv_path, index=False)
                        st.cache_data.clear()
                        st.success(f"✅ Applicati {updates} aggiornamenti.")
                        st.rerun()
                    else:
                        st.info("Nessuna correzione trovata nel file Excel.")

    st.markdown("---")
    st.subheader("📥 Export Certificati & Linked Open Data")
    c_exp1, c_exp2 = st.columns(2)

    with c_exp1:
        try:
            from reportlab.lib.pagesizes import A4
            from reportlab.pdfgen import canvas

            buffer = io.BytesIO()
            c = canvas.Canvas(buffer, pagesize=A4)
            c.setFont("Helvetica-Bold", 16)
            c.drawString(80, 800, f"CERTIFICATO DI AUDIT - COMUNE DI {ente_selezionato.upper()}")
            c.setFont("Helvetica", 12)
            c.drawString(80, 770, f"Data: {datetime.now().strftime('%d/%m/%Y %H:%M')}")
            c.drawString(80, 740, f"Totale Atti Analizzati: {len(df_all)}")
            c.drawString(80, 720, f"Atti Certificati: {len(df_certified)}")
            tot_val = float(df_certified["importo_clean"].sum()) if not df_certified.empty else 0.0
            c.drawString(80, 700, f"Volume Spesa: Euro {tot_val:,.2f}")
            c.save()
            buffer.seek(0)
            st.download_button(
                "📜 Scarica Certificato di Audit (PDF)",
                data=buffer,
                file_name=f"Certificato_Audit_{ente_selezionato}.pdf",
                mime="application/pdf",
            )
        except ImportError:
            st.info("Installa `reportlab` (`pip install reportlab`) per esportare il certificato PDF.")

    with c_exp2:
        lod_path = BASE_PATH / "report/albo_linked_data.jsonld"
        if lod_path.exists():
            st.download_button(
                "📂 Scarica Linked Open Data (JSON-LD)",
                data=lod_path.read_bytes(),
                file_name=f"LOD_{ente_selezionato}.jsonld",
                mime="application/ld+json",
            )
        else:
            st.caption(f"Nessun file JSON-LD legacy in `{lod_path}`.")
