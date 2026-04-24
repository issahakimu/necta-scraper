"""
NECTA Results Scraper — Python Edition
Async bulk scraper for the National Examinations Council of Tanzania results.
"""

from .scraper import NectaScraper
from .parser import parse_school_page
from .utils import parse_index_number, get_urls

__all__ = [
    "NectaScraper",
    "parse_school_page",
    "parse_index_number",
    "get_urls",
]
__version__ = "1.0.0"
