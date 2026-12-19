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


def _parse_halley_gridev_xml(xml_text: str, base_url: str) -> List[Dict[str, Any]]:
    """
    Parsa l'XML dhtmlxGrid restituito da `mc_gridev_messi_datigrid.php` (Halleyweb)
    nel formato `<rows><row id="..."><cell>...</cell>...</row></rows>`.
    """
    import re as _re
    import xml.etree.ElementTree as ET

    if not xml_text or "<row" not in xml_text.lower():
        return []

    rows_data: List[tuple[str, List[str]]] = []
    try:
        # Alcuni portali Halley emettono `&` non escapati dentro le celle XML
        safe_xml = _re.sub(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)", "&amp;", xml_text.strip())
        root = ET.fromstring(safe_xml)
        for row_el in root.findall(".//row"):
            rid = (row_el.attrib.get("id") or "").strip()
            cells = ["".join(c.itertext()).strip() for c in row_el.findall("cell")]
            if rid or any(cells):
                rows_data.append((rid, cells))
    except Exception:
        # Fallback regex robusto per XML malformato
        for m in _re.finditer(r'<row[^>]*\bid=["\']([^"\']+)["\'][^>]*>(.*?)</row>', xml_text, _re.I | _re.S):
            rid = m.group(1).strip()
            cells = [
                _re.sub(r"<[^>]+>", " ", c).strip()
                for c in _re.findall(r"<cell[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</cell>", m.group(2), _re.I | _re.S)
            ]
            rows_data.append((rid, cells))

    results: List[Dict[str, Any]] = []
    seen_urls = set()
    for rid, raw_cells in rows_data:
        clean_cells = [" ".join(_re.sub(r"<[^>]+>", " ", c).split()) for c in raw_cells if c and c.strip()]
        if not clean_cells and not rid:
            continue
        row_text = " | ".join(clean_cells)
        dettaglio_url = up.urljoin(base_url, f"mc_gridev_dettaglio.php?x=&id_pubbl={rid}") if rid else ""
        if not dettaglio_url or dettaglio_url in seen_urls:
            continue
        seen_urls.add(dettaglio_url)

        m_date = _re.search(r"\b(\d{2}/\d{2}/20\d{2}|20\d{2}-\d{2}-\d{2})\b", row_text)
        m_num = _re.search(r"\b(?:n\.?|nr\.?)\s*(\d+(?:/20\d{2})?)\b", row_text, _re.I)
        if not m_num and clean_cells and _re.fullmatch(r"\d+(?:/20\d{2})?", clean_cells[0]):
            numero = clean_cells[0]
        else:
            numero = m_num.group(1) if m_num else rid

        m_tip = _re.search(
            r"\b(determinazion[ei]|determina|deliberazion[ei]|delibera|liquidazion[ei]|ordinanza|decreto|avviso|bando)\b",
            row_text,
            _re.I,
        )
        tipologia = m_tip.group(1).title() if m_tip else ""
        # L'oggetto è tipicamente la cella più lunga e descrittiva
        oggetto = max(clean_cells, key=len) if clean_cells else row_text
        if _is_nav_noise(oggetto, dettaglio_url):
            continue

        results.append(
            {
                "numero_atto": numero,
                "data_pubblicazione": m_date.group(1) if m_date else "",
                "tipologia": tipologia,
                "oggetto": oggetto[:300],
                "dettaglio_url": dettaglio_url,
                "allegati": [],
            }
        )
    return results


def _extract_next_page_url(html: str, base_url: str) -> Optional[str]:
    """Individua il link alla pagina successiva nei portali OpenWeb / Halleyweb / ZF."""
    import re as _re

    if not html or "<a" not in html.lower():
        return None
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        base_clean = (base_url or "").split("#")[0]
        for m in _re.finditer(r'<a([^>]*)>(.*?)</a>', html, _re.I | _re.S):
            attrs, inner = m.group(1), m.group(2)
            hm = _re.search(r'href\s*=\s*["\']([^"\']+)["\']', attrs, _re.I)
            if not hm:
                continue
            href = hm.group(1).strip()
            if not href or href.startswith(("#", "javascript:", "mailto:")):
                continue
            txt = " ".join(_re.sub(r"<[^>]+>", " ", inner).split()).lower()
            attrs_low = attrs.lower()
            if (
                'rel="next"' in attrs_low
                or "rel='next'" in attrs_low
                or "next" in attrs_low
                or txt in ("successiva", "pagina successiva", "avanti", "»", ">", "next")
                or "successiv" in attrs_low
            ):
                cand = up.urljoin(base_url, href)
                if cand.split("#")[0] != base_clean and not _re.search(r"(?:privacy|cookie|login)", cand, _re.I):
                    return cand
        return None

    soup = BeautifulSoup(html, "html.parser")
    base_clean = (base_url or "").split("#")[0]
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        txt = " ".join(a.get_text(" ", strip=True).split()).lower()
        rel = " ".join(a.get("rel") or []).lower() if isinstance(a.get("rel"), list) else str(a.get("rel") or "").lower()
        cls = " ".join(a.get("class") or []).lower() if isinstance(a.get("class"), list) else str(a.get("class") or "").lower()
        title = str(a.get("title") or "").lower()
        is_next = (
            "next" in rel
            or "next" in cls
            or txt in ("successiva", "pagina successiva", "avanti", "»", ">", "next")
            or "successiv" in title
            or "avanti" in title
        )
        if is_next:
            cand = up.urljoin(base_url, href)
            if cand.split("#")[0] != base_clean and not _re.search(r"(?:privacy|cookie|login)", cand, _re.I):
                return cand
    return None


def _parse_openweb_or_halley_links(html: str, base_url: str) -> List[Dict[str, Any]]:
    """
    Parser leggero stdlib/BS4 per portali OpenWeb (`albo_dettagli_full.php`, `getDoc.php`)
    e Halleyweb (`mc_p_dettaglio.php`, `mc_gridev_dettaglio.php`) quando la tabella generica non cattura le righe.
    """
    import re as _re

    try:
        from bs4 import BeautifulSoup
    except ImportError:
        # Pure-stdlib regex fallback when BeautifulSoup is not installed
        results: List[Dict[str, Any]] = []
        seen_urls = set()
        for m in _re.finditer(
            r'<a[^>]+href=["\']([^"\']*(?:albo_dettagli|mc_p_dettaglio|mc_gridev_dettaglio|getdoc\.php|dettaglio_atto|visualizza_atto)[^"\']*)["\'][^>]*>(.*?)</a>',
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
                "mc_gridev_dettaglio",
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
    head_low = (html or "").lstrip()[:300].lower()
    if head_low.startswith("<?xml") or "<rows" in head_low:
        return _parse_halley_gridev_xml(html, base_url), None

    next_url: Optional[str] = None
    normalized: List[Dict[str, Any]] = []
    base_low = (base_url or "").lower()
    is_known_portal = any(
        k in base_low for k in ("openweb", "halleyweb", "mc_p_ricerca", "mc_gridev_messi", "albo_pretorio_full", "zf/index.php")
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

    if not next_url:
        next_url = _extract_next_page_url(html, base_url)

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


def _format_it_date(iso_date: str) -> str:
    """Converte `YYYY-MM-DD` in `DD/MM/YYYY` per i filtri data Halleyweb."""
    s = (iso_date or "").strip()
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return f"{s[8:10]}/{s[5:7]}/{s[0:4]}"
    return s


def _build_openweb_csrf_url(
    url: str,
    csrf: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> str:
    pu = up.urlparse(url)
    qs = up.parse_qs(pu.query, keep_blank_values=True)
    qs["CSRF"] = [csrf]
    qs.setdefault("tabella_albo[page]", ["1"])
    qs.setdefault("tabella_albo[start]", ["0"])
    if date_from:
        qs["search_albo[DATA_ATTO_1]"] = [date_from.strip()]
    if date_to:
        qs["search_albo[DATA_ATTO_2]"] = [date_to.strip()]
    if "albo_pretorio_full.php" in pu.path.lower() or date_from or date_to:
        qs.setdefault("submit", ["Cerca"])
    new_q = up.urlencode(qs, doseq=True, safe="[]")
    return up.urlunparse((pu.scheme, pu.netloc, pu.path, pu.params, new_q, pu.fragment))


def _apply_date_range_to_seed_url(
    url: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> str:
    """Applica filtri data storici (`YYYY-MM-DD`) sugli URL seed di OpenWeb e Halleyweb."""
    if not url or (not date_from and not date_to):
        return url
    pu = up.urlparse(url)
    qs = up.parse_qs(pu.query, keep_blank_values=True)
    u_low = url.lower()
    if ("openweb" in u_low or "albo_pretorio_full" in u_low) and "csrf=" in u_low:
        if date_from:
            qs["search_albo[DATA_ATTO_1]"] = [date_from.strip()]
        if date_to:
            qs["search_albo[DATA_ATTO_2]"] = [date_to.strip()]
        qs.setdefault("submit", ["Cerca"])
        new_q = up.urlencode(qs, doseq=True, safe="[]")
        return up.urlunparse((pu.scheme, pu.netloc, pu.path, pu.params, new_q, pu.fragment))
    if "halleyweb.com" in u_low and "mc_p_ricerca" in u_low:
        qs["sto"] = ["1"]
        if date_from:
            qs["data_dal"] = [_format_it_date(date_from)]
        if date_to:
            qs["data_al"] = [_format_it_date(date_to)]
        new_q = up.urlencode(qs, doseq=True, safe="[]/")
        return up.urlunparse((pu.scheme, pu.netloc, pu.path, pu.params, new_q, pu.fragment))
    return url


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


async def _fetch_aiohttp_with_url(
    url: str,
    session: Any,
    timeout: float = 20.0,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> tuple[str, str]:
    """Esegue GET con handshake OpenWeb CSRF/corrente e fallback Halleyweb gridev/storico/ZF."""
    url_low = (url or "").lower()
    is_openweb = ("openweb" in url_low or "albo_pretorio_full" in url_low) and "csrf=" not in url_low

    # 1. Halleyweb gridev (`mc_gridev_messi.php`): legge direttamente l'XML dhtmlxGrid
    if "halleyweb.com" in url_low and "mc_gridev_messi.php" in url_low:
        for grid_rel in ("mc_gridev_messi_datigrid.php?x=", "mc_gridev_messi_datigrid.php?sto=1&x="):
            grid_url = up.urljoin(url, grid_rel)
            try:
                async with session.get(grid_url) as r_grid:
                    if r_grid.status < 400:
                        g_txt = await r_grid.text(errors="replace")
                        if g_txt and "<row" in g_txt.lower():
                            return g_txt, str(r_grid.url)
            except Exception:
                continue

    async with session.get(url) as resp:
        resp.raise_for_status()
        html = await resp.text(errors="replace")
        eff_url = str(resp.url)

    # 2. OpenWeb CSRF + filtri data storici + fallback albo_pretorio.php
    if is_openweb and ("albo_dettagli" not in html.lower() or date_from or date_to):
        csrf = _extract_openweb_csrf_token(html)
        if csrf:
            csrf_url = _build_openweb_csrf_url(eff_url, csrf, date_from=date_from, date_to=date_to)
            async with session.get(csrf_url) as resp2:
                if resp2.status < 400:
                    html2 = await resp2.text(errors="replace")
                    if html2 and "albo_dettagli" in html2.lower():
                        return html2, str(resp2.url)
        corrente_url = _openweb_corrente_fallback_url(eff_url)
        if corrente_url:
            async with session.get(corrente_url) as resp3:
                if resp3.status < 400:
                    html3 = await resp3.text(errors="replace")
                    if html3 and "albo_dettagli" in html3.lower():
                        return html3, str(resp3.url)
                    csrf3 = _extract_openweb_csrf_token(html3)
                    if csrf3:
                        csrf3_url = _build_openweb_csrf_url(corrente_url, csrf3)
                        async with session.get(csrf3_url) as resp3b:
                            if resp3b.status < 400:
                                html3b = await resp3b.text(errors="replace")
                                if html3b and "albo_dettagli" in html3b.lower():
                                    return html3b, str(resp3b.url)

    # 3. Halleyweb mc_p_ricerca.php: se l'albo corrente è vuoto, prova Storico (`sto=1`), poi gridev, poi ZF
    if "halleyweb.com" in eff_url.lower() and "mc_p_ricerca" in eff_url.lower() and "mc_p_dettaglio" not in html.lower():
        if "sto=1" not in eff_url.lower():
            sto_url = up.urljoin(eff_url, "mc_p_ricerca.php?servizio=&sto=1")
            try:
                async with session.get(sto_url) as r_sto:
                    if r_sto.status < 400:
                        h_sto = await r_sto.text(errors="replace")
                        if h_sto and "mc_p_dettaglio" in h_sto.lower():
                            return h_sto, str(r_sto.url)
            except Exception:
                pass
        for grid_rel in ("mc_gridev_messi_datigrid.php?x=", "mc_gridev_messi_datigrid.php?sto=1&x="):
            grid_url = up.urljoin(eff_url, grid_rel)
            try:
                async with session.get(grid_url) as r_grid:
                    if r_grid.status < 400:
                        g_txt = await r_grid.text(errors="replace")
                        if g_txt and "<row" in g_txt.lower():
                            return g_txt, str(r_grid.url)
            except Exception:
                continue
        zf_url = _halleyweb_zf_fallback_url(eff_url, html)
        if zf_url:
            try:
                async with session.get(zf_url) as resp_zf:
                    if resp_zf.status < 400:
                        html_zf = await resp_zf.text(errors="replace")
                        if html_zf:
                            return html_zf, str(resp_zf.url)
            except Exception:
                pass

    return html, eff_url


async def _default_http_fetch_with_url(
    url: str,
    timeout: float = 20.0,
    session: Any = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> tuple[str, str]:
    """Fetcher HTTP asincrono che restituisce `(html_o_xml, effective_url)`."""
    headers = {
        "User-Agent": (
            "AlboPretorioRegTechBot/2.0 "
            "(Osservatorio Territoriale Trasparenza PA; +https://github.com/pietroscik/albo-pretorio-audit-delivery)"
        )
    }

    try:
        import aiohttp

        if session is not None:
            return await _fetch_aiohttp_with_url(
                url, session, timeout=timeout, date_from=date_from, date_to=date_to
            )
        client_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=client_timeout, headers=headers) as own_session:
            return await _fetch_aiohttp_with_url(
                url, own_session, timeout=timeout, date_from=date_from, date_to=date_to
            )
    except ImportError:
        import http.cookiejar

        def _sync_get() -> tuple[str, str]:
            cj = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
            url_low = (url or "").lower()
            is_openweb = ("openweb" in url_low or "albo_pretorio_full" in url_low) and "csrf=" not in url_low

            if "halleyweb.com" in url_low and "mc_gridev_messi.php" in url_low:
                for grid_rel in ("mc_gridev_messi_datigrid.php?x=", "mc_gridev_messi_datigrid.php?sto=1&x="):
                    grid_url = up.urljoin(url, grid_rel)
                    try:
                        with opener.open(urllib.request.Request(grid_url, headers=headers), timeout=timeout) as rg:
                            gt = rg.read().decode("utf-8", errors="replace")
                            if gt and "<row" in gt.lower():
                                return gt, rg.geturl()
                    except Exception:
                        continue

            req = urllib.request.Request(url, headers=headers)
            with opener.open(req, timeout=timeout) as resp:
                html = resp.read().decode("utf-8", errors="replace")
                eff_url = resp.geturl()

            if is_openweb and "albo_dettagli" not in html.lower():
                csrf = _extract_openweb_csrf_token(html)
                if csrf:
                    csrf_url = _build_openweb_csrf_url(eff_url, csrf)
                    try:
                        with opener.open(urllib.request.Request(csrf_url, headers=headers), timeout=timeout) as r2:
                            h2 = r2.read().decode("utf-8", errors="replace")
                            if h2 and "albo_dettagli" in h2.lower():
                                return h2, r2.geturl()
                    except Exception:
                        pass
                corrente_url = _openweb_corrente_fallback_url(eff_url)
                if corrente_url:
                    try:
                        with opener.open(urllib.request.Request(corrente_url, headers=headers), timeout=timeout) as r3:
                            h3 = r3.read().decode("utf-8", errors="replace")
                            if h3 and "albo_dettagli" in h3.lower():
                                return h3, r3.geturl()
                    except Exception:
                        pass

            if "halleyweb.com" in eff_url.lower() and "mc_p_ricerca" in eff_url.lower() and "mc_p_dettaglio" not in html.lower():
                if "sto=1" not in eff_url.lower():
                    try:
                        sto_url = up.urljoin(eff_url, "mc_p_ricerca.php?servizio=&sto=1")
                        with opener.open(urllib.request.Request(sto_url, headers=headers), timeout=timeout) as rs:
                            hs = rs.read().decode("utf-8", errors="replace")
                            if hs and "mc_p_dettaglio" in hs.lower():
                                return hs, rs.geturl()
                    except Exception:
                        pass
                zf_url = _halleyweb_zf_fallback_url(eff_url, html)
                if zf_url:
                    try:
                        with opener.open(urllib.request.Request(zf_url, headers=headers), timeout=timeout) as rzf:
                            hzf = rzf.read().decode("utf-8", errors="replace")
                            if hzf:
                                return hzf, rzf.geturl()
                    except Exception:
                        pass
            return html, eff_url

        return await asyncio.to_thread(_sync_get)


async def _default_http_fetch(url: str, timeout: float = 20.0) -> str:
    """Wrapper retrocompatibile che restituisce solo il corpo HTML/XML."""
    html, _ = await _default_http_fetch_with_url(url, timeout=timeout)
    return html


class Level0Harvester:
    """Harvester asincrono multi-comune per la raccolta delta dei soli metadati."""

    def __init__(
        self,
        store: TerritorialStore,
        max_concurrency: int = 50,
        delay_per_domain: float = 1.0,
        timeout: float = 20.0,
        max_pages: int = 1,
        include_storico: bool = False,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        fetcher: Optional[AsyncFetcher] = None,
    ) -> None:
        self.store = store
        self.max_concurrency = max(1, int(max_concurrency))
        self.rate_limiter = PerDomainRateLimiter(delay_per_domain=delay_per_domain)
        self.timeout = float(timeout)
        self.max_pages = max(1, int(max_pages))
        self.include_storico = bool(include_storico)
        self.date_from = (date_from or "").strip() or None
        self.date_to = (date_to or "").strip() or None
        self.fetcher = fetcher

    async def _fetch(self, url: str) -> str:
        await self.rate_limiter.acquire(url)
        if self.fetcher is not None:
            return await self.fetcher(url)
        return await _default_http_fetch(url, timeout=self.timeout)

    async def _fetch_with_url(self, url: str, session: Any = None) -> tuple[str, str]:
        await self.rate_limiter.acquire(url)
        if self.fetcher is not None:
            return await self.fetcher(url), url
        return await _default_http_fetch_with_url(
            url,
            timeout=self.timeout,
            session=session,
            date_from=self.date_from,
            date_to=self.date_to,
        )

    async def _harvest_one(
        self,
        target: ComuneTarget,
        semaphore: asyncio.Semaphore,
    ) -> Dict[str, Any]:
        async with semaphore:
            try:
                raw_items: List[Dict[str, Any]] = []
                visited_urls = set()

                base_seed = _apply_date_range_to_seed_url(
                    target.url_albo_pretorio,
                    date_from=self.date_from,
                    date_to=self.date_to,
                )
                seed_urls: List[str] = [base_seed]
                if (self.include_storico or self.date_from or self.date_to) and target.url_albo_pretorio:
                    u_low = target.url_albo_pretorio.lower()
                    if "halleyweb.com" in u_low and "mc_p_ricerca" in u_low and "sto=1" not in u_low:
                        sto_seed = _apply_date_range_to_seed_url(
                            up.urljoin(target.url_albo_pretorio, "mc_p_ricerca.php?servizio=&sto=1"),
                            date_from=self.date_from,
                            date_to=self.date_to,
                        )
                        if sto_seed not in seed_urls:
                            seed_urls.append(sto_seed)
                    elif "halleyweb.com" in u_low and "mc_gridev_messi" in u_low:
                        seed_urls.append(up.urljoin(target.url_albo_pretorio, "mc_gridev_messi_datigrid.php?sto=1&x="))
                    elif "halleyweb.com" in u_low and "/atti-amministrativi/determine" in u_low:
                        seed_urls.append(target.url_albo_pretorio.replace("/determine", "/delibere"))
                        seed_urls.append(
                            target.url_albo_pretorio.replace("/atti-amministrativi/determine", "/bandi-di-gara")
                        )

                aio_session = None
                if self.fetcher is None:
                    try:
                        import aiohttp

                        aio_session = aiohttp.ClientSession(
                            timeout=aiohttp.ClientTimeout(total=self.timeout),
                            headers={
                                "User-Agent": (
                                    "AlboPretorioRegTechBot/2.0 "
                                    "(Osservatorio Territoriale Trasparenza PA; "
                                    "+https://github.com/pietroscik/albo-pretorio-audit-delivery)"
                                )
                            },
                        )
                    except ImportError:
                        aio_session = None

                try:
                    for seed_idx, seed_url in enumerate(seed_urls):
                        current_url: Optional[str] = seed_url
                        for page_idx in range(self.max_pages):
                            if not current_url or current_url in visited_urls:
                                break
                            visited_urls.add(current_url)
                            try:
                                html, eff_url = await self._fetch_with_url(current_url, session=aio_session)
                            except Exception:
                                if seed_idx == 0 and page_idx == 0:
                                    raise
                                break
                            visited_urls.add(eff_url)
                            page_items, next_url = _parse_metadata_and_next(html, eff_url)
                            if not page_items and page_idx > 0:
                                break
                            raw_items.extend(page_items)
                            current_url = next_url
                finally:
                    if aio_session is not None:
                        await aio_session.close()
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
