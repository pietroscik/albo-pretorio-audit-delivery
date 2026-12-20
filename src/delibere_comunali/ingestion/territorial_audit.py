"""
Motore di Audit Territoriale Cross-Ente & Knowledge Graph Federato (Milestone 3).

Progettato specificamente per il Regolatore (ANAC, Corte dei Conti, Osservatori
Regionali/Provinciali, Prefetture): supera l'analisi "a silos" del singolo Comune
individuando pattern anomali che emergono solo incrociando più enti sullo stesso territorio:
1. Concentrazione fornitori multi-comune (stesso beneficiario su >= N comuni).
2. Frazionamento territoriale / sotto-soglia cross-ente (singoli atti < soglia,
   ma spesa cumulata sul territorio > soglia).
3. Anomalie IBAN / CIG (stesso IBAN su beneficiari diversi tra enti; atti ad alto
   importo privi di CIG).
4. Knowledge Graph Federato (`Comune` -> `Atto` -> `Beneficiario` / `IBAN` / `CIG`).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional

from delibere_comunali.ingestion.territorial_store import TerritorialStore

_NON_PROCUREMENT_KEYWORDS = (
    "bilancio",
    "rendiconto",
    "progr_annuale",
    "programma annuale",
    "dup",
    "triennale",
    "stato_patrimoniale",
    "stato patrimoniale",
    "fabbisogno",
    "personale",
    "salvaguardia",
    "regolamento",
    "statuto",
    "consiglio comunale",
    "consigliocomunale",
    "aliquote",
    "tariffe",
    "tributi",
    "piao",
    "peg",
    "piano_esecutivo",
    "conto_consuntivo",
    "riaccertamento",
    "reimputati",
)


ROLE_OPERATORE_ECONOMICO = "Operatore Economico"
ROLE_PARTECIPATA = "Partecipata / In-House"
ROLE_ENTE_PUBBLICO = "Ente Pubblico / Stazione Appaltante"

_ENTE_PUBBLICO_KEYWORDS = (
    "COMUNE DI",
    "PROVINCIA DI",
    "REGIONE ",
    "UNIONE DEI COMUNI",
    "COMUNITA MONTANA",
    "PERSONALE DIPENDENTE",
    "DIPENDENTI COMUNALI",
    "TESORERIA",
    "INPS",
    "INAIL",
    "AGENZIA DELLE ENTRATE",
    "MINISTERO",
    "PREFETTURA",
    "QUESTURA",
    "AZIENDA SANITARIA",
    "ASL ",
    "ISTITUTO COMPRENSIVO",
    "UNIVERSITA",
    "CONSORZIO INTERCOMUNALE",
    "AMBITO TERRITORIALE",
    "AUTORITA DI BACINO",
)

_PARTECIPATA_KEYWORDS = (
    "IRPINIAMBIENTE",
    "IRPINIA AMBIENTE",
    "ALTO CALORE",
    "ASIA ",
    "ACOS ",
    "SOGESID",
    "CONSIP",
    "ASMEL",
    "FORMEZ",
    "ANAC",
    "POSTE ITALIANE",
    "ENEL",
    "A2A",
    "HERA COMM",
    "IREN",
    "ACEA",
    "TERNA",
    "SNAM",
    "TRENITALIA",
    "AIR CAMPANIA",
    "EAV",
    "S C P A",
    "IN HOUSE",
    "SOCIETA PUBBLICA",
)


def classify_entity_role(
    beneficiario_norm: str = "",
    piva: str = "",
    observed_names: Optional[List[str]] = None,
    is_municipal_header_piva: bool = False,
) -> str:
    """
    Classifica il ruolo istituzionale del soggetto in tre categorie RegTech:
    - `Ente Pubblico / Stazione Appaltante` (enti locali, PA, personale interno, P.IVA intestazione ente)
    - `Partecipata / In-House` (società in-house, multi-utility pubbliche, centrali di committenza)
    - `Operatore Economico` (fornitori privati di mercato)
    """
    import re as _re

    if is_municipal_header_piva:
        return ROLE_ENTE_PUBBLICO

    primary = (beneficiario_norm or "").upper().strip()
    candidates = [primary] + [c.upper().strip() for c in (observed_names or []) if c and c.strip()]
    joined_all = " | ".join(c for c in candidates if c)
    if not joined_all:
        return ROLE_OPERATORE_ECONOMICO

    if any(kw in joined_all for kw in _ENTE_PUBBLICO_KEYWORDS):
        return ROLE_ENTE_PUBBLICO

    # Per Partecipata / In-House verifica sul nome canonico principale (con word-boundary per acronimi brevi)
    # così eventuali varianti rumorose (es. "HALLEY CAMPANIA ... ANAC/CONSIP") non declassano un operatore privato.
    target = primary or joined_all
    for kw in _PARTECIPATA_KEYWORDS:
        kw_clean = kw.strip()
        if len(kw_clean) <= 5:
            if _re.search(rf"\b{_re.escape(kw_clean)}\b", target):
                return ROLE_PARTECIPATA
        elif kw_clean in target:
            return ROLE_PARTECIPATA
    return ROLE_OPERATORE_ECONOMICO


def run_territorial_audit(
    store: TerritorialStore,
    provincia: Optional[str] = None,
    regione: Optional[str] = None,
    sotto_soglia_threshold: float = 40000.0,
    min_comuni_concentration: int = 2,
    missing_cig_threshold: float = 5000.0,
) -> Dict[str, Any]:
    """
    Esegue l'audit cross-ente su tutti gli atti estratti nell'ambito territoriale.
    """
    summary = store.get_territorial_summary(provincia=provincia, regione=regione)
    raw_rows = store.get_extracted_atti(provincia=provincia, regione=regione)

    from delibere_comunali.ingestion.level1_worker import normalize_beneficiario

    # Deduplica righe duplicate sullo stesso (codice_istat, dettaglio_url) da precedenti run L0
    # e ri-normalizza a runtime i beneficiari + scarta outlier > €50M (fondi nazionali PNRR / codici)
    rows: List[Dict[str, Any]] = []
    seen_act_urls = set()
    for raw in raw_rows:
        r = dict(raw)
        det_url = (r.get("dettaglio_url") or "").strip()
        if det_url.lower().startswith(("http://", "https://")):
            dedup_key = (r.get("codice_istat", ""), det_url)
            if dedup_key in seen_act_urls:
                continue
            seen_act_urls.add(dedup_key)

        r["beneficiario_norm"] = normalize_beneficiario(r.get("beneficiario_norm") or "")
        imp_raw = r.get("importo_max")
        if imp_raw is not None and float(imp_raw) > 50_000_000.0:
            r["importo_max"] = None
        rows.append(r)

    by_benef: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_iban: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    missing_cig_alerts: List[Dict[str, Any]] = []

    # 0. Auto-rilevamento P.IVA istituzionali di intestazione comunale:
    # una P.IVA che compare con "PERSONALE DIPENDENTE" / "COMUNE DI" / "TESORERIA" oppure
    # con >=6 denominazioni distinte dentro lo stesso Comune è la P.IVA dell'Ente emittente.
    piva_comune_names: Dict[tuple, set] = defaultdict(set)
    municipal_header_pivas: set = set()
    for r in rows:
        piva = (r.get("piva") or "").strip()
        benef = (r.get("beneficiario_norm") or "").strip()
        istat = (r.get("codice_istat") or "").strip()
        if piva and benef:
            piva_comune_names[(piva, istat)].add(benef)
            if any(kw in benef for kw in ("PERSONALE DIPENDENTE", "DIPENDENTI COMUNALI", "COMUNE DI", "TESORERIA")):
                municipal_header_pivas.add(piva)
    for (piva, _istat), names_set in piva_comune_names.items():
        if len(names_set) >= 6:
            municipal_header_pivas.add(piva)

    # 0b. Entity resolution: mappa denominazione -> P.IVA dominante così righe prive di P.IVA
    # (es. "HALLEY CAMPANIA" o "IRPINIA AMBIENTE") confluiscono nello stesso fornitore canonico
    name_piva_counts: Dict[str, Counter] = defaultdict(Counter)
    compact_piva_counts: Dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        piva = (r.get("piva") or "").strip()
        benef = (r.get("beneficiario_norm") or "").strip()
        if piva and piva not in municipal_header_pivas and benef and len(benef) >= 5:
            name_piva_counts[benef][piva] += 1
            compact = benef.replace(" ", "")
            if len(compact) >= 6:
                compact_piva_counts[compact][piva] += 1

    name_to_piva: Dict[str, str] = {
        k: cnt.most_common(1)[0][0] for k, cnt in name_piva_counts.items()
    }
    compact_to_piva: Dict[str, str] = {
        k: cnt.most_common(1)[0][0] for k, cnt in compact_piva_counts.items()
    }

    for r in rows:
        benef = (r.get("beneficiario_norm") or "").strip()
        piva = (r.get("piva") or "").strip()
        iban = (r.get("iban") or "").strip()
        cig = (r.get("cig") or "").strip()
        importo = r.get("importo_max")

        if not piva and benef:
            piva = name_to_piva.get(benef) or compact_to_piva.get(benef.replace(" ", ""), "")

        # Chiave deterministica cross-ente: preferisci P.IVA se presente, altrimenti beneficiario_norm
        supplier_key = f"PIVA:{piva}" if piva else benef
        if supplier_key:
            by_benef[supplier_key].append(r)
        if iban:
            by_iban[iban].append(r)

        oggetto_lower = (r.get("oggetto") or "").lower()
        tip_lower = (r.get("tipologia") or "").lower()
        cat_upper = (r.get("triage_reason") or "").upper()
        is_non_procurement_cat = cat_upper in {
            "BILANCIO_E_PROGRAMMAZIONE",
            "REGOLAMENTI_E_GOVERNANCE",
            "PERSONALE_E_CONCORSI",
            "AMMINISTRATIVO_MINORE",
        } or tip_lower in {
            "attestazione pubblicazione",
            "stato civile / matrimonio",
            "bilancio / contabilità",
            "regolamento / statuto",
        }
        is_budget_or_plan = is_non_procurement_cat or any(
            kw in oggetto_lower or kw in tip_lower
            for kw in _NON_PROCUREMENT_KEYWORDS
        )
        if (
            importo is not None
            and float(importo) >= missing_cig_threshold
            and not cig
            and not is_budget_or_plan
        ):
            missing_cig_alerts.append(
                {
                    "atto_uid": r["atto_uid"],
                    "comune": r.get("nome_comune", ""),
                    "codice_istat": r.get("codice_istat", ""),
                    "importo_max": float(importo),
                    "beneficiario": benef,
                    "piva": piva,
                    "oggetto": (r.get("oggetto") or "")[:160],
                }
            )

    # 1. Fascicoli Procedurali per (Comune, CIG) -> evita double-counting tra Impegno / Visto / Liquidazione
    by_fascicolo: Dict[tuple, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        cig_val = (r.get("cig") or "").strip().upper()
        if cig_val:
            by_fascicolo[(r.get("codice_istat", ""), cig_val)].append(r)

    fascicoli_procedurali: List[Dict[str, Any]] = []
    for (istat_k, cig_k), f_items in by_fascicolo.items():
        # Deduplica file identici (stesso pdf_sha256) nello stesso fascicolo
        seen_sha = set()
        uniq_items: List[Dict[str, Any]] = []
        for it in f_items:
            sha = (it.get("pdf_sha256") or "").strip()
            if sha and sha in seen_sha:
                continue
            if sha:
                seen_sha.add(sha)
            uniq_items.append(it)

        f_amounts = [float(i["importo_max"]) for i in uniq_items if i.get("importo_max") is not None]
        imp_net = round(max(f_amounts), 2) if f_amounts else 0.0
        imp_gross = round(sum(f_amounts), 2) if f_amounts else 0.0
        fasi = sorted({(i.get("tipologia") or "Atto").strip() for i in uniq_items if (i.get("tipologia") or "").strip()})
        pivas = sorted({(i.get("piva") or "").strip() for i in uniq_items if (i.get("piva") or "").strip()})
        cups = sorted({(i.get("cup") or "").strip() for i in uniq_items if (i.get("cup") or "").strip()})
        bens = sorted({(i.get("beneficiario_norm") or "").strip() for i in uniq_items if (i.get("beneficiario_norm") or "").strip()})
        f_piva = pivas[0] if pivas else ""
        f_ben = bens[0] if bens else ""
        f_role = classify_entity_role(
            f_ben,
            piva=f_piva,
            observed_names=bens,
            is_municipal_header_piva=bool(f_piva and f_piva in municipal_header_pivas),
        )
        fascicoli_procedurali.append(
            {
                "comune": uniq_items[0].get("nome_comune") or istat_k,
                "codice_istat": istat_k,
                "cig": cig_k,
                "cup": cups[0] if cups else "",
                "piva": f_piva,
                "beneficiario_norm": f_ben,
                "entity_role": f_role,
                "atti_collegati": len(uniq_items),
                "fasi": fasi,
                "importo_fascicolo": imp_net,
                "importo_lordo_atti": imp_gross,
                "double_counting_evitato": round(max(0.0, imp_gross - imp_net), 2),
            }
        )
    fascicoli_procedurali.sort(key=lambda x: (x["atti_collegati"], x["importo_fascicolo"]), reverse=True)

    # 2. Concentrazione fornitori multi-comune & 3. Smurfing / sotto-soglia territoriale (anti-double-counting)
    cross_entity_suppliers: List[Dict[str, Any]] = []
    cross_entity_smurfing: List[Dict[str, Any]] = []

    for supplier_key, items in by_benef.items():
        comuni_set = sorted({i.get("nome_comune") or i.get("codice_istat", "") for i in items})
        if len(comuni_set) < min_comuni_concentration:
            continue

        # Anti-double-counting:
        # 1) Deduplica PDF binari identici (stesso pdf_sha256)
        # 2) Dentro lo stesso (Comune, CIG) prendi max(importo_max) per non sommare Determina + Visto + Liquidazione
        seen_shas = set()
        cig_bucket_max: Dict[tuple, float] = {}
        non_cig_amounts: List[float] = []
        gross_amounts: List[float] = []

        for it in items:
            imp_raw = it.get("importo_max")
            if imp_raw is not None:
                gross_amounts.append(float(imp_raw))
            sha = (it.get("pdf_sha256") or "").strip()
            if sha:
                if sha in seen_shas:
                    continue
                seen_shas.add(sha)
            if imp_raw is None:
                continue
            val = float(imp_raw)
            cig_val = (it.get("cig") or "").strip().upper()
            if cig_val:
                key_fc = (it.get("codice_istat") or it.get("nome_comune", ""), cig_val)
                if key_fc not in cig_bucket_max or val > cig_bucket_max[key_fc]:
                    cig_bucket_max[key_fc] = val
            else:
                non_cig_amounts.append(val)

        dedup_amounts = list(cig_bucket_max.values()) + non_cig_amounts
        total_spend = round(sum(dedup_amounts), 2)
        gross_spend = round(sum(gross_amounts), 2)
        max_single = max(dedup_amounts) if dedup_amounts else 0.0
        piva_val = supplier_key[5:] if supplier_key.startswith("PIVA:") else ""
        name_counts = Counter(
            (i.get("beneficiario_norm") or "").strip()
            for i in items
            if (i.get("beneficiario_norm") or "").strip()
        )
        names = sorted(name_counts.keys())
        # Preferisci la denominazione più frequente (a parità, la più concisa)
        display_benef = (
            min(name_counts.keys(), key=lambda n: (-name_counts[n], len(n), n))
            if name_counts
            else supplier_key
        )
        entity_role = classify_entity_role(
            display_benef,
            piva=piva_val,
            observed_names=names,
            is_municipal_header_piva=bool(piva_val and piva_val in municipal_header_pivas),
        )

        entry = {
            "supplier_key": supplier_key,
            "piva": piva_val,
            "beneficiario_norm": display_benef,
            "entity_role": entity_role,
            "denominazioni_osservate": names,
            "comuni_count": len(comuni_set),
            "comuni": comuni_set,
            "atti_count": len(items),
            "fascicoli_count": len(cig_bucket_max) + len(non_cig_amounts),
            "total_spend": total_spend,
            "gross_spend": gross_spend,
            "max_single_amount": round(max_single, 2),
        }
        cross_entity_suppliers.append(entry)

        # Sotto-soglia cross-ente: escludi gli Enti Pubblici / Stazioni Appaltanti (stipendi/trasferimenti interni)
        if (
            entity_role != ROLE_ENTE_PUBBLICO
            and dedup_amounts
            and max_single < sotto_soglia_threshold
            and total_spend >= sotto_soglia_threshold
        ):
            cross_entity_smurfing.append(
                {
                    **entry,
                    "threshold": sotto_soglia_threshold,
                    "reason": (
                        f"Singoli affidamenti <= €{max_single:,.2f} (< €{sotto_soglia_threshold:,.0f}), "
                        f"ma cumulato netto territoriale su {len(comuni_set)} comuni = €{total_spend:,.2f}"
                    ),
                }
            )

    cross_entity_suppliers.sort(key=lambda x: (x["comuni_count"], x["total_spend"]), reverse=True)
    cross_entity_smurfing.sort(key=lambda x: x["total_spend"], reverse=True)

    # Riepilogo istituzionale per ruolo (Operatore Economico vs Partecipata/In-House vs Ente Pubblico)
    institutional_breakdown: Dict[str, Dict[str, Any]] = {
        ROLE_OPERATORE_ECONOMICO: {"suppliers_count": 0, "total_spend": 0.0, "atti_count": 0},
        ROLE_PARTECIPATA: {"suppliers_count": 0, "total_spend": 0.0, "atti_count": 0},
        ROLE_ENTE_PUBBLICO: {"suppliers_count": 0, "total_spend": 0.0, "atti_count": 0},
    }
    for s in cross_entity_suppliers:
        bucket = institutional_breakdown.setdefault(
            s["entity_role"], {"suppliers_count": 0, "total_spend": 0.0, "atti_count": 0}
        )
        bucket["suppliers_count"] += 1
        bucket["total_spend"] = round(bucket["total_spend"] + float(s["total_spend"]), 2)
        bucket["atti_count"] += int(s["atti_count"])

    # 4. IBAN condiviso tra denominazioni beneficiarie realmente diverse
    shared_iban_alerts: List[Dict[str, Any]] = []
    for iban, items in by_iban.items():
        distinct_benef = sorted({(i.get("beneficiario_norm") or "").strip() for i in items if (i.get("beneficiario_norm") or "").strip()})
        # Riduce varianti prefisso/spazi della stessa società (es. "ECO" e "ECOAMBIENTE", "IRPINIA AMBIENTE" e "IRPINIAMBIENTE")
        canonical_roots: List[str] = []
        for name in sorted(distinct_benef, key=len, reverse=True):
            comp = name.replace(" ", "")
            if not any(comp in existing or existing in comp for existing in canonical_roots):
                canonical_roots.append(comp)
        comuni_set = sorted({i.get("nome_comune") or i.get("codice_istat", "") for i in items})
        if len(canonical_roots) >= 2:
            shared_iban_alerts.append(
                {
                    "iban": iban,
                    "beneficiari_distinti": distinct_benef,
                    "comuni": comuni_set,
                    "atti_count": len(items),
                }
            )

    return {
        "territorial_summary": summary,
        "extracted_atti_analyzed": len(rows),
        "institutional_breakdown": institutional_breakdown,
        "fascicoli_procedurali": fascicoli_procedurali,
        "cross_entity_suppliers": cross_entity_suppliers,
        "cross_entity_smurfing_alerts": cross_entity_smurfing,
        "shared_iban_alerts": shared_iban_alerts,
        "missing_cig_alerts": sorted(
            missing_cig_alerts, key=lambda x: x["importo_max"], reverse=True
        ),
    }


def build_federated_knowledge_graph(
    store: TerritorialStore,
    provincia: Optional[str] = None,
    regione: Optional[str] = None,
    nome_comune: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Costruisce il Knowledge Graph territoriale federato (o del singolo Comune)
    unificando entità condivise (P.IVA, Beneficiari, IBAN, CIG).

    Restituisce una rappresentazione JSON-ready (`nodes`, `edges`, `stats`)
    senza dipendere obbligatoriamente da librerie grafiche esterne.
    """
    rows = store.get_extracted_atti(
        provincia=provincia, regione=regione, nome_comune=nome_comune
    )
    nodes: Dict[str, Dict[str, Any]] = {}
    edges: List[Dict[str, Any]] = []

    for r in rows:
        istat = r.get("codice_istat", "")
        comune_id = f"comune:{istat}"
        if comune_id not in nodes:
            nodes[comune_id] = {
                "id": comune_id,
                "type": "Comune",
                "label": r.get("nome_comune") or istat,
                "provincia": r.get("provincia", ""),
                "regione": r.get("regione", ""),
            }

        atto_id = f"atto:{r['atto_uid'][:12]}"
        nodes[atto_id] = {
            "id": atto_id,
            "type": "Atto",
            "label": f"{r.get('tipologia') or 'Atto'} {r.get('numero_atto') or ''}".strip(),
            "importo_max": r.get("importo_max"),
            "data_pubblicazione": r.get("data_pubblicazione", ""),
        }
        edges.append({"source": comune_id, "target": atto_id, "relation": "EMETTE"})

        benef = (r.get("beneficiario_norm") or "").strip()
        if benef:
            benef_id = f"beneficiario:{benef}"
            if benef_id not in nodes:
                nodes[benef_id] = {"id": benef_id, "type": "Beneficiario", "label": benef}
            edges.append(
                {
                    "source": atto_id,
                    "target": benef_id,
                    "relation": "ASSEGNA_A",
                    "importo": r.get("importo_max"),
                }
            )

        piva = (r.get("piva") or "").strip()
        if piva:
            piva_id = f"piva:{piva}"
            if piva_id not in nodes:
                nodes[piva_id] = {"id": piva_id, "type": "P_IVA", "label": piva}
            edges.append({"source": atto_id, "target": piva_id, "relation": "IDENTIFICA_PIVA"})

        iban = (r.get("iban") or "").strip()
        if iban:
            iban_id = f"iban:{iban}"
            if iban_id not in nodes:
                nodes[iban_id] = {"id": iban_id, "type": "IBAN", "label": iban}
            edges.append({"source": atto_id, "target": iban_id, "relation": "PAGA_SU"})

        cig = (r.get("cig") or "").strip()
        if cig:
            cig_id = f"cig:{cig}"
            if cig_id not in nodes:
                nodes[cig_id] = {"id": cig_id, "type": "CIG", "label": cig}
            edges.append({"source": atto_id, "target": cig_id, "relation": "RIFERISCE_CIG"})

    return {
        "scope": {"provincia": provincia, "regione": regione},
        "nodes": list(nodes.values()),
        "edges": edges,
        "stats": {
            "node_count": len(nodes),
            "edge_count": len(edges),
            "comuni_count": sum(1 for n in nodes.values() if n["type"] == "Comune"),
            "beneficiari_count": sum(1 for n in nodes.values() if n["type"] == "Beneficiario"),
            "piva_count": sum(1 for n in nodes.values() if n["type"] == "P_IVA"),
        },
    }
