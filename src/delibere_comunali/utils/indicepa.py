"""Importazione riproducibile dei dati dei comuni dai dataset IndicePA."""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import pandas as pd
import requests

CKAN_API_URL = "https://indicepa.gov.it/ipa-dati/api/3/action"
AMMINISTRAZIONI_DATASET_ID = "amministrazioni"
SERVIZI_DIGITALI_RESOURCE_ID = "7ecd6b8e-ede7-41c6-a16d-fe263ac6baf1"
COMUNI_CATEGORY = "Comuni e loro Consorzi e Associazioni"
ALBO_SERVICE_TYPE = (
    "Consultazione dei documenti relativi ad atti e provvedimenti "
    "dell'ente, comprende l'albo pretorio"
)
ALBO_URL_MARKERS = (
    "albo-pretorio",
    "albo_pretorio",
    "albopretorio",
    "/albo",
    "pretorio",
    "mc_p_ricerca",
    "openweb/albo",
)
MAPPING_METADATA_COLUMNS = (
    "codice_ipa",
    "codice_fiscale_ente",
    "ipa_data_aggiornamento",
    "ipa_servizi_match",
    "ipa_servizi_count",
    "url_istituzionale_fonte",
    "url_albo_pretorio_fonte",
)
SERVIZI_COLUMNS = (
    "codice_istat",
    "codice_ipa",
    "denominazione_ente",
    "codice_fiscale_ente",
    "id_servizio",
    "tipologia_servizio",
    "url_servizio",
    "data_aggiornamento",
    "candidato_albo",
    "esito_albo",
    "match_method",
)


@dataclass
class IndicepaUpdateResult:
    """Risultato completo di un aggiornamento, inclusi dati e tracciabilità."""

    mapping: pd.DataFrame
    servizi: pd.DataFrame
    report: dict[str, Any]


def _get_json(
    session: requests.Session,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    response = session.get(url, params=params, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    if not payload.get("success"):
        raise RuntimeError(
            f"Errore nella risposta CKAN: {payload.get('error', payload)}"
        )
    return payload["result"]


def scarica_servizi_digitali(
    session: requests.Session | None = None,
    *,
    resource_id: str = SERVIZI_DIGITALI_RESOURCE_ID,
    page_size: int = 1000,
    timeout: int = 60,
) -> list[dict[str, Any]]:
    """Scarica tutte le righe della risorsa CKAN tramite datastore_search."""
    if not 1 <= page_size <= 1000:
        raise ValueError("page_size deve essere compreso tra 1 e 1000")
    client = session or requests.Session()
    records: list[dict[str, Any]] = []
    offset = 0
    while True:
        result = _get_json(
            client,
            f"{CKAN_API_URL}/datastore_search",
            params={"resource_id": resource_id, "limit": page_size, "offset": offset},
            timeout=timeout,
        )
        batch = result.get("records", [])
        records.extend(batch)
        total = int(result.get("total", len(records)))
        if not batch or len(records) >= total:
            return records
        offset += len(batch)


def scarica_amministrazioni(
    session: requests.Session | None = None,
    *,
    dataset_id: str = AMMINISTRAZIONI_DATASET_ID,
    timeout: int = 60,
) -> tuple[list[dict[str, Any]], str]:
    """Scarica il TXT Amministrazioni individuando la risorsa dal catalogo CKAN."""
    client = session or requests.Session()
    package = _get_json(
        client,
        f"{CKAN_API_URL}/package_show",
        params={"id": dataset_id},
        timeout=timeout,
    )
    resource = next(
        (
            item
            for item in package.get("resources", [])
            if item.get("name") == "amministrazioni.txt"
        ),
        None,
    )
    if resource is None:
        raise RuntimeError(
            "Risorsa amministrazioni.txt non trovata nel dataset IndicePA"
        )
    response = client.get(resource["url"], timeout=timeout)
    response.raise_for_status()
    content = response.content.decode("utf-8-sig")
    records = list(csv.DictReader(io.StringIO(content), delimiter="\t"))
    return records, resource["id"]


def normalizza_nome_comune(value: Any) -> str:
    """Normalizza una denominazione per consentire solo match univoci."""
    normalized = unicodedata.normalize("NFKD", str(value or "").strip().lower())
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    normalized = re.sub(
        r"^(?:comune\s+(?:di|del|della|dei|degli)|citta\s+(?:di|del|della))\s+",
        "",
        normalized,
    )
    return re.sub(r"[^a-z0-9]+", " ", normalized).strip()


def codice_belfiore_da_ipa(value: Any) -> str:
    """Estrae il codice Belfiore dai formati IPA c_a508, C_A508 e ca508."""
    code = str(value or "").strip()
    if re.match(r"^[cC]_", code):
        return code[2:].upper()
    if re.match(r"^[cC][A-Za-z0-9]", code):
        return code[1:].upper()
    return ""


def normalizza_url(value: Any) -> str:
    """Normalizza schema e doppi prefissi senza cambiare path o query."""
    url = str(value or "").strip()
    if not url or url.lower() in {"null", "none", "nan"}:
        return ""
    while re.match(r"^https?://https?://", url, flags=re.IGNORECASE):
        url = url.split("://", 1)[1]
    scheme = re.match(r"^(https?)://(.*)$", url, flags=re.IGNORECASE)
    if scheme:
        url = f"{scheme.group(1).lower()}://{scheme.group(2)}"
    else:
        url = f"https://{url}"
    if re.search(r"\s", url):
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    return url


def _has_double_scheme(value: Any) -> bool:
    return bool(
        re.match(
            r"^https?://https?://",
            str(value or "").strip(),
            flags=re.IGNORECASE,
        )
    )


def is_candidato_albo(record: dict[str, Any]) -> bool:
    """Richiede sia la tipologia IPA sia un segnale esplicito di albo nell'URL."""
    if record.get("Tipologia_servizio") != ALBO_SERVICE_TYPE:
        return False
    url = normalizza_url(record.get("Url_servizio")).lower()
    return bool(url) and any(marker in url for marker in ALBO_URL_MARKERS)


def _build_match_index(
    df: pd.DataFrame,
) -> tuple[dict[str, list[Any]], dict[str, list[Any]]]:
    by_code: dict[str, list[Any]] = defaultdict(list)
    by_name: dict[str, list[Any]] = defaultdict(list)
    for index, row in df.iterrows():
        code = str(row.get("codice_belfiore") or "").strip().upper()
        name = normalizza_nome_comune(row.get("nome_comune"))
        if code:
            by_code[code].append(index)
        if name:
            by_name[name].append(index)
    return by_code, by_name


def _match_record(
    df: pd.DataFrame,
    by_code: dict[str, list[Any]],
    by_name: dict[str, list[Any]],
    *,
    code: Any,
    name: Any,
    province: Any = "",
) -> tuple[Any | None, str, str]:
    candidates = by_code.get(codice_belfiore_da_ipa(code), [])
    method = "codice_ipa"
    if len(candidates) != 1:
        candidates = by_name.get(normalizza_nome_comune(name), [])
        method = "nome_comune"
        province_normalized = str(province or "").strip().upper()
        if province_normalized and len(candidates) > 1:
            province_candidates = [
                index
                for index in candidates
                if str(df.at[index, "provincia"] or "").strip().upper()
                == province_normalized
            ]
            if len(province_candidates) == 1:
                candidates = province_candidates
                method = "nome_comune_provincia"
    if len(candidates) == 1:
        return candidates[0], method, "matched"
    if candidates:
        return None, method, "ambiguous"
    return None, method, "unmatched"


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _ripara_url_esistenti(df: pd.DataFrame) -> list[dict[str, str]]:
    updates: list[dict[str, str]] = []
    for column in ("url_istituzionale", "homepage_url", "url_albo_pretorio"):
        if column not in df.columns:
            continue
        for index in df.index:
            before = _clean(df.at[index, column])
            if not _has_double_scheme(before):
                continue
            after = normalizza_url(before)
            if not after or after == before:
                continue
            df.at[index, column] = after
            updates.append(
                {
                    "codice_istat": _clean(df.at[index, "codice_istat"]),
                    "nome_comune": _clean(df.at[index, "nome_comune"]),
                    "campo": column,
                    "prima": before,
                    "dopo": after,
                }
            )
    return updates


def _unique(values: list[str]) -> list[str]:
    return sorted({value for value in values if value})


def _source_name(record: dict[str, Any], dataset: str, resource_id: str) -> str:
    identifier = _clean(record.get("Id_servizio")) or _clean(
        record.get("Codice_IPA") or record.get("cod_amm")
    )
    return f"indicepa:{dataset}:{resource_id}:{identifier}"


def _latest_record(records: list[dict[str, Any]]) -> dict[str, Any]:
    return sorted(
        records,
        key=lambda record: (
            _clean(record.get("Data_aggiornamento")),
            _clean(record.get("Id_servizio")),
            _clean(record.get("cod_amm")),
        ),
        reverse=True,
    )[0]


def _update_report(
    report: dict[str, Any],
    df: pd.DataFrame,
    index: Any,
    *,
    field: str,
    before: str,
    after: str,
    record: dict[str, Any],
) -> None:
    report["aggiornamenti"].append(
        {
            "codice_istat": _clean(df.at[index, "codice_istat"]),
            "nome_comune": _clean(df.at[index, "nome_comune"]),
            "campo": field,
            "prima": before,
            "dopo": after,
            "codice_ipa": _clean(record.get("Codice_IPA") or record.get("cod_amm")),
            "id_servizio": _clean(record.get("Id_servizio")),
            "data_aggiornamento": _clean(record.get("Data_aggiornamento")),
        }
    )


def _new_section() -> dict[str, Any]:
    return {
        "record_letti": 0,
        "comuni_associati": 0,
        "url_inserite": 0,
        "url_aggiornate": 0,
        "provenienze_aggiunte": 0,
        "aggiornamenti": [],
        "conflitti": [],
        "non_associati": [],
    }


def _apply_amministrazioni(
    df: pd.DataFrame,
    records: list[dict[str, Any]],
    *,
    resource_id: str,
    overwrite: bool,
    report: dict[str, Any],
) -> None:
    by_code, by_name = _build_match_index(df)
    candidates: dict[Any, dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    associated: set[Any] = set()
    report["record_letti"] = len(records)

    for record in records:
        if record.get("tipologia_istat") != COMUNI_CATEGORY:
            continue
        url = normalizza_url(record.get("sito_istituzionale"))
        if not url:
            continue
        index, _, status = _match_record(
            df,
            by_code,
            by_name,
            code=record.get("cod_amm"),
            name=record.get("des_amm") or record.get("Comune"),
            province=record.get("Provincia"),
        )
        if index is None:
            report["non_associati"].append(
                {
                    "stato": status,
                    "codice_ipa": _clean(record.get("cod_amm")),
                    "denominazione": _clean(record.get("des_amm")),
                }
            )
            continue
        associated.add(index)
        candidates[index][url].append(record)

    for index, url_candidates in candidates.items():
        current = _clean(df.at[index, "url_istituzionale"])
        current_normalized = normalizza_url(current)
        source_column = "url_istituzionale_fonte"
        selected_url = ""
        selected_records: list[dict[str, Any]] = []

        if current_normalized and current_normalized in url_candidates:
            selected_url = current_normalized
            selected_records = url_candidates[current_normalized]
        elif len(url_candidates) == 1:
            selected_url, selected_records = next(iter(url_candidates.items()))
            if current and current_normalized != selected_url and not overwrite:
                report["conflitti"].append(
                    {
                        "codice_istat": _clean(df.at[index, "codice_istat"]),
                        "nome_comune": _clean(df.at[index, "nome_comune"]),
                        "campo": "url_istituzionale",
                        "valore_esistente": current,
                        "candidati": sorted(url_candidates),
                        "esito": "conservato_valore_esistente",
                    }
                )
                selected_url = ""
                selected_records = []
        else:
            report["conflitti"].append(
                {
                    "codice_istat": _clean(df.at[index, "codice_istat"]),
                    "nome_comune": _clean(df.at[index, "nome_comune"]),
                    "campo": "url_istituzionale",
                    "valore_esistente": current,
                    "candidati": sorted(url_candidates),
                    "esito": "scelta_automatica_non_consentita",
                }
            )

        if not selected_url:
            continue
        source_record = _latest_record(selected_records)
        source = _source_name(source_record, "amministrazioni", resource_id)
        if not current or (overwrite and current_normalized != selected_url):
            before = current
            df.at[index, "url_istituzionale"] = selected_url
            df.at[index, source_column] = source
            key = "url_inserite" if not before else "url_aggiornate"
            report[key] += 1
            _update_report(
                report,
                df,
                index,
                field="url_istituzionale",
                before=before,
                after=selected_url,
                record=source_record,
            )
        elif not _clean(df.at[index, source_column]):
            df.at[index, source_column] = source
            report["provenienze_aggiunte"] += 1

        if "homepage_url" in df.columns and not _clean(df.at[index, "homepage_url"]):
            df.at[index, "homepage_url"] = selected_url
            _update_report(
                report,
                df,
                index,
                field="homepage_url",
                before="",
                after=selected_url,
                record=source_record,
            )

    report["comuni_associati"] = len(associated)


def _apply_servizi_digitali(
    df: pd.DataFrame,
    records: list[dict[str, Any]],
    *,
    resource_id: str,
    overwrite: bool,
    report: dict[str, Any],
) -> list[dict[str, Any]]:
    by_code, by_name = _build_match_index(df)
    matched: dict[Any, list[tuple[dict[str, Any], str]]] = defaultdict(list)
    associated: set[Any] = set()
    report["record_letti"] = len(records)
    service_rows: list[dict[str, Any]] = []

    for record in records:
        if record.get("Nome_Categoria") != COMUNI_CATEGORY:
            continue
        report["record_comuni"] = report.get("record_comuni", 0) + 1
        index, method, status = _match_record(
            df,
            by_code,
            by_name,
            code=record.get("Codice_IPA"),
            name=record.get("Denominazione_ente"),
        )
        if index is None:
            report["non_associati"].append(
                {
                    "stato": status,
                    "codice_ipa": _clean(record.get("Codice_IPA")),
                    "denominazione": _clean(record.get("Denominazione_ente")),
                    "id_servizio": _clean(record.get("Id_servizio")),
                }
            )
            continue
        associated.add(index)
        matched[index].append((record, method))

    for index, entries in matched.items():
        matched_records = [record for record, _ in entries]
        methods = _unique([method for _, method in entries])
        dates = _unique(
            [
                _clean(record.get("Data_aggiornamento"))
                for record in matched_records
                if re.match(
                    r"^\d{4}-\d{2}-\d{2}$", _clean(record.get("Data_aggiornamento"))
                )
            ]
        )
        df.at[index, "codice_ipa"] = "|".join(
            _unique([_clean(record.get("Codice_IPA")) for record in matched_records])
        )
        df.at[index, "codice_fiscale_ente"] = "|".join(
            _unique(
                [
                    _clean(record.get("Codice_fiscale_ente"))
                    for record in matched_records
                ]
            )
        )
        df.at[index, "ipa_data_aggiornamento"] = max(dates) if dates else ""
        df.at[index, "ipa_servizi_match"] = "|".join(methods)
        df.at[index, "ipa_servizi_count"] = str(len(entries))

        url_candidates: dict[str, list[dict[str, Any]]] = defaultdict(list)
        service_row_start = len(service_rows)
        for record, method in entries:
            url = normalizza_url(record.get("Url_servizio"))
            candidate = is_candidato_albo(record)
            if candidate:
                url_candidates[url].append(record)
            service_rows.append(
                {
                    "codice_istat": _clean(df.at[index, "codice_istat"]),
                    "codice_ipa": _clean(record.get("Codice_IPA")),
                    "denominazione_ente": _clean(record.get("Denominazione_ente")),
                    "codice_fiscale_ente": _clean(record.get("Codice_fiscale_ente")),
                    "id_servizio": _clean(record.get("Id_servizio")),
                    "tipologia_servizio": _clean(record.get("Tipologia_servizio")),
                    "url_servizio": url,
                    "data_aggiornamento": _clean(record.get("Data_aggiornamento")),
                    "candidato_albo": candidate,
                    "esito_albo": "",
                    "match_method": method,
                }
            )

        current = _clean(df.at[index, "url_albo_pretorio"])
        current_normalized = normalizza_url(current)
        selected_url = ""
        selected_records: list[dict[str, Any]] = []
        if current_normalized and current_normalized in url_candidates:
            selected_url = current_normalized
            selected_records = url_candidates[current_normalized]
        elif len(url_candidates) == 1:
            candidate_url, candidate_records = next(iter(url_candidates.items()))
            if not current or overwrite:
                selected_url = candidate_url
                selected_records = candidate_records
            elif current_normalized != candidate_url:
                report["conflitti"].append(
                    {
                        "codice_istat": _clean(df.at[index, "codice_istat"]),
                        "nome_comune": _clean(df.at[index, "nome_comune"]),
                        "campo": "url_albo_pretorio",
                        "valore_esistente": current,
                        "candidati": sorted(url_candidates),
                        "esito": "conservato_valore_esistente",
                    }
                )
        elif len(url_candidates) > 1:
            report["conflitti"].append(
                {
                    "codice_istat": _clean(df.at[index, "codice_istat"]),
                    "nome_comune": _clean(df.at[index, "nome_comune"]),
                    "campo": "url_albo_pretorio",
                    "valore_esistente": current,
                    "candidati": sorted(url_candidates),
                    "esito": "scelta_automatica_non_consentita",
                }
            )

        if selected_url:
            source_record = _latest_record(selected_records)
            source = _source_name(source_record, "servizi-digitali", resource_id)
            if not current or (overwrite and current_normalized != selected_url):
                before = current
                df.at[index, "url_albo_pretorio"] = selected_url
                df.at[index, "url_albo_pretorio_fonte"] = source
                key = "url_inserite" if not before else "url_aggiornate"
                report[key] += 1
                _update_report(
                    report,
                    df,
                    index,
                    field="url_albo_pretorio",
                    before=before,
                    after=selected_url,
                    record=source_record,
                )
            elif not _clean(df.at[index, "url_albo_pretorio_fonte"]):
                df.at[index, "url_albo_pretorio_fonte"] = source
                report["provenienze_aggiunte"] += 1

        for row in service_rows[service_row_start:]:
            if not row["candidato_albo"]:
                continue
            if selected_url and row["url_servizio"] == selected_url:
                row["esito_albo"] = "selezionato"
            elif len(url_candidates) > 1:
                row["esito_albo"] = "conflitto"
            elif current and not selected_url:
                row["esito_albo"] = "non_usato_url_esistente"

    report["comuni_associati"] = len(associated)
    report["record_per_metodo"] = {
        method: sum(
            1
            for entries in matched.values()
            for _, entry_method in entries
            if entry_method == method
        )
        for method in sorted(
            {method for entries in matched.values() for _, method in entries}
        )
    }
    return service_rows


def aggiorna_mappatura_da_indicepa(
    df: pd.DataFrame,
    amministrazioni_records: list[dict[str, Any]],
    servizi_records: list[dict[str, Any]],
    *,
    amministrazioni_resource_id: str = "",
    servizi_resource_id: str = SERVIZI_DIGITALI_RESOURCE_ID,
    overwrite_istituzionali: bool = False,
    overwrite_albo: bool = False,
) -> IndicepaUpdateResult:
    """Applica due snapshot IPA senza cancellare valori manuali non esplicitamente sovrascritti."""
    mapping = df.copy(deep=True).reset_index(drop=True)
    for column in MAPPING_METADATA_COLUMNS:
        if column not in mapping.columns:
            mapping[column] = ""
    normalized_urls = _ripara_url_esistenti(mapping)
    report = {
        "normalizzazione_url": normalized_urls,
        "amministrazioni": _new_section(),
        "servizi_digitali": _new_section(),
    }
    _apply_amministrazioni(
        mapping,
        amministrazioni_records,
        resource_id=amministrazioni_resource_id,
        overwrite=overwrite_istituzionali,
        report=report["amministrazioni"],
    )
    service_rows = _apply_servizi_digitali(
        mapping,
        servizi_records,
        resource_id=servizi_resource_id,
        overwrite=overwrite_albo,
        report=report["servizi_digitali"],
    )
    services = pd.DataFrame(service_rows, columns=SERVIZI_COLUMNS)
    return IndicepaUpdateResult(mapping=mapping, servizi=services, report=report)
