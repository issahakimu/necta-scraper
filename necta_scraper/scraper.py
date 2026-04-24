"""
scraper.py — Async bulk scraping engine.

Core optimisation: NECTA publishes ONE HTML page per school per year,
containing ALL students from that school.  For N student index numbers
from K unique schools, we only make K HTTP requests instead of N.

For 200,000 students spread across ~4,000 schools that is a ~50× reduction
in network calls before even counting concurrency benefits.
"""

import asyncio
import logging
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

import aiohttp
from tqdm.asyncio import tqdm

from .parser import parse_school_page
from .utils import get_urls, parse_index_number

logger = logging.getLogger(__name__)

# Status constants
STATUS_FOUND     = "found"
STATUS_NOT_FOUND = "not_found"
STATUS_ERROR     = "error"
STATUS_INVALID   = "invalid"


class NectaScraper:
    """
    Async bulk scraper for NECTA CSEE results.

    Usage:
        scraper = NectaScraper(concurrency=30)
        results = asyncio.run(scraper.scrape_all(index_numbers))
    """

    def __init__(
        self,
        concurrency: int = 30,
        retries: int = 3,
        timeout: int = 30,
    ):
        """
        Args:
            concurrency: Max simultaneous HTTP connections.
                         Start low (10–20) to avoid triggering NECTA rate limits.
            retries:     How many times to retry a failed request.
            timeout:     Per-request timeout in seconds.
        """
        self.concurrency = concurrency
        self.retries = retries
        self.timeout = timeout

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def scrape_all(self, index_numbers: List[str]) -> List[dict]:
        """
        Scrape results for a list of NECTA CSEE index numbers.

        Returns a list of result dicts in the SAME ORDER as the input list.
        Each dict always contains:
            index_number, status

        On success (status="found") also:
            gender, division, points, subjects_grades (dict),
            school_name, source

        On failure:
            error, source (where applicable)
        """
        # ── Phase 1: parse & validate all index numbers ─────────────────
        parsed_map: Dict[str, Tuple[str, str, int]] = {}   # idx → (school, num, year)
        error_map:  Dict[str, dict]                 = {}   # idx → error result
        school_to_indices: Dict[Tuple, List[str]]   = defaultdict(list)

        for idx in index_numbers:
            result = parse_index_number(idx)
            if result is None:
                error_map[idx] = self._make_error(idx, STATUS_INVALID, "Invalid index number")
            else:
                school_code, student_num, year = result
                parsed_map[idx] = result
                school_to_indices[(school_code, year)].append(idx)

        # ── Phase 2: fetch unique school pages concurrently ──────────────
        unique_schools = list(school_to_indices.keys())
        logger.info(
            f"{len(index_numbers):,} index numbers → "
            f"{len(unique_schools):,} unique school pages to fetch"
        )

        school_cache: Dict[Tuple, Optional[Dict]] = {}   # (school, year) → parsed data

        sem = asyncio.Semaphore(self.concurrency)
        connector = aiohttp.TCPConnector(limit=self.concurrency, limit_per_host=10)
        timeout_cfg = aiohttp.ClientTimeout(total=self.timeout)

        async with aiohttp.ClientSession(
            connector=connector,
            timeout=timeout_cfg,
            headers={"User-Agent": "Mozilla/5.0 (compatible; NectaScraper/1.0)"},
        ) as session:
            tasks = []
            for school_code, year in unique_schools:
                url = get_urls(year, school_code)[0] # Primary URL
                tasks.append(self._fetch_school(session, sem, url, year, school_code))

            for coro in tqdm(
                asyncio.as_completed(tasks),
                total=len(tasks),
                desc="Fetching school pages",
                unit="page",
            ):
                key, data = await coro
                school_cache[key] = data

            # ── Phase 3: look up each student in the cached page data ────────
            final_results: List[dict] = []

            for idx in index_numbers:
                # Was this index invalid?
                if idx in error_map:
                    final_results.append(error_map[idx])
                    continue

                school_code, student_num, year = parsed_map[idx]
                key = (school_code, year)
                url = get_urls(year, school_code)[0] # Primary source identifier
                lookup_key = f"{school_code}/{student_num}"

                page_data = school_cache.get(key)
                if page_data and lookup_key in page_data:
                    student = page_data[lookup_key]
                    final_results.append({
                        "index_number":   idx,
                        "status":         STATUS_FOUND,
                        "gender":         student["gender"],
                        "division":       student["division"],
                        "points":         student["points"],
                        "school_name":    student["school_name"],
                        "subjects_grades": student["subjects_grades"],
                        "source":         url,
                    })
                else:
                    # Mark temporarily as missing, we will fallback!
                    final_results.append({
                        "index_number": idx,
                        "status":       STATUS_NOT_FOUND if page_data else STATUS_ERROR,
                        "error":        "Missing from primary source" if page_data else "Primary fetch failed",
                        "_temp":        True # Internal flag to mark for fallback
                    })

            # ── Phase 4: Fallback pass for missing limits ────────
            missing_indices = [r["index_number"] for r in final_results if r.get("_temp")]

            if missing_indices:
                fallback_cache: Dict[Tuple[str, int], dict] = {}
                fallback_unique_schools = {
                    (parsed_map[idx][0], parsed_map[idx][2]) for idx in missing_indices
                }

                fallback_tasks = []
                for school_code, year in fallback_unique_schools:
                    urls = get_urls(year, school_code)
                    if len(urls) > 1:
                        fallback_tasks.append(self._fetch_school(session, sem, urls[1], year, school_code))

                if fallback_tasks:
                    for coro in tqdm(
                        asyncio.as_completed(fallback_tasks),
                        total=len(fallback_tasks),
                        desc="Fetching missing fallbacks",
                        unit="page",
                    ):
                        key, data = await coro
                        fallback_cache[key] = data

                # Remap the missing students
                for result in final_results:
                    if not result.get("_temp"): continue

                    idx = result["index_number"]
                    school_code, student_num, year = parsed_map[idx]
                    key = (school_code, year)
                    urls = get_urls(year, school_code)
                    second_url = urls[1] if len(urls) > 1 else urls[0]
                    lookup_key = f"{school_code}/{student_num}"

                    page_data = fallback_cache.get(key)
                    if page_data and lookup_key in page_data:
                        student = page_data[lookup_key]
                        result.update({
                            "status":         STATUS_FOUND,
                            "gender":         student["gender"],
                            "division":       student["division"],
                            "points":         student["points"],
                            "school_name":    student["school_name"],
                            "subjects_grades": student["subjects_grades"],
                            "source":         second_url,
                            "error":          "",
                        })
                    else:
                        # Permanently missing after fallback
                        result["source"] = second_url
                        result["error"]  = "Not found on both official and fallback mirrors" if result["status"] == STATUS_NOT_FOUND else "Network failure across all mirrors"

                    del result["_temp"] # clean up

            found  = sum(1 for r in final_results if r["status"] == STATUS_FOUND)
            nf     = sum(1 for r in final_results if r["status"] == STATUS_NOT_FOUND)
            errors = sum(1 for r in final_results if r["status"] in (STATUS_ERROR, STATUS_INVALID))
            logger.info(f"Done — found: {found:,}  not_found: {nf:,}  errors: {errors:,}")

        return final_results

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _fetch_school(
        self,
        session: aiohttp.ClientSession,
        sem: asyncio.Semaphore,
        url: str,
        year: int,
        school_code: str,
    ) -> Tuple[Tuple, Optional[Dict]]:
        """
        Fetch and parse a single school results page.
        """
        key = (school_code, year)
        rate_limit_hits = 0
        attempt = 0

        while attempt < self.retries:
            # ── Acquire semaphore freshly before each attempt ────────────
            async with sem:
                sleep_for: float = 0.0         # seconds to sleep AFTER releasing sem
                should_retry: bool = True       # False → don't count as an attempt

                try:
                    async with session.get(url) as response:

                        # ── 404: school page simply doesn't exist ────────
                        if response.status == 404:
                            logger.debug(f"404 — school page not found: {url}")
                            return key, {}

                        # ── 429: rate-limited — back off, don't burn a retry
                        if response.status == 429:
                            retry_after = float(
                                response.headers.get("Retry-After", 2 ** (rate_limit_hits + 2))
                            )
                            logger.warning(
                                f"Rate-limited ({url}). "
                                f"Waiting {retry_after:.0f}s (hit #{rate_limit_hits + 1})"
                            )
                            sleep_for    = retry_after
                            should_retry = False    # don't count against attempt budget
                            rate_limit_hits += 1

                        # ── 5xx: transient server error ──────────────────
                        elif response.status >= 500:
                            sleep_for = 2.0 ** attempt
                            logger.warning(
                                f"Server error {response.status} for {url}. "
                                f"Retry in {sleep_for:.0f}s (attempt {attempt + 1}/{self.retries})"
                            )

                        # ── Success ──────────────────────────────────────
                        else:
                            raw = await response.read()
                            try:
                                html = raw.decode("utf-8")
                            except UnicodeDecodeError:
                                html = raw.decode("latin-1", errors="replace")

                            try:
                                data = parse_school_page(html, year, school_code)
                            except Exception as parse_exc:
                                logger.error(
                                    f"HTML parse failed for {url}: {parse_exc}",
                                    exc_info=True,
                                )
                                return key, None   # Malformed page — no point retrying

                            return key, data       # ✅ success

                except asyncio.TimeoutError:
                    sleep_for = 2.0 ** attempt
                    logger.warning(
                        f"Timeout for {url} "
                        f"(attempt {attempt + 1}/{self.retries}). Retry in {sleep_for:.0f}s"
                    )

                except aiohttp.ClientError as exc:
                    sleep_for = 2.0 ** attempt
                    logger.warning(
                        f"Network error for {url}: {exc} "
                        f"(attempt {attempt + 1}/{self.retries}). Retry in {sleep_for:.0f}s"
                    )

                except Exception as exc:
                    # Unexpected — log and abort (no point retrying unknown errors)
                    logger.error(f"Unexpected error for {url}: {exc}", exc_info=True)
                    return key, None

            # ── Semaphore released — safe to sleep now ───────────────────
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)

            if should_retry:
                attempt += 1    # only advance attempt counter on "real" failures

        logger.error(f"Failed to fetch {url} after {self.retries} retries")
        return key, {}

    @staticmethod
    def _make_error(
        index_number: str,
        status: str,
        message: str,
        source: str = "",
    ) -> dict:
        return {
            "index_number": index_number,
            "status":       status,
            "error":        message,
            "source":       source,
            "gender":       "",
            "division":     "",
            "points":       "",
            "school_name":  "",
            "subjects_grades": {},
        }
