#!/usr/bin/env python3
"""
main.py — CLI entry point for the NECTA Results Scraper.

Basic usage:
    python main.py students.csv

With options:
    python main.py students.csv \\
        --output results.csv \\
        --column index_number \\
        --concurrency 20 \\
        --subjects-as-json \\
        --resume

Output columns (default):
    All original CSV columns  +  status, gender, division, points,
    school_name, source, error, <one column per subject grade>

Output columns (--subjects-as-json):
    All original CSV columns  +  status, gender, division, points,
    school_name, source, error, subjects_grades (JSON string)
"""

import argparse
import asyncio
import csv
import json
import logging
import sys
import time
from pathlib import Path
from typing import Dict, List

from necta_scraper.scraper import NectaScraper

# ---------------------------------------------------------------------------
# Terminal Colors
# ---------------------------------------------------------------------------
class Colors:
    BLUE = "\033[94m"
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    BOLD = "\033[1m"
    RESET = "\033[0m"


# ---------------------------------------------------------------------------
# CLI argument parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="necta-scraper",
        description="Bulk-fetch NECTA CSEE results for thousands of students.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py students.csv
  python main.py students.csv -o results.csv --column exam_id --concurrency 20
  python main.py students.csv --subjects-as-json
  python main.py students.csv --resume          # continue from a previous run
        """,
    )
    p.add_argument(
        "input",
        help="Input CSV file containing student index numbers.",
    )
    p.add_argument(
        "-o", "--output",
        default=None,
        help="Output CSV file path. Default: <input_basename>_results.csv",
    )
    p.add_argument(
        "-c", "--column",
        default=None,
        help=(
            "Column name in the CSV that contains index numbers. "
            "Auto-detected if omitted (searches for common names)."
        ),
    )
    p.add_argument(
        "--concurrency",
        type=int,
        default=20,
        metavar="N",
        help=(
            "Max simultaneous HTTP requests (default: 20). "
            "Increase carefully — NECTA may rate-limit aggressive scrapers. "
            "Recommended: 10–30."
        ),
    )
    p.add_argument(
        "--retries",
        type=int,
        default=3,
        metavar="N",
        help="Retry attempts per failed request (default: 3).",
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=30,
        metavar="SECS",
        help="Per-request timeout in seconds (default: 30).",
    )
    p.add_argument(
        "--subjects-as-json",
        action="store_true",
        help=(
            "Pack all subject grades into a single JSON column "
            "('subjects_grades') instead of one column per subject."
        ),
    )
    p.add_argument(
        "--resume",
        action="store_true",
        help=(
            "Resume a previous run. If the output file already exists, rows "
            "with status 'found', 'not_found', or 'invalid' are skipped and "
            "carried over. Only rows with status 'error' (network failures) "
            "are re-fetched. Essential for large datasets."
        ),
    )
    p.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable detailed debug logging.",
    )
    return p


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_COMMON_INDEX_COLS = [
    "index_number", "index", "indexnumber", "candidate_number",
    "student_id", "exam_number", "examination_number", "reg_no",
    "regno", "admission_number", "indexno"
]

# Result meta columns added by this script (not subject grade columns)
_META_COLS = frozenset({
    "status", "gender", "division", "points",
    "school_name", "source", "error", "subjects_grades",
})


def detect_index_column(headers: List[str]) -> str:
    """Return the most likely index-number column from the CSV headers."""
    lower_map = {h.lower().replace(" ", "_"): h for h in headers}
    for candidate in _COMMON_INDEX_COLS:
        if candidate in lower_map:
            return lower_map[candidate]
    print(
        f"[WARN] Could not auto-detect index number column. "
        f"Defaulting to first column: '{headers[0]}'. "
        f"Use --column to specify explicitly.",
        file=sys.stderr,
    )
    return headers[0]


def make_output_path(input_path: str) -> str:
    p = Path(input_path)
    return str(p.with_name(p.stem + "_results.csv"))


# ---------------------------------------------------------------------------
# Resume: load already-processed rows from a previous output file
# ---------------------------------------------------------------------------

def load_existing_results(
    output_path: str,
    index_col: str,
    original_headers: List[str],
) -> Dict[str, dict]:
    """
    Read an existing output CSV and return rows that are definitively done
    (status = found / not_found / invalid).

    Rows with status = 'error' or empty status are intentionally excluded so
    they get re-fetched in this run.

    Returns:
        dict mapping index_number → full row dict (all columns from prev output)
    """
    done: Dict[str, dict] = {}
    try:
        with open(output_path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Accept 'index_number' column (added by scraper) OR the
                # original user-defined index column
                idx_key = (
                    row.get("index_number")
                    or row.get(index_col, "")
                ).strip()
                status = row.get("status", "").strip()
                if idx_key and status in ("found", "not_found", "invalid"):
                    done[idx_key] = dict(row)
    except FileNotFoundError:
        pass    # output doesn't exist yet — fresh run
    except Exception as exc:
        print(
            f"[WARN] Could not read existing output for --resume: {exc}\n"
            f"       Starting fresh.",
            file=sys.stderr,
        )
    return done


# ---------------------------------------------------------------------------
# Output writer
# ---------------------------------------------------------------------------

_CORE_SUBJECTS = [
    "CIV", "HIST", "GEO", "KISW", "ENGL", "ENG",
    "LIT ENG", "PHY", "CHEM", "BIO", "MATH", "B/MATH",
    "COMMERCE", "B/KEEPING", "AGRIC", "F/MATH", "COMP"
]

def _subject_sort_key(subject: str) -> tuple:
    """Sort core Tanzanian subjects first in standard order, then others alphabetically."""
    s = subject.upper()
    if s in _CORE_SUBJECTS:
        return (0, _CORE_SUBJECTS.index(s))
    return (1, subject)

def write_results(
    original_rows: List[dict],
    index_column: str,
    results: List[dict],
    output_path: str,
    original_headers: List[str],
    subjects_as_json: bool,
    existing_done: Dict[str, dict],
) -> None:
    """
    Write the final CSV.  Merges three sources:
      1. existing_done  — rows carried over unchanged from a previous run
      2. results        — freshly scraped rows (in same order as input minus done rows)
      3. original_rows  — the input CSV rows (for columns not added by scraper)
    """
    # Collect all subject code columns from fresh results
    all_subjects: List[str] = []
    if not subjects_as_json:
        seen: set = set()
        # From new results
        for r in results:
            for subj in r.get("subjects_grades", {}):
                if subj not in seen:
                    seen.add(subj)
                    all_subjects.append(subj)
        # From carried-over existing rows (they already have subject cols expanded)
        for row in existing_done.values():
            for col_name in row:
                if col_name not in _META_COLS and col_name not in set(original_headers) and col_name not in seen:
                    seen.add(col_name)
                    all_subjects.append(col_name)
        all_subjects = sorted(all_subjects, key=_subject_sort_key)

    extra_meta  = ["status", "gender", "division", "points", "school_name", "source", "error"]
    extra_subj  = ["subjects_grades"] if subjects_as_json else all_subjects
    extra_cols  = extra_meta + extra_subj

    existing_set = set(original_headers)
    new_cols     = [c for c in extra_cols if c not in existing_set]
    out_headers  = original_headers + new_cols

    # Map fresh results by index_number for O(1) lookup
    new_result_map = {r["index_number"]: r for r in results}

    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=out_headers, extrasaction="ignore")
        writer.writeheader()

        for orig_row in original_rows:
            idx_val = orig_row[index_column]
            out_row = dict(orig_row)

            if idx_val in existing_done:
                # ── Carry-over row from previous run ────────────────────
                # Overlay the existing output columns on top of the original row
                out_row.update(existing_done[idx_val])

            elif idx_val in new_result_map:
                # ── Freshly scraped result ───────────────────────────────
                result = new_result_map[idx_val]
                grades = result.get("subjects_grades", {})

                out_row["status"]      = result.get("status", "")
                out_row["gender"]      = result.get("gender", "")
                out_row["division"]    = result.get("division", "")
                out_row["points"]      = result.get("points", "")
                out_row["school_name"] = result.get("school_name", "")
                out_row["source"]      = result.get("source", "")
                out_row["error"]       = result.get("error", "")

                if subjects_as_json:
                    out_row["subjects_grades"] = json.dumps(grades) if grades else ""
                else:
                    for subj in all_subjects:
                        out_row[subj] = grades.get(subj, "")

            else:
                # Should never reach here — mark clearly in output so it's visible
                out_row["status"] = "missing"
                out_row["error"]  = "Index number not processed (internal error)"

            writer.writerow(out_row)


# ---------------------------------------------------------------------------
# Main async runner
# ---------------------------------------------------------------------------

async def run(args: argparse.Namespace) -> None:
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    # ── Validate input file ───────────────────────────────────────────────
    input_path = args.input
    if not Path(input_path).exists():
        print(f"[ERROR] Input file not found: {input_path}", file=sys.stderr)
        sys.exit(1)

    # ── Read input CSV ────────────────────────────────────────────────────
    print(f"{Colors.BLUE}--> Reading {input_path} ...{Colors.RESET}")
    with open(input_path, newline="", encoding="utf-8-sig") as f:
        reader    = csv.DictReader(f)
        rows      = list(reader)
        headers   = list(reader.fieldnames or [])

    if not rows:
        print("[ERROR] Input CSV is empty.", file=sys.stderr)
        sys.exit(1)

    col = args.column or detect_index_column(headers)
    if col not in headers:
        print(
            f"[ERROR] Column '{col}' not found in CSV.\n"
            f"        Available columns: {headers}",
            file=sys.stderr,
        )
        sys.exit(1)

    output_path = args.output or make_output_path(input_path)
    mode_label  = "subjects-as-json" if args.subjects_as_json else "individual-subject-columns"
    total       = len(rows)

    # ── Resume: load previously completed rows ────────────────────────────
    existing_done: Dict[str, dict] = {}
    if args.resume:
        existing_done = load_existing_results(output_path, col, headers)
        if existing_done:
            print(
                f"{Colors.YELLOW}[RESUME] {len(existing_done):,} rows already done "
                f"({len(existing_done)/total*100:.1f}%), skipping them.{Colors.RESET}"
            )

    # Filter: only scrape rows not already done
    index_numbers = [row[col] for row in rows]
    to_fetch      = [idx for idx in index_numbers if idx not in existing_done]

    print(f"{Colors.CYAN}Total students  : {total:,}")
    if existing_done:
        print(f"{Colors.CYAN}To fetch now    : {len(to_fetch):,}{Colors.RESET}")
    print(f"Output mode     : {mode_label}")
    print(f"Concurrency     : {args.concurrency}")
    print(f"Output file     : {output_path}{Colors.RESET}\n")

    # ── Scrape ───────────────────────────────────────────────────────────
    t0 = time.perf_counter()

    fresh_results: List[dict] = []
    if to_fetch:
        scraper = NectaScraper(
            concurrency=args.concurrency,
            retries=args.retries,
            timeout=args.timeout,
        )
        fresh_results = await scraper.scrape_all(to_fetch)

    elapsed = time.perf_counter() - t0

    # ── Write output ─────────────────────────────────────────────────────
    print(f"\n{Colors.BLUE}--> Writing output ...{Colors.RESET}")
    write_results(
        original_rows    = rows,
        index_column     = col,
        results          = fresh_results,
        output_path      = output_path,
        original_headers = headers,
        subjects_as_json = args.subjects_as_json,
        existing_done    = existing_done,
    )

    # ── Final summary ─────────────────────────────────────────────────────
    # Count across BOTH existing (carried over) and fresh results
    def count_status(status_val: str) -> int:
        n = sum(1 for r in fresh_results if r["status"] == status_val)
        n += sum(1 for r in existing_done.values() if r.get("status") == status_val)
        return n

    found     = count_status("found")
    not_found = count_status("not_found")
    errors    = (
        sum(1 for r in fresh_results if r["status"] in ("error", "invalid"))
        + sum(1 for r in existing_done.values() if r.get("status") in ("error", "invalid"))
    )

    print(f"\n{Colors.BOLD}{'─'*44}{Colors.RESET}")
    print(f"  {Colors.GREEN}[+] Found       : {found:>10,}  ({found/total*100:.1f}%){Colors.RESET}")
    print(f"  {Colors.YELLOW}[?] Not found   : {not_found:>10,}  ({not_found/total*100:.1f}%){Colors.RESET}")
    print(f"  {Colors.RED}[!] Errors      : {errors:>10,}  ({errors/total*100:.1f}%){Colors.RESET}")
    if to_fetch:
        print(f"      Fetch time  : {elapsed:>9.1f}s")
    print(f"{Colors.BOLD}{'─'*44}{Colors.RESET}")
    print(f"  {Colors.CYAN}Saved to: {output_path}{Colors.RESET}")


def main() -> None:
    parser = build_parser()
    args   = parser.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
