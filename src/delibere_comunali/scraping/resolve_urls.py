"""
Resolver per gli URL degli Albi Pretori dei Comuni Italiani.

Input:
    data/mappatura_comuni_integrata.csv (o un file di input specificato)

Output:
    data/mappatura_comuni_integrata.csv (arricchito con albo_url, gestore, etc.)
"""

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import quote_plus, urljoin, urlparse

import pandas as pd
import requests
from bs4 import BeautifulSoup
from url_patterns import ALBO_PATTERNS, GESTORI_KEYWORDS

TIMEOUT = 15
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


def normalize_url(url):
    """Normalizza un URL assicurandosi che abbia uno schema e non abbia uno slash finale."""
    if not isinstance(url, str) or not url.strip():
        return None
    url = url.strip()
    if not url.startswith("http"):
        url = "https://" + url
    return url.rstrip("/")


def detect_manager(html: str) -> tuple[str | None, float]:
    """Rileva il gestore della piattaforma analizzando il contenuto HTML."""
    if not html:
        return "unknown", 0.0

    html_lower = html.lower()
    scores = {}

    for manager, keywords in GESTORI_KEYWORDS.items():
        score = sum(1 for keyword in keywords if keyword in html_lower)
        scores[manager] = score

    if not scores:
        return "unknown", 0.0

    best_manager = max(scores, key=scores.get)
    best_score = scores[best_manager]

    if best_score == 0:
        return "unknown", 0.0

    # Normalizza il punteggio in una confidence (euristica)
    confidence = min(
        1.0, best_score / 3.0
    )  # Assume che 3+ occorrenze siano alta confidenza
    return best_manager, confidence


def inspect_candidate_page(page_url: str, page_html: str) -> str | None:
    """
    Ispeziona una pagina candidata per trovare l'URL finale dell'albo.
    Cerca link o iframe che puntano a portali noti (es. Halley).
    """
    soup = BeautifulSoup(page_html, "html.parser")

    # Pattern per portali noti (più specifico per Halley)
    portal_patterns = re.compile(
        r"halleyweb\.com|/mc/mc_p_ricerca\.php|/openweb/albo|servizi\.comune\."
    )

    # 1. Cerca link espliciti
    link = soup.find("a", href=portal_patterns)
    if link and link.get("href"):
        final_url = urljoin(page_url, link["href"])
        print(f"  [INFO] Trovato link a portale specifico: {final_url}")
        return final_url

    # 2. Cerca iframe
    iframe = soup.find("iframe", src=portal_patterns)
    if iframe and iframe.get("src"):
        final_url = urljoin(page_url, iframe["src"])
        print(f"  [INFO] Trovato iframe con portale specifico: {final_url}")
        return final_url

    # 3. Se non trova link/iframe, la pagina stessa potrebbe essere quella giusta
    text_lower = page_html.lower()
    if "albo" in text_lower or "pubblicazion" in text_lower:
        print(f"  [OK] Pagina candidata confermata come albo: {page_url}")
        return page_url

    return None


def search_albo_url(base_url: str) -> str | None:
    """Cerca l'URL dell'albo pretorio provando diversi pattern comuni."""
    headers = {"User-Agent": USER_AGENT}
    for pattern in ALBO_PATTERNS:
        url_to_try = urljoin(base_url + "/", pattern.lstrip("/"))
        try:
            r = requests.get(
                url_to_try, timeout=TIMEOUT, allow_redirects=True, headers=headers
            )
            if r.status_code < 400:
                # La pagina esiste. Ispezionala per trovare l'URL finale.
                final_url = inspect_candidate_page(r.url, r.text)
                if final_url:
                    return final_url
        except requests.RequestException:
            continue
    return None


def search_internet_for_albo(comune_name: str, base_url: str) -> str | None:
    """
    Cerca su Google l'URL dell'albo pretorio se i pattern falliscono.
    """
    try:
        query = f'albo pretorio online comune di "{comune_name}"'
        search_url = f"https://www.google.com/search?q={quote_plus(query)}"

        headers = {"User-Agent": USER_AGENT}

        response = requests.get(search_url, headers=headers, timeout=TIMEOUT)
        response.raise_for_status()

        soup = BeautifulSoup(response.text, "html.parser")

        # I selettori di Google possono cambiare, questo è un tentativo basato sulla struttura attuale
        for link in soup.select("div.yuRUbf > a, div.g > div > div > a"):
            href = link.get("href")
            if href and href.startswith("http"):
                # Diamo priorità ai link che appartengono al dominio del comune
                domain = urlparse(base_url).netloc
                if domain in href:
                    print(f"  [OK] Trovato potenziale Albo tramite ricerca: {href}")
                    # Verifichiamo se la pagina è valida prima di restituirla
                    try:
                        head_res = requests.head(
                            href, timeout=5, allow_redirects=True, headers=headers
                        )
                        if head_res.status_code < 400:
                            return href
                    except requests.RequestException:
                        continue
    except Exception as e:
        print(f"  [WARN] Ricerca internet fallita: {e}")

    return None


def resolve_comune(row: dict) -> dict:
    """Processa una singola riga del CSV per trovare l'URL dell'albo e il gestore."""
    base_url = normalize_url(row.get("sito_istituzionale"))
    result = row.copy()
    result.update(
        {
            "albo_url": row.get(
                "url_albo_pretorio"
            ),  # Mantiene il valore esistente se presente
            "gestore": "unknown",
            "confidence": 0.0,
            "status": "UNPROCESSED",
            "note": "",
        }
    )

    # Se il sito istituzionale non è presente, proviamo a costruirlo
    if not base_url:
        nome_comune_slug = re.sub(
            r"[^\w-]", "", str(row.get("nome_comune", "")).lower().replace(" ", "-")
        )
        provincia_slug = str(row.get("provincia", "")).lower()
        if nome_comune_slug and provincia_slug:
            # Tentativo 1: www.comune.<nome>.<prov>.it
            base_url = normalize_url(
                f"www.comune.{nome_comune_slug}.{provincia_slug}.it"
            )
            print(f"  [INFO] Sito istituzionale mancante. Tentativo con: {base_url}")
        else:
            result["status"] = "ERROR"
            result["note"] = "Sito istituzionale e nome/provincia mancanti"
            return result
    elif not base_url:
        result["status"] = "ERROR"
        result["note"] = "Sito istituzionale mancante o non valido"
        return result

    print(f"Processing: {row['nome_comune']} ({base_url})")

    try:
        r = requests.get(
            base_url,
            timeout=TIMEOUT,
            allow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        r.raise_for_status()

        manager, confidence = detect_manager(r.text)

        # 1. Prova con i pattern noti
        albo_url = search_albo_url(r.url)  # Usa l'URL finale dopo i redirect
        source = "pattern"

        # 2. Se fallisce, prova con la ricerca internet
        if not albo_url:
            print(
                f"  [INFO] Ricerca con pattern fallita. Tento con ricerca internet per '{row['nome_comune']}'..."
            )
            albo_url = search_internet_for_albo(row["nome_comune"], r.url)
            source = "search"

        result["albo_url"] = albo_url

        if albo_url:
            result["status"] = "OK"
            # La confidenza è alta se trovato con pattern, media se con ricerca
            confidence_from_find = 0.9 if source == "pattern" else 0.7
            result["confidence"] = max(confidence, confidence_from_find)
            result["note"] = f"Trovato tramite {source}"
            # Rileva il gestore dalla pagina dell'albo, più affidabile
            try:
                albo_res = requests.get(
                    albo_url, timeout=TIMEOUT, headers={"User-Agent": USER_AGENT}
                )
                if albo_res.ok:
                    manager_albo, _ = detect_manager(albo_res.text)
                    if manager_albo != "unknown":
                        result["gestore"] = manager_albo
            except requests.RequestException:
                pass
        else:
            result["status"] = "NOT_FOUND"
            result["note"] = "URL Albo non trovato"
            result["gestore"] = manager  # Mantiene il gestore della homepage
            result["confidence"] = confidence

    except requests.RequestException as e:
        result["status"] = "ERROR"
        result["note"] = f"Errore di connessione: {e}"

    return result


def main():
    """Funzione principale per eseguire il resolver."""
    # Definisce i percorsi relativi alla directory 'data'
    data_dir = Path("data")
    input_path = data_dir / "mappatura_comuni_integrata.csv"
    output_path = data_dir / "mappatura_comuni_integrata.csv"

    # Fallback se il file non è in data/ ma nella root, per compatibilità
    if not input_path.exists():
        input_path = Path("mappatura_comuni_integrata.csv")
        output_path = Path("mappatura_comuni_integrata.csv")

    if not input_path.exists():
        print(
            f"Errore: file di input '{input_path.name}' non trovato in 'data/' o nella root."
        )
        return

    df = pd.read_csv(input_path)

    # Processa solo i comuni che non hanno un url_albo_pretorio valido
    df_to_process = df[
        df["url_albo_pretorio"].isnull()
        | (df["url_albo_pretorio"] == "")
        | (df["url_albo_pretorio"] == "nan")
    ].copy()
    print(f"Trovati {len(df_to_process)} comuni con URL albo mancante da processare.")

    rows = df_to_process.to_dict(orient="records")

    results = []
    with ThreadPoolExecutor(max_workers=20) as executor:
        future_to_row = {executor.submit(resolve_comune, row): row for row in rows}
        for future in as_completed(future_to_row):
            try:
                data = future.result()
                results.append(data)
            except Exception as exc:
                print(f"Errore critico durante il processing di una riga: {exc}")

    if results:
        results_df = pd.DataFrame(results)
        # Imposta l'indice per un aggiornamento efficiente
        results_df = results_df.set_index("codice_istat")
        df = df.set_index("codice_istat")

        # Aggiorna il DataFrame originale con i nuovi risultati
        df.update(results_df)
        df = df.reset_index()

    df.to_csv(output_path, index=False, quoting=1)  # Quoting=1 (csv.QUOTE_ALL)

    print(f"\nProcesso completato. Risultati salvati in: {output_path}")


if __name__ == "__main__":
    main()
