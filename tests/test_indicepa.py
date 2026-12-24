from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import delibere_comunali.utils.indicepa as indicepa
from delibere_comunali.utils.comuni_anagrafica import aggiorna_mappatura_con_indicepa
from delibere_comunali.utils.indicepa import (
    ALBO_SERVICE_TYPE,
    COMUNI_CATEGORY,
    IndicepaUpdateResult,
    aggiorna_mappatura_da_indicepa,
    codice_belfiore_da_ipa,
    normalizza_nome_comune,
    normalizza_url,
    scarica_amministrazioni,
    scarica_servizi_digitali,
)
from scripts.update_comuni_from_indicepa import _default_mapping_paths, _write_outputs


def make_mapping() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "codice_istat": "064008",
                "nome_comune": "Avella",
                "provincia": "AV",
                "regione": "Campania",
                "codice_belfiore": "A508",
                "url_istituzionale": "",
                "url_albo_pretorio": "",
                "scraper_adapter": "unknown",
                "is_active": "True",
                "homepage_url": "",
            },
            {
                "codice_istat": "064019",
                "nome_comune": "Baiano",
                "provincia": "AV",
                "regione": "Campania",
                "codice_belfiore": "B123",
                "url_istituzionale": "",
                "url_albo_pretorio": "",
                "scraper_adapter": "unknown",
                "is_active": "True",
                "homepage_url": "",
            },
        ],
        dtype=str,
    )


def make_admin_record(**overrides: Any) -> dict[str, Any]:
    record = {
        "cod_amm": "c_a508",
        "des_amm": "Comune di Avella",
        "Comune": "Avella",
        "Provincia": "AV",
        "tipologia_istat": COMUNI_CATEGORY,
        "sito_istituzionale": "www.comune.avella.av.it",
        "cf": "00248800641",
    }
    record.update(overrides)
    return record


def make_service_record(**overrides: Any) -> dict[str, Any]:
    record = {
        "Codice_IPA": "c_a508",
        "Denominazione_ente": "Comune di Avella",
        "Codice_fiscale_ente": "00248800641",
        "Nome_Categoria": COMUNI_CATEGORY,
        "Id_servizio": "22304",
        "Tipologia_servizio": ALBO_SERVICE_TYPE,
        "Descrizione_servizio": "MARIO ROSSI-RESPONSABILE",
        "Url_servizio": (
            "https://servizi.comune.avella.av.it/openweb/albo/" "albo_pretorio_full.php"
        ),
        "Data_aggiornamento": "2022-11-30",
    }
    record.update(overrides)
    return record


class FakeResponse:
    def __init__(
        self,
        payload: dict[str, Any] | None = None,
        content: bytes = b"",
    ) -> None:
        self.payload = payload or {}
        self.content = content

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self.payload


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        timeout: int = 60,
    ) -> FakeResponse:
        self.calls.append({"url": url, "params": params, "timeout": timeout})
        return self.responses.pop(0)


def test_normalizes_ipa_codes_and_comune_names() -> None:
    assert codice_belfiore_da_ipa("c_a508") == "A508"
    assert codice_belfiore_da_ipa("C_A508") == "A508"
    assert codice_belfiore_da_ipa("ca508") == "A508"
    assert normalizza_nome_comune("Comune di Bascapè") == "bascape"
    assert normalizza_nome_comune("Città di Roma") == "roma"


def test_double_scheme_is_repaired_and_tracked() -> None:
    mapping = make_mapping()
    malformed = "https://HTTPS://WWW.COMUNE.AVELLA.AV.IT"
    mapping.at[0, "url_istituzionale"] = malformed
    mapping.at[0, "homepage_url"] = malformed
    record = make_admin_record(sito_istituzionale="HTTPS://WWW.COMUNE.AVELLA.AV.IT")

    result = aggiorna_mappatura_da_indicepa(mapping, [record], [])

    assert normalizza_url(malformed) == "https://WWW.COMUNE.AVELLA.AV.IT"
    assert result.mapping.iloc[0]["url_istituzionale"] == (
        "https://WWW.COMUNE.AVELLA.AV.IT"
    )
    assert result.mapping.iloc[0]["homepage_url"] == ("https://WWW.COMUNE.AVELLA.AV.IT")
    assert len(result.report["normalizzazione_url"]) == 2
    assert result.report["amministrazioni"]["conflitti"] == []


def test_amministrazione_updates_homepage_and_provenance() -> None:
    result = aggiorna_mappatura_da_indicepa(
        make_mapping(),
        [make_admin_record()],
        [],
        amministrazioni_resource_id="amm-resource",
    )

    row = result.mapping.iloc[0]
    assert row["url_istituzionale"] == "https://www.comune.avella.av.it"
    assert row["homepage_url"] == "https://www.comune.avella.av.it"
    assert row["url_istituzionale_fonte"] == (
        "indicepa:amministrazioni:amm-resource:c_a508"
    )
    assert result.report["amministrazioni"]["url_inserite"] == 1
    assert result.report["amministrazioni"]["aggiornamenti"][0]["codice_ipa"] == (
        "c_a508"
    )


def test_admin_fallback_does_not_match_union_with_same_seat() -> None:
    union = make_admin_record(
        cod_amm="ucap",
        des_amm="Unione di Comuni Montani Appennino Pistoiese",
        Comune="Avella",
        sito_istituzionale="https://ucap.it/it-it/home",
    )

    result = aggiorna_mappatura_da_indicepa(
        make_mapping(),
        [make_admin_record(), union],
        [],
    )

    assert result.mapping.iloc[0]["url_istituzionale"] == (
        "https://www.comune.avella.av.it"
    )
    assert result.report["amministrazioni"]["conflitti"] == []
    assert any(
        record["codice_ipa"] == "ucap"
        for record in result.report["amministrazioni"]["non_associati"]
    )


def test_servizi_update_albo_metadata_and_exclude_description() -> None:
    result = aggiorna_mappatura_da_indicepa(
        make_mapping(),
        [],
        [make_service_record()],
        servizi_resource_id="servizi-resource",
    )

    row = result.mapping.iloc[0]
    assert row["url_albo_pretorio"].endswith("albo_pretorio_full.php")
    assert row["url_albo_pretorio_fonte"] == (
        "indicepa:servizi-digitali:servizi-resource:22304"
    )
    assert row["codice_ipa"] == "c_a508"
    assert row["codice_fiscale_ente"] == "00248800641"
    assert row["ipa_data_aggiornamento"] == "2022-11-30"
    assert row["ipa_servizi_match"] == "codice_ipa"
    assert row["ipa_servizi_count"] == "1"
    assert "Descrizione_servizio" not in result.servizi.columns
    assert "MARIO ROSSI" not in result.servizi.to_csv(index=False)
    assert bool(result.servizi.iloc[0]["candidato_albo"])
    assert result.servizi.iloc[0]["esito_albo"] == "selezionato"
    update = result.report["servizi_digitali"]["aggiornamenti"][0]
    assert update["id_servizio"] == "22304"
    assert update["data_aggiornamento"] == "2022-11-30"


def test_generic_service_url_is_not_used_as_albo_or_homepage() -> None:
    record = make_service_record(Url_servizio="https://www.comune.avella.av.it")
    result = aggiorna_mappatura_da_indicepa(make_mapping(), [], [record])

    assert result.mapping.iloc[0]["url_albo_pretorio"] == ""
    assert result.mapping.iloc[0]["url_istituzionale"] == ""
    assert not bool(result.servizi.iloc[0]["candidato_albo"])


def test_conflicting_albo_urls_are_not_selected() -> None:
    records = [
        make_service_record(),
        make_service_record(
            Id_servizio="22305",
            Url_servizio="https://www.comune.avella.av.it/albo-pretorio/",
        ),
    ]
    result = aggiorna_mappatura_da_indicepa(make_mapping(), [], records)

    assert result.mapping.iloc[0]["url_albo_pretorio"] == ""
    assert len(result.report["servizi_digitali"]["conflitti"]) == 1
    assert set(result.servizi["esito_albo"]) == {"conflitto"}


def test_existing_albo_url_is_preserved_and_provenance_is_backfilled() -> None:
    mapping = make_mapping()
    url = make_service_record()["Url_servizio"]
    mapping.at[0, "url_albo_pretorio"] = url

    result = aggiorna_mappatura_da_indicepa(
        mapping,
        [],
        [make_service_record()],
        servizi_resource_id="servizi-resource",
    )

    assert result.mapping.iloc[0]["url_albo_pretorio"] == url
    assert result.mapping.iloc[0]["url_albo_pretorio_fonte"].endswith(":22304")
    assert result.report["servizi_digitali"]["url_inserite"] == 0
    assert result.report["servizi_digitali"]["provenienze_aggiunte"] == 1


def test_different_manual_albo_url_is_not_overwritten_by_default() -> None:
    mapping = make_mapping()
    mapping.at[0, "url_albo_pretorio"] = "https://manual.example.it/albo"

    result = aggiorna_mappatura_da_indicepa(
        mapping,
        [],
        [make_service_record()],
    )

    assert result.mapping.iloc[0]["url_albo_pretorio"] == (
        "https://manual.example.it/albo"
    )
    assert result.report["servizi_digitali"]["conflitti"][0]["esito"] == (
        "conservato_valore_esistente"
    )
    assert result.servizi.iloc[0]["esito_albo"] == "non_usato_url_esistente"


def test_overwrite_flags_are_independent() -> None:
    mapping = make_mapping()
    mapping.at[0, "url_istituzionale"] = "https://old.example.it"
    mapping.at[0, "url_albo_pretorio"] = "https://old.example.it/albo"

    result = aggiorna_mappatura_da_indicepa(
        mapping,
        [make_admin_record()],
        [make_service_record()],
        overwrite_istituzionali=True,
        overwrite_albo=False,
    )

    assert result.mapping.iloc[0]["url_istituzionale"] == (
        "https://www.comune.avella.av.it"
    )
    assert result.mapping.iloc[0]["url_albo_pretorio"] == (
        "https://old.example.it/albo"
    )


def test_name_fallback_is_used_only_when_unambiguous() -> None:
    record = make_service_record(
        Codice_IPA="c_kz5n",
        Denominazione_ente="Comune di Avella",
    )
    result = aggiorna_mappatura_da_indicepa(make_mapping(), [], [record])
    assert result.mapping.iloc[0]["ipa_servizi_match"] == "nome_comune"

    duplicated = pd.concat(
        [
            make_mapping().iloc[[0]],
            make_mapping()
            .iloc[[0]]
            .assign(
                codice_istat="999999",
                codice_belfiore="Z999",
            ),
        ],
        ignore_index=True,
    )
    ambiguous = aggiorna_mappatura_da_indicepa(duplicated, [], [record])
    assert ambiguous.report["servizi_digitali"]["comuni_associati"] == 0
    assert ambiguous.report["servizi_digitali"]["non_associati"][0]["stato"] == (
        "ambiguous"
    )


def test_ckan_pagination_reads_all_records() -> None:
    session = FakeSession(
        [
            FakeResponse(
                {
                    "success": True,
                    "result": {
                        "records": [{"_id": 1}, {"_id": 2}],
                        "total": 3,
                    },
                }
            ),
            FakeResponse(
                {
                    "success": True,
                    "result": {"records": [{"_id": 3}], "total": 3},
                }
            ),
        ]
    )

    records = scarica_servizi_digitali(session, page_size=2)

    assert [record["_id"] for record in records] == [1, 2, 3]
    assert [call["params"]["offset"] for call in session.calls] == [0, 2]
    with pytest.raises(ValueError):
        scarica_servizi_digitali(session, page_size=1001)


def test_amministrazione_resource_is_discovered_from_catalog() -> None:
    content = (
        "cod_amm\tdes_amm\tComune\tProvincia\ttipologia_istat\tsito_istituzionale\n"
        "c_a508\tComune di Avella\tAvella\tAV\t"
        f"{COMUNI_CATEGORY}\twww.comune.avella.av.it\n"
    ).encode()
    session = FakeSession(
        [
            FakeResponse(
                {
                    "success": True,
                    "result": {
                        "resources": [
                            {
                                "name": "amministrazioni.txt",
                                "id": "amm-resource",
                                "url": "https://example.it/amministrazioni.txt",
                            }
                        ]
                    },
                }
            ),
            FakeResponse(content=content),
        ]
    )

    records, resource_id = scarica_amministrazioni(session)

    assert resource_id == "amm-resource"
    assert records[0]["cod_amm"] == "c_a508"
    assert session.calls[1]["url"] == "https://example.it/amministrazioni.txt"


def test_existing_repository_wrapper_uses_real_indicepa(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        indicepa,
        "scarica_amministrazioni",
        lambda session: ([make_admin_record()], "amm-resource"),
    )
    monkeypatch.setattr(
        indicepa,
        "scarica_servizi_digitali",
        lambda session: [make_service_record()],
    )

    result = aggiorna_mappatura_con_indicepa(make_mapping(), session=object())

    assert result.iloc[0]["url_istituzionale"] == "https://www.comune.avella.av.it"
    assert result.iloc[0]["url_albo_pretorio"].endswith("albo_pretorio_full.php")


def test_default_mappings_skip_intentionally_deleted_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    integrated = Path("mappatura_comuni_integrata.csv")
    integrated.write_text("codice_istat\n064008\n", encoding="utf-8")

    assert _default_mapping_paths() == [integrated]


def test_write_outputs_preserves_existing_crlf(tmp_path: Path) -> None:
    mapping_path = tmp_path / "mappatura_comuni_integrata.csv"
    mapping_path.write_bytes(b"codice_istat,nome_comune\r\n064008,Avella\r\n")
    result = IndicepaUpdateResult(
        mapping=pd.DataFrame([{"codice_istat": "064008", "nome_comune": "Avella"}]),
        servizi=pd.DataFrame(),
        report={},
    )

    _write_outputs(result, mapping_path, None)

    content = mapping_path.read_bytes()
    assert content.count(b"\n") == content.count(b"\r\n")
    assert content.startswith(b"codice_istat,nome_comune\r\n")
