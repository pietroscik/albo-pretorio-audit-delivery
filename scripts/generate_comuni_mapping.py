#!/usr/bin/env python3
"""Genera la mappatura dei comuni italiani con URL e adapter di scraping."""

from delibere_comunali.utils.adapter_detector import batch_identify_adapters
from delibere_comunali.utils.comuni_anagrafica import (
    aggiorna_mappatura_con_indicepa,
    genera_mappatura_comuni,
)


def main() -> None:
    """Genera la mappatura da ISTAT, la integra con IPA e rileva gli adapter."""
    print("=== Generazione Mappatura Comuni Italiani ===")
    print("\n1. Generazione mappatura base da ISTAT...")
    df_comuni = genera_mappatura_comuni("mappatura_comuni_template.csv")

    if df_comuni is None or df_comuni.empty:
        print(
            "Errore: impossibile generare la mappatura base. "
            "Controllare la connessione e la disponibilità delle fonti ISTAT."
        )
        return

    print(f"   -> {len(df_comuni)} comuni nella mappatura base")
    print("\n2. Aggiornamento con dati IndicePA (API CKAN)...")
    df_aggiornato = aggiorna_mappatura_con_indicepa(df_comuni)
    df_aggiornato.to_csv(
        "mappatura_comuni_aggiornata.csv", index=False, encoding="utf-8"
    )
    print(f"   -> Mappatura aggiornata salvata: {len(df_aggiornato)} comuni")

    print("\n3. Esempio di rilevamento automatico degli adapter...")
    comuni_test = df_aggiornato[
        (df_aggiornato["url_istituzionale"] != "")
        | (df_aggiornato["url_albo_pretorio"] != "")
    ].head(10)

    if not comuni_test.empty:
        adapters_rilevati = batch_identify_adapters(comuni_test)
        print("   Adapter rilevati per alcuni comuni di esempio:")
        for adapter_info in adapters_rilevati[:5]:
            print(
                f"   - {adapter_info['nome_comune']}: "
                f"{adapter_info['adapter_principale']} "
                f"(conf: {adapter_info['confidenza']:.1f})"
            )

        for idx in comuni_test.index:
            comune_nome = df_aggiornato.at[idx, "nome_comune"]
            adapter_info = next(
                (
                    info
                    for info in adapters_rilevati
                    if info["nome_comune"] == comune_nome
                ),
                None,
            )
            if adapter_info:
                df_aggiornato.at[idx, "scraper_adapter"] = adapter_info[
                    "adapter_principale"
                ]

    df_aggiornato.to_csv("mappatura_comuni_finale.csv", index=False, encoding="utf-8")
    print("\n4. Mappatura finale salvata in: mappatura_comuni_finale.csv")
    print(f"   Totale comuni: {len(df_aggiornato)}")
    print(
        "   Comuni con adapter identificato: "
        f"{(df_aggiornato['scraper_adapter'] != 'unknown').sum()}"
    )
    print("\n=== Mappatura Comuni Italiani Generata con Successo ===")
    print("\nFile generati:")
    print("- mappatura_comuni_template.csv: Template base con dati ISTAT")
    print("- mappatura_comuni_aggiornata.csv: Versione con dati aggiunti da IndicePA")
    print("- mappatura_comuni_finale.csv: Versione completa con adapter identificati")


if __name__ == "__main__":
    main()
