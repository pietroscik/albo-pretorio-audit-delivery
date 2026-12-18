"""
Adattatore per il sistema Halleyweb (AgID-compliant).
Implementa un'architettura ibrida per ottimizzare prestazioni e scalabilità.
"""
import asyncio
import re
from typing import Optional, List, Dict, Any, Tuple
from pathlib import Path
import tempfile
import time

try:
    from playwright.async_api import async_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

from .base_adapter import BaseAdapter
from bs4 import BeautifulSoup
import requests
import urllib.parse as up

from ..models import AlboItem
from ..utils import looks_like_attachment, url_doc_name


class HalleyAdapter(BaseAdapter):
    """
    Adattatore intelligente per Halleyweb che implementa:
    - Fase 1: Ricerca metadati con requests
    - Fase 2: Download mirato con Playwright
    - Gestione contesti browser ottimizzata
    - Sniffing della rete invece di DOM clicking
    """
    
    def __init__(self, timeout: int = 30000, max_concurrent_downloads: int = 1):
        super().__init__(timeout=timeout, max_retries=3)
        self.max_concurrent_downloads = max_concurrent_downloads
        self.browser_instance = None
        self.browser_context = None
        self.download_count = 0
        self.max_downloads_per_session = 50  # Reset browser ogni 50 download
        
        # Cache per rilevamento automatico
        self.platform_cache: Dict[str, bool] = {}
        
    async def initialize_browser(self):
        """Inizializza l'istanza del browser una sola volta (chiude pulito se il binario manca)."""
        if not PLAYWRIGHT_AVAILABLE or getattr(self, "_playwright_disabled", False):
            raise RuntimeError("Playwright non disponibile")

        if self.browser_instance is None:
            pw = await async_playwright().start()
            try:
                self.browser_instance = await pw.chromium.launch(headless=True)
                self.playwright = pw
            except Exception:
                self._playwright_disabled = True
                try:
                    await pw.stop()
                except Exception:
                    pass
                raise

        if self.browser_context is None:
            self.browser_context = await self.browser_instance.new_context(accept_downloads=True)
    
    async def cleanup_browser(self):
        """Pulisce le risorse del browser"""
        if self.browser_context:
            await self.browser_context.close()
            self.browser_context = None
        # Non chiudiamo il browser qui, lo teniamo vivo per riutilizzo
        
    async def reset_browser_if_needed(self):
        """Resetta il browser se abbiamo superato il limite di download"""
        self.download_count += 1
        if self.download_count >= self.max_downloads_per_session:
            if self.browser_context:
                await self.browser_context.close()
            if self.browser_instance:
                await self.browser_instance.close()
            self.browser_instance = None
            self.browser_context = None
            self.download_count = 0
            await self.initialize_browser()
    
    def is_halleyweb_url(self, url: str) -> bool:
        """Rileva automaticamente se un URL appartiene a Halleyweb"""
        cache_key = url.split('/')[2]  # Dominio
        if cache_key in self.platform_cache:
            return self.platform_cache[cache_key]
        
        # Ricerca pattern comuni di Halleyweb
        is_halley = 'halleyweb' in url.lower() or any(pattern in url.lower() for pattern in [
            '/mc/', '/halley/', 'c064103', 'halleyweb.com'
        ])
        
        # Ricerca anche nell'HTML della homepage per caratteristiche Halleyweb
        if not is_halley:
            try:
                response = requests.head(url, timeout=min(self.timeout//1000, 10))
                # Cerca header o contenuti che indicano Halleyweb
                server_header = response.headers.get('Server', '').lower()
                if 'halley' in server_header:
                    is_halley = True
                else:
                    # Fai una breve richiesta GET per cercare caratteristiche Halleyweb
                    response = requests.get(url, timeout=min(self.timeout//1000, 5))
                    content_lower = response.text.lower()[:5000]  # Solo primi 5KB per velocità
                    halley_indicators = [
                        'halleyweb', 'halley informatica', 'c064103',
                        'mc_p_ricerca', 'mc_p_dettaglio', 'getdoc'
                    ]
                    is_halley = any(indicator in content_lower for indicator in halley_indicators)
            except:
                # Se fallisce, torna a pattern URL
                pass
        
        self.platform_cache[cache_key] = is_halley
        return is_halley
    
    def scrape_metadata(self, url: str, html: Optional[str] = None) -> Tuple[List[AlboItem], Optional[str]]:
        """
        Implementa lo scraping dei metadati per Halleyweb/OpenWeb.
        Usa il metodo veloce basato su requests (o l'HTML già scaricato).
        """
        return self.scrape_metadata_with_requests(url, html=html)

    def scrape_metadata_with_requests(
        self, url: str, html: Optional[str] = None
    ) -> Tuple[List[AlboItem], Optional[str]]:
        """
        Fase 1: Ricerca metadati usando requests (molto più veloce) e parser indurito anti-rumore.
        """
        try:
            if html is None:
                response = requests.get(url, timeout=max(5, self.timeout // 1000))
                response.raise_for_status()
                html = response.text

            from ..parsers import parse_list_page

            items, next_link = parse_list_page(html, url)
            return items, next_link
        except Exception as e:
            print(f"Errore nello scraping metadati con requests: {e}")
            return [], None
    
    async def download_attachment_with_playwright(self, url: str, download_dir: str) -> List[str]:
        """
        Fase 2: Download mirato usando Playwright con network sniffing
        """
        if not PLAYWRIGHT_AVAILABLE:
            return []
        
        downloaded_files = []
        
        try:
            await self.initialize_browser()
            page = await self.browser_context.new_page()
            page.set_default_timeout(self.timeout)
            
            # Naviga alla pagina di dettaglio
            await page.goto(url, wait_until="networkidle")
            
            # Logica specifica per Halleyweb: gestisce i popup JS per il download
            # es: <a href="javascript:void(0);" onclick="window.open('mc_attachment.php?mc=14702');">
            attachment_links = await page.query_selector_all("a[onclick*='mc_attachment.php'], a[onclick*='getdoc']")

            for link in attachment_links:
                try:
                    # Ascolta l'evento popup che viene scatenato da window.open
                    async with self.browser_context.expect_page() as popup_info:
                        await link.click(force=True)
                    
                    popup = await popup_info.value
                    await popup.wait_for_load_state("domcontentloaded", timeout=15000)

                    # Il popup stesso potrebbe essere il file o potrebbe innescare un download.
                    try:
                        # Attendi un download sulla pagina popup
                        async with popup.expect_download(timeout=15000) as download_info:
                            await popup.wait_for_timeout(3000) # Attendi che il JS/redirect inneschi il download

                        download = await download_info.value
                        filename = download.suggested_filename or f"attachment_{int(time.time())}.pdf"
                        filename = re.sub(r'[<>:"/\\|?*]', '_', filename)
                        
                        filepath = Path(download_dir) / filename
                        await download.save_as(str(filepath))
                        downloaded_files.append(str(filepath))
                    except Exception:
                        # Se expect_download fallisce, il contenuto del popup potrebbe essere il file.
                        # Questo accade se il server risponde con Content-Type: application/pdf
                        # ma senza Content-Disposition: attachment.
                        if 'pdf' in popup.url.lower() or 'p7m' in popup.url.lower():
                            response = await popup.context.request.get(popup.url)
                            body = await response.body()
                            filename = Path(up.urlparse(popup.url).path).name or f"attachment_{int(time.time())}.pdf"
                            filepath = Path(download_dir) / filename
                            filepath.write_bytes(body)
                            downloaded_files.append(str(filepath))
                    finally:
                        await popup.close()
                except Exception as e:
                    print(f"Warning: Failed to handle Halley popup: {e}")
                    continue

            await page.close()
            
            # Resetta il browser se necessario
            await self.reset_browser_if_needed()
            
        except Exception as e:
            print(f"Errore nel download con Playwright: {e}")
        
        return downloaded_files
    
    def parse_detail_page_with_requests(self, html: str, base_url: str) -> Tuple[Optional[str], Optional[str], List[str]]:
        """
        Parsing della pagina di dettaglio usando solo requests/BeautifulSoup
        Estrae allegati cercando pattern Halleyweb specifici
        """
        soup = BeautifulSoup(html, "html.parser")
        text = " ".join(soup.get_text(separator=" | ").split())

        # Estrai oggetto e ufficio
        ogg = None
        uff = None
        
        # Cerca pattern comuni in Halleyweb
        ogg_match = re.search(r"\b(?:oggetto|titolo)\b\s*[:|]\s*(.+?)(?=\s*\|\s*(?:ufficio|settore|area|allegati?|pubblicazione|numero)\b|\s*$)", text, re.I)
        if ogg_match:
            ogg = ogg_match.group(1).strip(" :-|")
        
        uff_match = re.search(r"\b(?:ufficio|settore|area)\b\s*[:|]\s*(.+?)(?=\s*\|\s*(?:oggetto|titolo|allegati?|pubblicazione|numero)\b|\s*$)", text, re.I)
        if uff_match:
            uff = uff_match.group(1).strip(" :-|")

        allegati = []
        
        # Cerca link specifici di Halleyweb / OpenWeb che potrebbero essere allegati
        for a in soup.find_all("a", href=True):
            href = a["href"]
            href_low = href.lower()
            label = " ".join(a.get_text().split())

            # Salta le pagine informative OpenWeb (&info) che restituiscono HTML invece del PDF
            if "doc.php" in href_low and "&info" in href_low:
                continue

            if looks_like_attachment(href, label) or "doc.php" in href_low:
                allegati.append(up.urljoin(base_url, href))
            elif 'halleyweb' in base_url.lower():
                if any(keyword in label.lower() for keyword in ['documento', 'allegato', 'scarica', 'pdf']):
                    allegati.append(up.urljoin(base_url, href))
                elif 'javascript:' in href_low:
                    onclick = a.get('onclick', '')
                    if onclick:
                        matches = re.findall(r"['\"]([^'\"]*(?:getdoc|mc_attachment|download|pdf)[^'\"]*\.(?:php|pdf|doc|docx|zip|p7m))['\"]", onclick, re.I)
                        for match in matches:
                            allegati.append(up.urljoin(base_url, match))

        # Rimuovi duplicati
        seen = set()
        unique_allegati = []
        for url in allegati:
            if url not in seen:
                seen.add(url)
                unique_allegati.append(url)

        return ogg, uff, unique_allegati

    def parse_detail_page(self, html: str, base_url: str) -> Tuple[Optional[str], Optional[str], List[str]]:
        """Alias pubblico per `parse_detail_page_with_requests`."""
        return self.parse_detail_page_with_requests(html, base_url)

    async def scrape_details_and_download(
        self,
        item: AlboItem,
        download_dir: str,
    ) -> Tuple[AlboItem, List[str]]:
        """
        Recupera i dettagli dell'atto (`oggetto`, `ufficio`, `allegati`) e scarica
        gli allegati in `download_dir` (prima via HTTP diretto per OpenWeb, poi
        fallback Playwright per popup JS Halleyweb).
        """
        out_path = Path(download_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        downloaded_files: List[str] = []

        if not item.dettaglio_url:
            return item, downloaded_files

        # 1. Fase veloce via HTTP con sessione/cookie (OpenWeb / link diretti + pagina intermedia "Scarica")
        try:
            if not hasattr(self, "_http_session"):
                self._http_session = requests.Session()
            sess = self._http_session
            timeout_s = max(15, self.timeout // 1000)

            resp = await asyncio.to_thread(sess.get, item.dettaglio_url, timeout=timeout_s)
            if resp.ok:
                ogg, uff, allegati = self.parse_detail_page_with_requests(resp.text, item.dettaglio_url)
                item.oggetto = ogg or item.oggetto
                item.ufficio = uff or item.ufficio
                item.allegati = allegati

                for idx, att_url in enumerate(allegati, start=1):
                    try:
                        att_resp = await asyncio.to_thread(sess.get, att_url, timeout=timeout_s)
                        if not att_resp.ok:
                            continue
                        body = att_resp.content
                        final_resp = att_resp
                        head_low = body[:1500].lstrip().lower()
                        is_html = (
                            head_low.startswith(b"<!doctype html")
                            or head_low.startswith(b"<html")
                            or b"var openweb_csrf" in head_low
                        )
                        if is_html:
                            from delibere_comunali.ingestion.level1_worker import (
                                _extract_pdf_urls_from_detail_html,
                            )

                            nested = _extract_pdf_urls_from_detail_html(body, att_resp.url or att_url)
                            resolved_body = None
                            for cand in nested[:3]:
                                r2 = await asyncio.to_thread(sess.get, cand, timeout=timeout_s)
                                if r2.ok and r2.content[:1024].lstrip().startswith(b"%PDF-"):
                                    resolved_body = r2.content
                                    final_resp = r2
                                    att_url = cand
                                    break
                            if resolved_body is None:
                                continue
                            body = resolved_body

                        # Ricava nome file reale da Content-Disposition se presente (es. OpenWeb doc.php)
                        fname = ""
                        cd = final_resp.headers.get("Content-Disposition", "")
                        m_cd = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', cd, re.I)
                        if m_cd:
                            fname = up.unquote(m_cd.group(1).strip())
                        if not fname or fname.lower() in ("doc.php", "getdoc.php", "mc_attachment.php"):
                            m_id = re.search(r"id=(\d+)", item.dettaglio_url)
                            act_id = m_id.group(1) if m_id else "atto"
                            fname = f"atto_{act_id}_{idx}.pdf"
                        fname = re.sub(r'[<>:"/\\|?*]', "_", fname)
                        if not fname.lower().endswith((".pdf", ".p7m")):
                            fname += ".pdf"
                        fpath = out_path / fname
                        fpath.write_bytes(body)
                        downloaded_files.append(str(fpath))
                    except Exception:
                        continue
        except Exception:
            pass

        # 2. Fallback Playwright solo se HTTP non ha scaricato nulla e Playwright è realmente disponibile
        if not downloaded_files and PLAYWRIGHT_AVAILABLE and not getattr(self, "_playwright_disabled", False):
            try:
                downloaded_files = await self.download_attachment_with_playwright(
                    item.dettaglio_url, download_dir
                )
            except Exception:
                pass

        return item, downloaded_files

    async def close(self):
        """Chiude tutte le risorse del browser"""
        if self.browser_context:
            await self.browser_context.close()
        if self.browser_instance:
            await self.browser_instance.close()
        if hasattr(self, 'playwright'):
            await self.playwright.stop()


# Funzione factory per rilevamento automatico
def create_halley_adapter_if_needed(url: str) -> Optional['HalleyAdapter']:
    """
    Factory che restituisce un HalleyAdapter se il sito è Halleyweb, altrimenti None
    """
    adapter = HalleyAdapter()
    if adapter.is_halleyweb_url(url):
        return adapter
    else:
        # Cleanup se abbiamo creato un'istanza per il check
        # (in realtà non abbiamo ancora inizializzato il browser in is_halleyweb_url)
        return None