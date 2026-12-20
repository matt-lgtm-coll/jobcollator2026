"""Fetch the Workday companies only and save the results to
data/workday_results.json, for the main GitHub run to pick up.

Since 2026-11-16 Workday answers almost every request from GitHub's cloud
runners with HTTP 429, while a home internet connection gets through. So
this runs on a self-hosted runner on Mattias's computer (workflow
collect-workday.yml), and the main collector (collect.py with
--workday-results) reads the saved file instead of calling Workday itself.

Usage:
    python -m jobcollator.workday_home [--companies companies.json] [--out data/workday_results.json]

The file keeps, per company, the last successful fetch: its time, the
postings and each posting's description (only new postings' descriptions
are fetched; known ones are carried over). A failed fetch keeps the
previous good entry and adds `last_error`, so the main run can decide by
`fetched_at` whether the data is fresh enough to use.
"""
import argparse
import json
import sys
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .collect import DEFAULT_COMPANIES_PATH, load_companies
from .engines import workday
from .http import new_session
from .workday_results import load_results

DEFAULT_OUT_PATH = Path(__file__).resolve().parent.parent / "data" / "workday_results.json"
ENGINE = "workday"
RETRY_PAUSE = 60  # seconds before retrying companies that failed the first time


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fetch_company(company, session, previous):
    """Returns a new results entry for this company, or raises."""
    name = company["name"]
    postings = workday.fetch(name, company["start_url"], session,
                             location_filter=company.get("location_filter"))

    known_text = {p["external_id"]: p.get("jd_text")
                  for p in (previous or {}).get("postings", []) if p.get("jd_text")}
    rows = []
    for p in postings:
        row = asdict(p)
        text = known_text.get(p.external_id)
        if text is None:
            try:
                text = workday.fetch_description(session, p.url)
            except Exception as e:  # noqa: BLE001 - a missing description shouldn't drop the posting
                print(f"  [{name}] couldn't fetch description for {p.url}: {e}")
        row["jd_text"] = text
        rows.append(row)

    return {"status": "ok", "fetched_at": _now(), "postings": rows}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--companies", type=Path, default=DEFAULT_COMPANIES_PATH)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_PATH)
    args = parser.parse_args(argv)

    companies = [c for c in load_companies(args.companies) if c.get("engine") == ENGINE]
    results = load_results(args.out)
    entries = results.setdefault("companies", {})
    session = new_session()

    def attempt(company):
        name = company["name"]
        try:
            entries[name] = _fetch_company(company, session, entries.get(name))
            print(f"[{name}] {len(entries[name]['postings'])} postings")
            return True
        except Exception as e:  # noqa: BLE001 - keep going with the other companies
            print(f"[{name}] FAILED ({type(e).__name__}): {e}")
            entry = entries.setdefault(name, {"status": "error", "postings": []})
            entry["last_error"] = f"{_now()} {type(e).__name__}: {e}"
            return False

    failed = [c for c in companies if not attempt(c)]
    if failed:
        print(f"\nRetrying {len(failed)} after a {RETRY_PAUSE}s pause...")
        time.sleep(RETRY_PAUSE)
        failed = [c for c in failed if not attempt(c)]

    # Drop companies that are no longer Workday companies in companies.json.
    for name in set(entries) - {c["name"] for c in companies}:
        del entries[name]
    results["updated_at"] = _now()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=1, ensure_ascii=False, sort_keys=True)
        f.write("\n")
    print(f"\nWrote {args.out} ({len(companies) - len(failed)} of {len(companies)} companies fetched)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
