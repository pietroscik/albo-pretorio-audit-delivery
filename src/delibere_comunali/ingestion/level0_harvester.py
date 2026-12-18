"""
Motore asincrono Livello 0 (solo metadati, multi-comune) per l'ingestion territoriale v2.

Principi architetturali:
- Concorrenza asincrona su N comuni diversi contemporaneamente (`max_concurrency`).
- Rate-limiting gentile **per singolo dominio** (`PerDomainRateLimiter`): non sovraccarica
  mai il singolo Comune pur scalando orizzontalmente su province/regioni.
- Zero download PDF e zero Playwright nel percorso caldo: estrae solo metadati lista,
  applica `triage_atto()` e accoda in `TerritorialStore` solo gli atti rilevanti (L1/L2).
"""

from __future__ import annotations

import asyncio
import logging
import time
import urllib.parse as up
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from delibere_comunali.ingestion.territorial_store import TerritorialStore
from delibere_comunali.ingestion.triage import TriageLevel, triage_atto

logger = logging.getLogger(__name__)

AsyncFetcher = Callable[[str], Awaitable[str]]


@dataclass
class ComuneTarget:
    codice_istat: str
    nome_comune: str
    url_albo_pretorio: str
    provincia: str = ""
    regione: str = ""
    scraper_adapter: str = ""

    @classmethod
    def from_row(cls, row: Dict[str, Any]) -> "ComuneTarget":
        return cls(
            codice_istat=str(row.get("codice_istat", "")).strip(),
            nome_comune=str(row.get("nome_comune", "")).strip(),
            url_albo_pretorio=str(row.get("url_albo_pretorio", "")).strip(),
            provincia=str(row.get("provincia", "")).strip().upper(),
            regione=str(row.get("regione", "")).strip(),
            scraper_adapter=str(row.get("scraper_adapter", "")).strip(),
        )


@dataclass
class HarvestResult:
    run_id: str
    comuni_total: int = 0
    comuni_ok: int = 0
    comuni_failed: int = 0
    atti_seen: int = 0
    atti_new: int = 0
    atti_l1_queued: int = 0
    atti_l2_queued: int = 0
    duration_sec: float = 0.0
    errors: Dict[str, str] = field(default_factory=dict)


class PerDomainRateLimiter:
    """Garantisce un intervallo minimo tra richieste verso lo stesso dominio."""

    def __init__(self, delay_per_domain: float = 1.0) -> None:
        self.delay_per_domain = max(0.0, float(delay_per_domain))
        self._locks: Dict[str, asyncio.Lock] = {}
        self._last_request: Dict[str, float] = {}

    def _get_lock(self, domain: str) -> asyncio.Lock:
        lock = self._locks.get(domain)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[domain] = lock
        return lock

    async def acquire(self, url: str) -> None:
        if self.delay_per_domain <= 0:
            return
        domain = up.urlparse(url).netloc.lower() or "default"
        lock = self._get_lock(domain)
        async with lock:
            now = time.monotonic()
            last = self._last_request.get(domain)
            if last is not None:
                wait = self.delay_per_domain - (now - last)
                if wait > 0:
                    await asyncio.sleep(wait)
            self._last_request[domain] = time.monotonic()


_NAV_NOISE_TITLES = {
    "home",
    "servizi",
    "vivere il comune",
    "tutti gli argomenti",
    "ita selezionata",
    "accedi",
    "login",
    "privacy",
    "cookie",
    "contatti",
    "mappa del sito",
    "senza titolo",
}


def _is_nav_noise(oggetto: str, url: str) -> bool:
    ogg_low = (oggetto or "").strip().lower()
    url_low = (url or "").strip().lower()
    if len(ogg_low) < 4 or ogg_low in _NAV_NOISE_TITLES:
        return True
    if any(bad in url_low for bad in ("facebook.com/sharer", "twitter.com/intent", "javascript:", "mailto:")):
        return True
    return False


def _parse_openweb_or_halley_links(html: str, base_url: str) -> List[Dict[str, Any]]:
    """
    Parser leggero stdlib/BS4 per portali OpenWeb (`albo_dettagli_full.php`, `getDoc.php`)
    e Halleyweb (`mc_p_dettaglio.php`) quando la tabella generica non cattura le righe.
    """
    import re as _re

    try:
        from bs4 import BeautifulSoup
    except ImportError:
        # Pure-stdlib regex fallback when BeautifulSoup is not installed
        results: List[Dict[str, Any]] = []
        seen_urls = set()
        for m in _re.finditer(
            r'<a[^>]+href=["\']([^"\']*(?:albo_dettagli|mc_p_dettaglio|getdoc\.php|dettaglio_atto|visualizza_atto)[^"\']*)["\'][^>]*>(.*?)</a>',
            html or "",
            _re.IGNORECASE | _re.DOTALL,
        ):
            full_url = up.urljoin(base_url, m.group(1).strip())
            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)
            ctx_start = max(0, m.start() - 220)
            ctx = _re.sub(r"<[^>]+>", " ", (html or "")[ctx_start : m.end() + 80])
            row_text = " ".join(ctx.split())
            oggetto = _re.sub(r"\b(?:Vai|Dettagli|Scarica|Visualizza)\b", "", row_text, flags=_re.I).strip(" |-:")
            if _is_nav_noise(oggetto, full_url):
                continue
            m_date = _re.search(r"\b(\d{2}/\d{2}/20\d{2}|20\d{2}-\d{2}-\d{2})\b", row_text)
            m_num = _re.search(r"\b(?:n\.?|nr\.?)\s*(\d+(?:/20\d{2})?)\b", row_text, _re.I)
            href_low = full_url.lower()
            results.append(
                {
                    "numero_atto": m_num.group(1) if m_num else "",
                    "data_pubblicazione": m_date.group(1) if m_date else "",
                    "tipologia": "",
                    "oggetto": oggetto[:300],
                    "dettaglio_url": full_url,
                    "allegati": [full_url] if ("getdoc.php" in href_low or href_low.endswith(".pdf")) else [],
                }
            )
        return results

    soup = BeautifulSoup(html, "html.parser")
    results: List[Dict[str, Any]] = []
    seen_urls = set()

    for a in soup.find_all("a", href=True):
        href_raw = str(a["href"]).strip()
        href_low = href_raw.lower()
        is_portal_act = any(
            pat in href_low
            for pat in (
                "albo_dettagli",
                "mc_p_dettaglio",
                "getdoc.php",
                "doc.php",
                "dettaglio_atto",
                "visualizza_atto",
                "atti-amministrativi/determine/dettaglio",
                "atti-amministrativi/delibere/dettaglio",
                "atti-amministrativi/ordinanze/dettaglio",
            )
        )
        if not is_portal_act or ("doc.php" in href_low and "&info" in href_low):
            continue

        full_url = up.urljoin(base_url, href_raw)
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        container = a.find_parent("tr") or a.find_parent("div") or a.find_parent("li") or a
        row_text = " ".join(container.get_text(separator=" ", strip=True).split())
        oggetto = _re.sub(r"\b(?:Vai|Dettagli|Scarica|Visualizza)\b", "", row_text, flags=_re.I).strip(" |-:")
        if _is_nav_noise(oggetto, full_url):
            continue

        m_date = _re.search(r"\b(\d{2}/\d{2}/20\d{2}|20\d{2}-\d{2}-\d{2})\b", row_text)
        m_num = _re.search(r"\b(?:n\.?|nr\.?)\s*(\d+(?:/20\d{2})?)\b", row_text, _re.I)
        m_tip = _re.search(
            r"\b(determinazion[ei]|determina|deliberazion[ei]|delibera|liquidazion[ei]|ordinanza|decreto|avviso|bando|visto\s+contabile)\b",
            row_text,
            _re.I,
        )
        tipologia = m_tip.group(1).title() if m_tip else ""
        allegati = [
            full_url
        ] if ("getdoc.php" in href_low or "mc_attachment.php" in href_low or href_low.endswith(".pdf")) else []

        results.append(
            {
                "numero_atto": m_num.group(1) if m_num else "",
                "data_pubblicazione": m_date.group(1) if m_date else "",
                "tipologia": tipologia,
                "oggetto": oggetto[:300],
                "dettaglio_url": full_url,
                "allegati": allegati,
            }
        )
    return results


def _parse_metadata_and_next(html: str, base_url: str) -> tuple[List[Dict[str, Any]], Optional[str]]:
    """Restituisce `(records, next_url)` per la paginazione di Livello 0."""
    next_url: Optional[str] = None
    normalized: List[Dict[str, Any]] = []
    base_low = (base_url or "").lower()
    is_known_portal = any(
        k in base_low for k in ("openweb", "halleyweb", "mc_p_ricerca", "mc_gridev_messi", "albo_pretorio_full")
    )

    try:
        from delibere_comunali.scraping.parsers import parse_list_page

        parsed = parse_list_page(html, base_url)
        if isinstance(parsed, tuple):
            items, next_url = parsed[0], parsed[1]
        else:
            items = parsed
        for it in items:
            ogg = (getattr(it, "oggetto", None) or getattr(it, "titolo", None) or "").strip()
            det = (getattr(it, "dettaglio_url", None) or "").strip()
            if _is_nav_noise(ogg, det):
                continue
            normalized.append(
                {
                    "numero_atto": getattr(it, "numero", None) or "",
                    "data_pubblicazione": getattr(it, "data_pubblicazione", None) or "",
                    "tipologia": getattr(it, "tipologia", None) or "",
                    "oggetto": ogg,
                    "dettaglio_url": det,
                    "allegati": list(getattr(it, "allegati", None) or []),
                }
            )
    except Exception as exc:
        logger.debug("Fallback parser HTML su %s: %s", base_url, exc)

    # Sui portali OpenWeb/Halleyweb il parser dedicato evita link nav/intestazione e cattura tutti gli atti
    if is_known_portal:
        portal_rows = _parse_openweb_or_halley_links(html, base_url)
        if portal_rows:
            normalized = portal_rows
    elif not normalized:
        normalized = _parse_openweb_or_halley_links(html, base_url)

    return normalized, next_url


def _parse_metadata_from_html(html: str, base_url: str) -> List[Dict[str, Any]]:
    """
    Estrae i metadati di lista riusando `delibere_comunali.scraping.parsers.parse_list_page`
    (unpacking corretto della tupla `(items, next_url)`) con fallback mirato per OpenWeb/Halleyweb.
    """
    records, _ = _parse_metadata_and_next(html, base_url)
    return records


def _extract_openweb_csrf_token(html: str) -> Optional[str]:
    """Estrae il token `openweb_csrf` o `CSRF=` dall'HTML iniziale dei portali OpenWeb."""
    import re as _re

    if not html:
        return None
    for pat in (
        r"openweb_csrf\s*=\s*['\"]([A-Za-z0-9_-]+)['\"]",
        r"CSRF=([A-Za-z0-9_-]+)",
        r'name=["\']CSRF["\'][^>]*value=["\']([A-Za-z0-9_-]+)["\']',
    ):
        m = _re.search(pat, html, _re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def _build_openweb_csrf_url(url: str, csrf: str) -> str:
    pu = up.urlparse(url)
    qs = up.parse_qs(pu.query, keep_blank_values=True)
    qs["CSRF"] = [csrf]
    qs.setdefault("tabella_albo[page]", ["1"])
    qs.setdefault("tabella_albo[start]", ["0"])
    if "albo_pretorio_full.php" in pu.path.lower():
        qs.setdefault("submit", ["Cerca"])
    new_q = up.urlencode(qs, doseq=True, safe="[]")
    return up.urlunparse((pu.scheme, pu.netloc, pu.path, pu.params, new_q, pu.fragment))


def _openweb_corrente_fallback_url(url: str) -> Optional[str]:
    """Converte `.../albo_pretorio_full.php` nell'albo corrente `.../albo_pretorio.php`."""
    pu = up.urlparse(url)
    if "albo_pretorio_full.php" not in pu.path.lower():
        return None
    new_path = pu.path.replace("albo_pretorio_full.php", "albo_pretorio.php").replace(
        "ALBO_PRETORIO_FULL.PHP", "albo_pretorio.php"
    )
    return up.urlunparse((pu.scheme, pu.netloc, new_path, "", "", ""))


def _halleyweb_zf_fallback_url(url: str, html: str) -> Optional[str]:
    """Se `mc_p_ricerca.php` è vuoto ma l'HTML contiene link a `/zf/index.php/atti-amministrativi/determine`, restituisce quell'URL."""
    import re as _re

    u_low = (url or "").lower()
    if "halleyweb.com" not in u_low or "mc_p_ricerca" not in u_low:
        return None
    if "mc_p_dettaglio" in (html or "").lower():
        return None
    m = _re.search(
        r'href\s*=\s*["\']([^"\']*zf/index\.php/atti-amministrativi/determine[^"\']*)["\']',
        html or "",
        _re.IGNORECASE,
    )
    return up.urljoin(url, m.group(1).strip()) if m else None


async def _default_http_fetch(url: str, timeout: float = 20.0) -> str:
    """Fetcher HTTP asincrono con handshake CSRF + fallback albo_pretorio.php (OpenWeb) e ZF determine (Halleyweb)."""
    headers = {
        "User-Agent": (
            "AlboPretorioRegTechBot/2.0 "
            "(Osservatorio Territoriale Trasparenza PA; +https://github.com/pietroscik/albo-pretorio-audit-delivery)"
        )
    }
    url_low = (url or "").lower()
    is_openweb = ("openweb" in url_low or "albo_pretorio_full" in url_low) and "csrf=" not in url_low

    try:
        import aiohttp

        client_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=client_timeout, headers=headers) as session:
            async with session.get(url) as resp:
                resp.raise_for_status()
                html = await resp.text(errors="replace")
            if is_openweb and "albo_dettagli" not in html.lower():
                csrf = _extract_openweb_csrf_token(html)
                if csrf:
                    csrf_url = _build_openweb_csrf_url(url, csrf)
                    async with session.get(csrf_url) as resp2:
                        if resp2.status < 400:
                            html2 = await resp2.text(errors="replace")
                            if html2 and "albo_dettagli" in html2.lower():
                                return html2
                corrente_url = _openweb_corrente_fallback_url(url)
                if corrente_url:
                    async with session.get(corrente_url) as resp3:
                        if resp3.status < 400:
                            html3 = await resp3.text(errors="replace")
                            if html3 and "albo_dettagli" in html3.lower():
                                return html3
            zf_url = _halleyweb_zf_fallback_url(url, html)
            if zf_url:
                async with session.get(zf_url) as resp_zf:
                    if resp_zf.status < 400:
                        html_zf = await resp_zf.text(errors="replace")
                        if html_zf:
                            return html_zf
            return html
    except ImportError:
        import http.cookiejar

        def _sync_get() -> str:
            cj = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
            req = urllib.request.Request(url, headers=headers)
            with opener.open(req, timeout=timeout) as resp:
                html = resp.read().decode("utf-8", errors="replace")
            if is_openweb and "albo_dettagli" not in html.lower():
                csrf = _extract_openweb_csrf_token(html)
                if csrf:
                    csrf_url = _build_openweb_csrf_url(url, csrf)
                    req2 = urllib.request.Request(csrf_url, headers=headers)
                    try:
                        with opener.open(req2, timeout=timeout) as resp2:
                            html2 = resp2.read().decode("utf-8", errors="replace")
                            if html2 and "albo_dettagli" in html2.lower():
                                return html2
                    except Exception:
                        pass
                corrente_url = _openweb_corrente_fallback_url(url)
                if corrente_url:
                    req3 = urllib.request.Request(corrente_url, headers=headers)
                    try:
                        with opener.open(req3, timeout=timeout) as resp3:
                            html3 = resp3.read().decode("utf-8", errors="replace")
                            if html3 and "albo_dettagli" in html3.lower():
                                return html3
                    except Exception:
                        pass
            zf_url = _halleyweb_zf_fallback_url(url, html)
            if zf_url:
                try:
                    req_zf = urllib.request.Request(zf_url, headers=headers)
                    with opener.open(req_zf, timeout=timeout) as resp_zf:
                        html_zf = resp_zf.read().decode("utf-8", errors="replace")
                        if html_zf:
                            return html_zf
                except Exception:
                    pass
            return html

        return await asyncio.to_thread(_sync_get)


class Level0Harvester:
    """Harvester asincrono multi-comune per la raccolta delta dei soli metadati."""

    def __init__(
        self,
        store: TerritorialStore,
        max_concurrency: int = 50,
        delay_per_domain: float = 1.0,
        timeout: float = 20.0,
        max_pages: int = 1,
        fetcher: Optional[AsyncFetcher] = None,
    ) -> None:
        self.store = store
        self.max_concurrency = max(1, int(max_concurrency))
        self.rate_limiter = PerDomainRateLimiter(delay_per_domain=delay_per_domain)
        self.timeout = float(timeout)
        self.max_pages = max(1, int(max_pages))
        self.fetcher = fetcher

    async def _fetch(self, url: str) -> str:
        await self.rate_limiter.acquire(url)
        if self.fetcher is not None:
            return await self.fetcher(url)
        return await _default_http_fetch(url, timeout=self.timeout)

    async def _harvest_one(
        self,
        target: ComuneTarget,
        semaphore: asyncio.Semaphore,
    ) -> Dict[str, Any]:
        async with semaphore:
            try:
                raw_items: List[Dict[str, Any]] = []
                visited_urls = set()
                current_url: Optional[str] = target.url_albo_pretorio

                for page_idx in range(self.max_pages):
                    if not current_url or current_url in visited_urls:
                        break
                    visited_urls.add(current_url)
                    try:
                        html = await self._fetch(current_url)
                    except Exception:
                        if page_idx == 0:
                            raise
                        break
                    page_items, next_url = _parse_metadata_and_next(html, current_url)
                    if not page_items and page_idx > 0:
                        break
                    raw_items.extend(page_items)
                    current_url = next_url
                enriched: List[Dict[str, Any]] = []
                l1_count = 0
                l2_count = 0

                for item in raw_items:
                    has_att = bool(item.get("allegati")) or bool(item.get("dettaglio_url"))
                    hint = " ".join(
                        [item.get("dettaglio_url", "")] + list(item.get("allegati") or [])
                    )
                    decision = triage_atto(
                        tipologia=item.get("tipologia", ""),
                        oggetto=item.get("oggetto", ""),
                        has_attachments=has_att,
                        filename_hint=hint,
                    )
                    if decision.level == TriageLevel.L1_NATIVE:
                        l1_count += 1
                    elif decision.level == TriageLevel.L2_PRIORITY:
                        l2_count += 1

                    enriched.append(
                        {
                            "codice_istat": target.codice_istat,
                            "nome_comune": target.nome_comune,
                            "provincia": target.provincia,
                            "regione": target.regione,
                            "numero_atto": item.get("numero_atto", ""),
                            "data_pubblicazione": item.get("data_pubblicazione", ""),
                            "tipologia": item.get("tipologia", ""),
                            "oggetto": item.get("oggetto", ""),
                            "dettaglio_url": item.get("dettaglio_url", ""),
                            "allegati": item.get("allegati", []),
                            "triage_level": int(decision.level),
                            "triage_score": decision.score,
                            "triage_reason": decision.reason_summary,
                            "ingestion_status": decision.ingestion_status,
                        }
                    )

                new_count, _ = self.store.upsert_atti_batch(enriched)
                self.store.mark_comune_ingested(target.codice_istat, "ok")
                return {
                    "ok": True,
                    "codice_istat": target.codice_istat,
                    "atti_seen": len(enriched),
                    "atti_new": new_count,
                    "l1": l1_count,
                    "l2": l2_count,
                }
            except Exception as exc:
                self.store.mark_comune_ingested(target.codice_istat, f"error:{type(exc).__name__}")
                logger.warning(
                    "Errore Livello 0 su %s (%s): %s",
                    target.nome_comune,
                    target.url_albo_pretorio,
                    exc,
                )
                return {
                    "ok": False,
                    "codice_istat": target.codice_istat,
                    "error": str(exc),
                }

    async def harvest_targets(
        self,
        targets: List[ComuneTarget],
        scope: str = "custom",
    ) -> HarvestResult:
        run_id = uuid.uuid4().hex[:12]
        started_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        t0 = time.monotonic()

        semaphore = asyncio.Semaphore(self.max_concurrency)
        outcomes = await asyncio.gather(
            *(self._harvest_one(t, semaphore) for t in targets)
        )

        result = HarvestResult(run_id=run_id, comuni_total=len(targets))
        for out in outcomes:
            if out["ok"]:
                result.comuni_ok += 1
                result.atti_seen += out["atti_seen"]
                result.atti_new += out["atti_new"]
                result.atti_l1_queued += out["l1"]
                result.atti_l2_queued += out["l2"]
            else:
                result.comuni_failed += 1
                result.errors[out["codice_istat"]] = out["error"]

        result.duration_sec = round(time.monotonic() - t0, 3)
        finished_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

        self.store.record_run(
            {
                "run_id": run_id,
                "started_at": started_at,
                "finished_at": finished_at,
                "scope": scope,
                "comuni_total": result.comuni_total,
                "comuni_ok": result.comuni_ok,
                "comuni_failed": result.comuni_failed,
                "atti_seen": result.atti_seen,
                "atti_new": result.atti_new,
                "atti_l1_queued": result.atti_l1_queued,
                "atti_l2_queued": result.atti_l2_queued,
                "duration_sec": result.duration_sec,
            }
        )
        return result
