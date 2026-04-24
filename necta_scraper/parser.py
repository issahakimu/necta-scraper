"""
parser.py — HTML parsing logic for NECTA result pages.

Each school result page is a single .htm file containing a table of all
students from that school for that examination year.  The table structure
changed slightly between years:

  2015–2018 : results are in the FIRST table  (index 0)
  2019–2025 : results are in the THIRD table  (index 2)

Row columns (all years):
  td[0] = examination number  e.g. "s1832/0036"
  td[1] = gender              "M" or "F"
  td[2] = points              e.g. "19"
  td[3] = division            "I", "II", "III", "IV", "0" (fail)
  td[4] = subject results     e.g. "CIV - 'C' HIST - 'B' ..."
"""

import re
from typing import Dict, Optional
from bs4 import BeautifulSoup

# Matches subject-grade pairs such as:  CIV - 'C'   or   KISW-'A'   or   HIST - 'X'
# Grade can be any single uppercase letter (PHP uses [A-Z], not [A-F]).
# NECTA uses A-F grades normally, but 'X' or other codes can appear for absent students.
_SUBJECT_RE = re.compile(r"([A-Z]{2,6})\s*-\s*'([A-Z])'")


def parse_school_page(html: str, year: int, school_code: str) -> Dict[str, dict]:
    """
    Parse a NECTA school result page.

    Returns:
        dict mapping  "{school_code}/{student_number}" → result_dict

        result_dict keys:
            gender, points, division, subjects_grades (dict), school_name
    """
    soup = BeautifulSoup(html, "lxml")
    school_name = _extract_school_name(soup, school_code)
    table_index = 2 if year > 2018 else 0

    tables = soup.find_all("table")
    if not tables or table_index >= len(tables):
        # Fallback: try all tables until we find one with student data
        for tbl in tables:
            result = _parse_table(tbl, school_name)
            if result:
                return result
        return {}

    result = _parse_table(tables[table_index], school_name)
    # If the chosen table is empty, scan others (graceful fallback)
    if not result:
        for i, tbl in enumerate(tables):
            if i == table_index:
                continue
            result = _parse_table(tbl, school_name)
            if result:
                return result
    return result


def _parse_table(table, school_name: str) -> Dict[str, dict]:
    """Extract student records from a <table> element."""
    results: Dict[str, dict] = {}

    for tr in table.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 5:
            continue

        row = [td.get_text(" ", strip=True) for td in tds]

        # td[0] must look like  "s1234/0001"  or  "S1234/0001"
        exam_raw = row[0].strip().lower()
        if not re.match(r"^[qps]\d{4}/\d{4}$", exam_raw):
            continue

        subjects_grades = dict(_SUBJECT_RE.findall(row[4]))

        results[exam_raw] = {
            "gender":         row[1].strip(),
            "points":         row[2].strip(),
            "division":       row[3].strip(),
            "subjects_grades": subjects_grades,
            "school_name":    school_name,
        }

    return results


def _extract_school_name(soup: BeautifulSoup, school_code: str) -> str:
    """
    Extract the school name from the HTML.

    NECTA pages structure (2021–2025):
        p[0] = "CSEE 2024 EXAMINATION RESULTS"
        p[1] = "S1832 MKOHA SECONDARY SCHOOL"   ← school name here
        p[2] = "SEX"  (table heading)

    Older tetea.org pages may differ; we scan p[0]–p[3] and pick the one
    that contains the school code.
    """
    paragraphs = soup.find_all("p")
    code_upper = school_code.upper()

    # Prefer whichever paragraph starts with the school code
    for p in paragraphs[:6]:
        text = p.get_text(" ", strip=True)
        if text.upper().startswith(code_upper):
            # Remove the code prefix (exact word, not partial)
            text = re.sub(
                r"(?i)^" + re.escape(code_upper) + r"\b\s*",
                "",
                text,
            )
            return text.strip(" -:")

    # Fallback: try the page <title>
    title = soup.find("title")
    if title:
        return title.get_text(strip=True)
    return ""
