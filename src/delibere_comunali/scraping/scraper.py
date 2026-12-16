"""
Modulo di compatibilità — re-esporta il 100% dell'API pubblica dello scraper
dai moduli canonici (`new_albo_scraper`, `models`, `parsers`, `utils`).

Usare direttamente i moduli dedicati sotto `delibere_comunali.scraping.*`.
"""

import warnings

warnings.warn(
    "delibere_comunali.scraping.scraper è deprecato: usare delibere_comunali.scraping.new_albo_scraper, models, parsers, utils.",
    DeprecationWarning,
    stacklevel=2,
)

from delibere_comunali.scraping.models import AlboItem  # noqa: F401
from delibere_comunali.scraping.new_albo_scraper import (  # noqa: F401
    AlboScraper,
    build_parser,
    main,
)
from delibere_comunali.scraping.parsers import (  # noqa: F401
    guess_next_url,
    parse_detail_page,
    parse_list_page,
)
from delibere_comunali.scraping.utils import (  # noqa: F401
    can_fetch,
    compact_text,
    encode_query,
    ensure_dir,
    extract_csrf,
    infer_date,
    infer_number,
    infer_tipologia_from_filename,
    infer_tipologia_from_oggetto,
    infer_tipologia_from_url,
    load_robots_allow,
    looks_like_attachment,
    metadata_key,
    page_url,
    parse_date,
    polite_sleep,
    slugify,
    url_doc_name,
    within_dates,
)
