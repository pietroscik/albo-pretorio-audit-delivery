"""
Motore asincrono di Auto-Discovery Portali Albo Pretorio (Milestone 4).

Risolve il collo di bottiglia dell'anagrafica (7.876 comuni ancora con URL vuoto
in `mappatura_comuni_integrata.csv`) effettuando probing asincrono leggero dei
pattern canonici PA italiani:
1. Halleyweb (`https://halleyweb.com/c<ISTAT6>/mc/mc_p_ricerca.php`)
2. OpenWeb (`https://servizi.comune.<slug>.<prov>.it/openweb/albo/albo_pretorio_full.php`)
3. Homepage istituzionale (`/albo-pretorio/`) con sniffing di link/iframe verso
   Halleyweb, OpenWeb, Maggioli, ASMEL, SIAN/HyperSIC, Kibernetes.

Aggiorna automaticamente sia `mappatura_comuni_integrata.csv` sia `TerritorialStore`.
"""

from __future__ import annotations

import asyncio
import csv
import logging
import re
import time
import unicodedata
import urllib.parse as up
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from delibere_comunali.ingestion.territorial_store import (
    TerritorialStore,
    normalize_istat,
)

logger = logging.getLogger(__name__)

# Probe function signature: (url) -> Tuple[status_code, final_url, html_snippet]
AsyncProbeFn = Callable[[str], Awaitable[Tuple[int, str, str]]]


@dataclass
class DiscoveredPortal:
    codice_istat: str
    nome_comune: str
    provincia: str
    url_albo_pretorio: str
    scraper_adapter: str
    source_probe: str


@dataclass
class DiscoveryReport:
    checked: int = 0
    discovered: int = 0
    already_mapped: int = 0
    duration_sec: float = 0.0
    found: List[DiscoveredPortal] = field(default_factory=list)


def slugify_comune(nome: str) -> str:
    """Converte il nome del Comune nello slug di dominio PA (`Mugnano del Cardinale` -> `mugnanodelcardinale`)."""
    nfkd = unicodedata.normalize("NFKD", (nome or "").strip().lower())
    ascii_only = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "", ascii_only)


def detect_adapter_from_url_and_html(url: str, html: str = "") -> Optional[str]:
    """Identifica l'adapter canonico a partire da URL e snippet HTML (scarta gusci vuoti dismessi)."""
    u_low = (url or "").lower()
    h_low = (html or "").lower()

    # Su Halleyweb (`mc_p_ricerca.php` / `mc_gridev_messi.php`) molti Comuni hanno un guscio
    # vuoto dismesso che risponde HTTP 200 con 0 atti (es. Avellino c064008): richiedi atti reali.
    if "halleyweb.com" in u_low and ("mc_p_ricerca" in u_low or "mc_gridev_messi" in u_low):
        has_active_acts = any(
            sig in h_low
            for sig in ("mc_p_dettaglio", "id_pubbl=", "mc_attachment")
        )
        if not has_active_acts:
            return None
        return "halleyweb_adapter"

    if "halleyweb.com" in u_low and "atti-amministrativi" in u_low:
        if any(sig in h_low for sig in ("dettaglio", "allegat", "numero", "oggetto", "determine", "delibere")):
            return "halleyweb_adapter"
        return None

    # Segnali positivi di un vero Albo Pretorio
    has_albo_signal = any(
        sig in h_low[:12000] or sig in u_low
        for sig in (
            "albo pretorio",
            "albo_pretorio",
            "albo_dettagli",
            "mc_p_dettaglio",
            "pubblicazioni",
            "numero registro",
            "data pubblicazione",
            "trasparenza",
        )
    )
    if not has_albo_signal:
        return None

    if "halleyweb.com" in u_low or "halleyweb" in h_low[:12000]:
        return "halleyweb_adapter"
    if "openweb/albo" in u_low or "albo_pretorio" in u_low or "openweb" in h_low[:12000]:
        return "halley_adapter"
    if "maggioli" in u_low or "maggioli" in h_low[:12000] or "j-serfin" in h_low[:12000] or "eldasoft" in h_low[:12000]:
        return "maggioli_adapter"
    if "asmel" in u_low or "asmecomm" in u_low or "asmel" in h_low[:12000]:
        return "asmel_adapter"
    if "hypersic" in u_low or "sian" in u_low or "hypersic" in h_low[:12000]:
        return "sian_adapter"
    if "kibernetes" in u_low or "kibernetes" in h_low[:12000]:
        return "kibernetes_adapter"
    return "generic_adapter"


def extract_embedded_albo_url(html: str, base_url: str) -> Optional[str]:
    """Cerca link o iframe verso portali albo esterni (Halleyweb, OpenWeb, Maggioli, ASMEL, HyperSIC)."""
    patterns = (
        r'(?:href|src)\s*=\s*["\']([^"\']*(?:halleyweb\.com[^"\']*mc_p_ricerca|openweb/albo/albo_pretorio|albopretorio|hypersic|maggioli|kibernetes|asmel)[^"\']*)["\']',
    )
    for pat in patterns:
        m = re.search(pat, html or "", re.IGNORECASE)
        if m:
            cand = m.group(1).strip()
            if not cand.lower().startswith(("javascript:", "mailto:")):
                return up.urljoin(base_url, cand)
    return None


def build_candidate_urls(codice_istat: str, nome_comune: str, provincia: str) -> List[Tuple[str, str]]:
    """Genera gli URL candidati ordinati per probabilità di successo."""
    istat6 = normalize_istat(codice_istat)
    slug = slugify_comune(nome_comune)
    prov = (provincia or "").strip().lower()

    candidates: List[Tuple[str, str]] = []
    if istat6:
        candidates.append(("halleyweb", f"https://halleyweb.com/c{istat6}/mc/mc_p_ricerca.php"))
        candidates.append(("halleyweb_zf", f"https://halleyweb.com/c{istat6}/zf/index.php/atti-amministrativi/determine"))
    if slug and prov:
        candidates.append(
            ("openweb", f"https://servizi.comune.{slug}.{prov}.it/openweb/albo/albo_pretorio.php")
        )
        candidates.append(
            ("openweb_storico", f"https://servizi.comune.{slug}.{prov}.it/openweb/albo/albo_pretorio_full.php")
        )
        candidates.append(
            ("homepage_albo", f"https://www.comune.{slug}.{prov}.it/albo-pretorio/")
        )
    return candidates


async def _default_probe(url: str, timeout: float = 8.0) -> Tuple[int, str, str]:
    headers = {"User-Agent": "AlboPretorioRegTechBot/2.0 (PortalDiscovery)"}
    try:
        import aiohttp

        client_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=client_timeout, headers=headers) as session:
            async with session.get(url, allow_redirects=True) as resp:
                body = await resp.text(errors="replace")
                return int(resp.status), str(resp.url), body[:80000]
    except ImportError:
        def _sync_probe() -> Tuple[int, str, str]:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read(80000).decode("utf-8", errors="replace")
                return int(resp.status), str(resp.geturl()), body

        return await asyncio.to_thread(_sync_probe)


class PortalDiscoveryEngine:
    """Motore asincrono per censire automaticamente gli URL albo mancanti."""

    def __init__(
        self,
        max_concurrency: int = 15,
        timeout: float = 8.0,
        prober: Optional[AsyncProbeFn] = None,
    ) -> None:
        self.max_concurrency = max(1, int(max_concurrency))
        self.timeout = float(timeout)
        self.prober = prober

    async def _probe(self, url: str) -> Tuple[int, str, str]:
        try:
            if self.prober is not None:
                return await self.prober(url)
            return await _default_probe(url, timeout=self.timeout)
        except Exception:
            return (0, url, "")

    async def _discover_one(
        self,
        row: Dict[str, Any],
        semaphore: asyncio.Semaphore,
    ) -> Optional[DiscoveredPortal]:
        istat = normalize_istat(row.get("codice_istat") or "")
        nome = (row.get("nome_comune") or "").strip()
        prov = (row.get("provincia") or "").strip().upper()
        if not istat or not nome:
            return None

        async with semaphore:
            for probe_kind, cand_url in build_candidate_urls(istat, nome, prov):
                status, final_url, html = await self._probe(cand_url)
                if status != 200 or not html.strip():
                    continue

                if probe_kind == "homepage_albo":
                    embedded = extract_embedded_albo_url(html, final_url)
                    if embedded:
                        st2, fin2, html2 = await self._probe(embedded)
                        if st2 == 200:
                            ad2 = detect_adapter_from_url_and_html(fin2, html2)
                            if ad2:
                                return DiscoveredPortal(
                                    codice_istat=istat,
                                    nome_comune=nome,
                                    provincia=prov,
                                    url_albo_pretorio=fin2,
                                    scraper_adapter=ad2,
                                    source_probe="homepage_embedded",
                                )
                    continue

                adapter = detect_adapter_from_url_and_html(final_url, html)
                if adapter:
                    return DiscoveredPortal(
                        codice_istat=istat,
                        nome_comune=nome,
                        provincia=prov,
                        url_albo_pretorio=final_url,
                        scraper_adapter=adapter,
                        source_probe=probe_kind,
                    )
        return None

    async def discover_from_csv(
        self,
        mapping_csv: str | Path,
        provincia: Optional[str] = None,
        regione: Optional[str] = None,
        limit: Optional[int] = None,
        update_csv: bool = True,
        store: Optional[TerritorialStore] = None,
    ) -> DiscoveryReport:
        t0 = time.monotonic()
        csv_path = Path(mapping_csv)
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            fieldnames = list(reader.fieldnames or [])
            all_rows = list(reader)

        report = DiscoveryReport()
        targets: List[Dict[str, Any]] = []
        for r in all_rows:
            if provincia and (r.get("provincia") or "").strip().upper() != provincia.strip().upper():
                continue
            if regione and (r.get("regione") or "").strip().lower() != regione.strip().lower():
                continue
            if (r.get("url_albo_pretorio") or "").strip():
                report.already_mapped += 1
                continue
            targets.append(r)

        if limit is not None and limit > 0:
            targets = targets[: int(limit)]

        report.checked = len(targets)
        sem = asyncio.Semaphore(self.max_concurrency)
        results = await asyncio.gather(*(self._discover_one(r, sem) for r in targets))
        found_by_istat: Dict[str, DiscoveredPortal] = {}
        for res in results:
            if res is not None:
                found_by_istat[res.codice_istat] = res
                report.found.append(res)

        report.discovered = len(report.found)

        if found_by_istat and update_csv:
            for r in all_rows:
                istat6 = normalize_istat(r.get("codice_istat") or "")
                hit = found_by_istat.get(istat6)
                if hit and not (r.get("url_albo_pretorio") or "").strip():
                    r["url_albo_pretorio"] = hit.url_albo_pretorio
                    r["scraper_adapter"] = hit.scraper_adapter
            with csv_path.open("w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fieldnames)
                w.writeheader()
                w.writerows(all_rows)

        if found_by_istat and store is not None:
            store.upsert_comuni_from_csv(csv_path)

        report.duration_sec = round(time.monotonic() - t0, 3)
        return report
