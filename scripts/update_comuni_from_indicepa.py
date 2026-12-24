#!/usr/bin/env python3
"""Aggiorna la mappatura dei comuni dai dataset IndicePA con report di provenance."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests

from delibere_comunali.utils.indicepa import (
    AMMINISTRAZIONI_DATASET_ID,
    CKAN_API_URL,
    SERVIZI_DIGITALI_RESOURCE_ID,
    IndicepaUpdateResult,
    aggiorna_mappatura_da_indicepa,
    scarica_amministrazioni,
    scarica_servizi_digitali,
)

DEFAULT_MAPPINGS = (
    Path("mappatura_comuni_finale.csv"),
    Path("mappatura_comuni_integrata.csv"),
)
DEFAULT_REPORT = Path("report/indicepa_update_report.json")
DEFAULT_SERVIZI_OUTPUT = Path("mappatura_comuni_servizi_digitali.csv")


def _default_mapping_paths() -> list[Path]:
    return [path for path in DEFAULT_MAPPINGS if path.is_file()]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Definisce gli argomenti del comando di aggiornamento incrementale."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mapping",
        action="append",
        type=Path,
        help="CSV da aggiornare; ripetibile. Default: mappature principali esistenti.",
    )
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--servizi-output", type=Path, default=DEFAULT_SERVIZI_OUTPUT)
    parser.add_argument("--page-size", type=int, default=1000)
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--overwrite-istituzionali", action="store_true")
    parser.add_argument("--overwrite-albo", action="store_true")
    return parser.parse_args(argv)


def _write_outputs(
    result: IndicepaUpdateResult,
    mapping_path: Path,
    servizi_output: Path | None,
) -> None:
    with mapping_path.open("rb") as mapping_file:
        prefix = mapping_file.read(8192)
    lineterminator = "\r\n" if b"\r\n" in prefix else "\n"
    result.mapping.to_csv(
        mapping_path,
        index=False,
        encoding="utf-8",
        lineterminator=lineterminator,
    )
    if servizi_output is not None:
        servizi_output.parent.mkdir(parents=True, exist_ok=True)
        result.servizi.to_csv(servizi_output, index=False, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    """Scarica una sola volta le fonti e aggiorna uno o più CSV."""
    args = parse_args(argv)
    mapping_paths = args.mapping or _default_mapping_paths()
    if not mapping_paths:
        raise FileNotFoundError("Nessun CSV di mappatura principale trovato")
    with requests.Session() as session:
        amministrazioni, amministrazioni_resource_id = scarica_amministrazioni(
            session,
            timeout=args.timeout,
        )
        servizi = scarica_servizi_digitali(
            session,
            page_size=args.page_size,
            timeout=args.timeout,
        )

    results: list[tuple[Path, IndicepaUpdateResult]] = []
    for mapping_path in mapping_paths:
        mapping = pd.read_csv(mapping_path, dtype=str, keep_default_na=False)
        result = aggiorna_mappatura_da_indicepa(
            mapping,
            amministrazioni,
            servizi,
            amministrazioni_resource_id=amministrazioni_resource_id,
            overwrite_istituzionali=args.overwrite_istituzionali,
            overwrite_albo=args.overwrite_albo,
        )
        results.append((mapping_path, result))

    integrated_index = next(
        (
            index
            for index, (path, _) in enumerate(results)
            if path.name == "mappatura_comuni_integrata.csv"
        ),
        0,
    )
    report = {
        "generato_il": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "fonti": {
            "amministrazioni": {
                "dataset_id": AMMINISTRAZIONI_DATASET_ID,
                "resource_id": amministrazioni_resource_id,
                "record_letti": len(amministrazioni),
            },
            "servizi_digitali": {
                "dataset_id": "servizi-digitali",
                "resource_id": SERVIZI_DIGITALI_RESOURCE_ID,
                "endpoint": f"{CKAN_API_URL}/datastore_search",
                "record_letti": len(servizi),
            },
        },
        "opzioni": {
            "overwrite_istituzionali": args.overwrite_istituzionali,
            "overwrite_albo": args.overwrite_albo,
            "dry_run": args.dry_run,
        },
        "file": [
            {"path": str(path), "risultato": result.report} for path, result in results
        ],
    }

    if not args.dry_run:
        for index, (mapping_path, result) in enumerate(results):
            servizi_output = args.servizi_output if index == integrated_index else None
            _write_outputs(result, mapping_path, servizi_output)
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    summary = {
        "dry_run": args.dry_run,
        "file": [
            {
                "path": str(path),
                "url_normalizzati": len(result.report["normalizzazione_url"]),
                "amministrazioni": {
                    key: value
                    for key, value in result.report["amministrazioni"].items()
                    if isinstance(value, int)
                },
                "servizi_digitali": {
                    key: value
                    for key, value in result.report["servizi_digitali"].items()
                    if isinstance(value, int)
                },
            }
            for path, result in results
        ],
    }
    output = report if args.dry_run else summary
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
