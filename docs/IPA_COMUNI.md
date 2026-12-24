# Aggiornamento della mappatura comuni da IndicePA

La procedura `scripts/update_comuni_from_indicepa.py` aggiorna in modo riproducibile le URL e i metadati dei comuni usando due dataset distinti di [IndicePA](https://indicepa.gov.it/ipa-dati).

## Fonti e ruolo dei dati

| Dataset | Accesso | Utilizzo |
| --- | --- | --- |
| `amministrazioni` | Risorsa TXT individuata tramite `package_show` | Campo `sito_istituzionale` per `url_istituzionale` e, se presente, `homepage_url` |
| `servizi-digitali` | CKAN Data API `datastore_search`, risorsa `7ecd6b8e-ede7-41c6-a16d-fe263ac6baf1` | Metadati dell'ente, servizi e candidati per `url_albo_pretorio` |

`Url_servizio` non viene mai usata automaticamente come homepage: può puntare a un servizio specifico, per esempio al SUAP. Per l'albo sono accettati solo record della tipologia che comprende esplicitamente l'albo pretorio e URL con segnali come `albo-pretorio`, `albo_pretorio`, `mc_p_ricerca` o `openweb/albo`.

Gli URL importati sono quelli dichiarati da IPA: la procedura non effettua probing HTTP e non garantisce che siano ancora raggiungibili. La validazione operativa resta affidata al portale di discovery e allo scraping.

## Aggiornamento ricorrente

Dalla radice del repository, con le dipendenze del progetto installate:

```bash
PYTHONPATH=src python scripts/update_comuni_from_indicepa.py --dry-run > /tmp/indicepa-dry-run.json
PYTHONPATH=src python scripts/update_comuni_from_indicepa.py
```

Il dry-run scarica le fonti, elabora i CSV e stampa il report completo senza scrivere file. Controllare in particolare `conflitti`, `non_associati` e `normalizzazione_url` prima dell'esecuzione reale.

Senza ulteriori opzioni il comando:

- aggiorna sul posto le mappature principali esistenti: `mappatura_comuni_integrata.csv` e, se presente, `mappatura_comuni_finale.csv`, senza ricreare file eliminati;
- conserva il fine riga del CSV esistente;
- scrive `mappatura_comuni_servizi_digitali.csv`;
- scrive `report/indicepa_update_report.json`;
- scarica una sola volta le fonti e riutilizza lo stesso snapshot per tutti i CSV.

Per aggiornare un solo file:

```bash
PYTHONPATH=src python scripts/update_comuni_from_indicepa.py \
  --mapping mappatura_comuni_integrata.csv \
  --report report/indicepa_update_report.json \
  --servizi-output mappatura_comuni_servizi_digitali.csv
```

I CSV principali presenti e il report vanno revisionati e committati insieme: il report conserva data di esecuzione, ID delle risorse, metodo di match, valori precedenti e nuovi, ID del servizio e data IPA di ogni modifica. L'export completo `mappatura_comuni_servizi_digitali.csv` è un artefatto locale di audit, rigenerabile a ogni esecuzione, e non deve essere versionato.

## Comportamento prudente

- Di default vengono riempiti solo i campi vuoti.
- Un URL manuale diverso da quello IPA viene conservato e segnalato come `conservato_valore_esistente`.
- Se esistono più candidati diversi e nessuno coincide con il valore attuale, il comando non sceglie automaticamente: registra `scelta_automatica_non_consentita`.
- `--overwrite-istituzionali` e `--overwrite-albo` abilitano separatamente la sovrascrittura; vanno usati solo dopo aver revisionato il dry-run.
- I doppi prefissi eventualmente presenti, come `https://HTTPS://...`, vengono corretti e registrati in `normalizzazione_url`.
- Una seconda esecuzione immediatamente successiva non deve inserire nuovamente le stesse URL.

## Match con l'anagrafica

Il match principale usa `Codice_IPA`/`cod_amm` convertito in codice Belfiore. Sono gestiti i formati `c_a508`, `C_A508` e `ca508`.

Se il codice non basta, si usa la denominazione normalizzata solo quando individua un solo comune. Per Amministrazioni, che include la provincia, un eventuale fallback `nome + provincia` deve essere anch'esso univoco. I record non associati o ambigui restano nel report invece di essere assegnati forzatamente.

## Campi IPA utili

| Campo IPA | Dove viene conservato | Perché è utile |
| --- | --- | --- |
| `Codice_IPA` / `cod_amm` | `codice_ipa`, report e fonte URL | Chiave di match e tracciabilità; gestisce anche codici non coincidenti con il Belfiore |
| `Codice_fiscale_ente` / `cf` | `codice_fiscale_ente` e export servizi | Identificazione e controllo dell'ente; non è il codice fiscale di una persona |
| `Denominazione_ente` / `des_amm` | Export servizi e report | Fallback del match e verifica delle denominazioni |
| `Nome_Categoria` / `tipologia_istat` | Filtro di importazione | Limita l'elaborazione alla categoria `Comuni e loro Consorzi e Associazioni` |
| `Id_servizio` | Export servizi, report e `url_albo_pretorio_fonte` | Distingue i servizi dello stesso comune e rende verificabile la fonte dell'URL |
| `Tipologia_servizio` | Export servizi | Classifica il servizio e abilita il candidato albo solo per la tipologia pertinente |
| `Url_servizio` | Export servizi e, solo se idoneo, `url_albo_pretorio` | Fornisce il collegamento al servizio digitale |
| `Data_aggiornamento` | `ipa_data_aggiornamento`, export e report | Indica la freschezza del dato IPA; nel CSV principale è la data più recente tra i servizi associati |
| `Descrizione_servizio` | Non esportata di default | Può aiutare una classificazione manuale, ma contiene spesso nominativi e ruoli di responsabili: non è necessaria per l'aggiornamento automatico |

Nel CSV principale sono inoltre disponibili `ipa_servizi_match`, `ipa_servizi_count`, `url_istituzionale_fonte` e `url_albo_pretorio_fonte`. Nel file dei servizi, `candidato_albo` ed `esito_albo` distinguono i record usati, quelli in conflitto e quelli non utilizzati perché esisteva già un URL diverso.

## Verifica

```bash
PYTHONPATH=src python -m pytest tests/test_indicepa.py -q
```

I test usano risposte HTTP simulate e non richiedono accesso di rete. Coprono paginazione CKAN, formati del codice IPA, match ambigui, conflitti, sovrascrittura esplicita, provenance, riparazione dei doppi schema ed esclusione delle descrizioni potenzialmente contenenti dati personali.
