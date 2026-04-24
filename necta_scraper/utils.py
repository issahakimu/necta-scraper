"""
utils.py — Index number validation and URL construction.
"""

import re
import datetime
from typing import Optional, Tuple

# No hard-coded upper limit. Allows future years natively.

# Accepts:  S1832/0036/2024   or   S1832.0036.2024   (case-insensitive)
_INDEX_RE = re.compile(
    r"^([QPS]\d{4})[/.](\d{4})[/.](\d{4})$",
    re.IGNORECASE,
)


def parse_index_number(index: str) -> Optional[Tuple[str, str, int]]:
    """
    Parse and validate a NECTA CSEE index number.

    Returns:
        (school_code_lower, zero_padded_student_number, year)
        or None if the index number is invalid / unsupported year.

    Examples:
        "S1832/0036/2024" → ("s1832", "0036", 2024)
        "S1832.0036.2024" → ("s1832", "0036", 2024)
    """
    m = _INDEX_RE.match(index.strip())
    if not m:
        return None

    school_code = m.group(1).lower()
    student_num = m.group(2).zfill(4)   # ensure 4-digit zero-padded
    year = int(m.group(3))

    if year < 2000:
        return None  # We don't support years before internet records (or basically before 2015 officially)

    return school_code, student_num, year


def get_urls(year: int, school_code: str) -> list:
    """
    Build the NECTA result page URLs for a given school and year.
    Returns a list of URLs to attempt, ordered by likelihood.

    2015–2020 → maktaba.tetea.org (archived) is primary.
    2021+     → onlinesys.necta.go.tz (official) is primary.
    """
    school_code = school_code.lower()
    official = f"https://onlinesys.necta.go.tz/results/{year}/csee/results/{school_code}.htm"
    tetea = f"https://maktaba.tetea.org/exam-results/CSEE{year}/{school_code}.htm"
    
    if year <= 2020:
        return [tetea, official]
    else:
        return [official, tetea]
