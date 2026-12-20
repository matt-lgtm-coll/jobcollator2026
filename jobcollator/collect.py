"""Fetch current job postings for every company in companies.json, store
them in data/jobs.db, and regenerate data/report.html.

Usage:
    python -m jobcollator.collect [--companies path/to/companies.json]
"""
import argparse
import json
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import db, notify_telegram, report, tagging
from .detect import detect
from .engines import ENGINES
from .engines.base import FetchError, JobPosting
from .http import new_session
from .workday_results import load_results

DEFAULT_COMPANIES_PATH = Path(__file__).resolve().parent.parent / "companies.json"
REPORT_PATH = Path(__file__).resolve().parent.parent / "data" / "report.html"
SUMMARY_PATH = Path(__file__).resolve().parent.parent / "data" / "last_run_summary.json"
ARTIFACT_URL_PATH = Path(__file__).resolve().parent.parent / ".artifact_url"


def load_companies(path: Path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data["companies"]


def load_unsupported(path: Path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data.get("_unsupported", [])


def save_companies(path: Path, companies):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    data["companies"] = companies
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


# Engines whose failures get one more try at the end of the run. Workday has
# been rate-limiting (HTTP 429) GitHub's runners since 2026-11-16, and a
# second attempt a few minutes later sometimes gets through.
RETRY_ENGINES = {"workday"}
RETRY_PAUSE = 120  # seconds to wait before the retry pass
RETRY_GAP = 15     # seconds between companies in the retry pass


def _fetch_and_record(conn, engine, company, start_url, session, run_date):
    """Fetch one company and record a success. Returns None on success, or
    the error text on failure (the caller decides whether to record it)."""
    name = company["name"]
    try:
        postings = engine.fetch(name, start_url, session, location_filter=company.get("location_filter"))
    except FetchError as e:
        print(f"[{name}] FAILED: {e}")
        return str(e)
    except Exception as e:  # noqa: BLE001 - keep collecting other companies
        print(f"[{name}] FAILED (unexpected {type(e).__name__}): {e}")
        return f"{type(e).__name__}: {e}"

    stats = db.record_success(conn, name, postings, run_date=run_date)
    print(f"[{name}] {stats['total']} postings "
          f"(+{stats['new']} new, {stats['updated']} updated, {stats['removed']} removed)")
    return None


# How old saved Workday results (see workday_home.py) may be and still be
# used. Older ones are recorded as a failure so the report shows the gap.
WORKDAY_RESULTS_MAX_AGE = timedelta(hours=30)


def _record_from_saved(conn, company, saved, run_date):
    """Record a Workday company from the results file written on the home
    computer. Returns None on success, or the error text."""
    name = company["name"]
    entry = (saved or {}).get("companies", {}).get(name)
    if not entry or "fetched_at" not in entry:
        return f"{name}: no Workday results from the home computer yet"
    fetched_at = datetime.fromisoformat(entry["fetched_at"])
    if datetime.now(timezone.utc) - fetched_at > WORKDAY_RESULTS_MAX_AGE:
        detail = f" (last error: {entry['last_error']})" if entry.get("last_error") else ""
        return (f"{name}: Workday results from the home computer are out of date, "
                f"last fetched {entry['fetched_at']}{detail}")

    fields = JobPosting.__dataclass_fields__
    postings = [JobPosting(**{k: v for k, v in row.items() if k in fields}) for row in entry["postings"]]
    stats = db.record_success(conn, name, postings, run_date=run_date)
    for row in entry["postings"]:
        if row.get("jd_text"):
            db.set_jd_text(conn, name, row["external_id"], row["jd_text"])
    print(f"[{name}] {stats['total']} postings from home computer, fetched {entry['fetched_at']} "
          f"(+{stats['new']} new, {stats['updated']} updated, {stats['removed']} removed)")
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--companies", type=Path, default=DEFAULT_COMPANIES_PATH)
    parser.add_argument("--report", type=Path, default=REPORT_PATH)
    parser.add_argument("--no-notify", action="store_true",
                        help="skip the Telegram notification (e.g. for manual dashboard refreshes)")
    parser.add_argument("--workday-results", type=Path, default=None,
                        help="use Workday results saved by workday_home.py instead of calling "
                             "Workday (which blocks GitHub's servers)")
    args = parser.parse_args(argv)

    companies = load_companies(args.companies)
    session = new_session()
    conn = db.connect()
    run_date = date.today().isoformat()

    companies_dirty = False
    exit_code = 0
    failed_companies = []
    retry_later = []
    saved_workday = None
    if args.workday_results:
        saved_workday = load_results(args.workday_results)

    for company in companies:
        name = company["name"]
        start_url = company["start_url"]
        engine_name = company.get("engine")

        if not engine_name:
            print(f"[{name}] no engine set — attempting auto-detection...")
            engine_name, start_url = detect(start_url, session=session)
            if engine_name == "unknown":
                print(f"[{name}] could not auto-detect an engine, skipping. "
                      f"Set 'engine' manually in {args.companies.name}.")
                db.record_failure(conn, name, "engine auto-detection failed", run_date=run_date)
                exit_code = 1
                failed_companies.append(name)
                continue
            company["engine"], company["start_url"] = engine_name, start_url
            companies_dirty = True
            print(f"[{name}] detected engine: {engine_name}")

        engine = ENGINES.get(engine_name)
        if engine is None:
            print(f"[{name}] unknown engine '{engine_name}', skipping.")
            db.record_failure(conn, name, f"unknown engine '{engine_name}'", run_date=run_date)
            exit_code = 1
            failed_companies.append(name)
            continue

        if engine_name == "workday" and args.workday_results:
            error = _record_from_saved(conn, company, saved_workday, run_date)
            if error is not None:
                print(f"[{name}] FAILED: {error}")
                db.record_failure(conn, name, error, run_date=run_date)
                exit_code = 1
                failed_companies.append(name)
            continue

        error = _fetch_and_record(conn, engine, company, start_url, session, run_date)
        if error is not None:
            if engine_name in RETRY_ENGINES:
                # Don't record the failure yet: retried once below, after
                # every other company, once the rate limit has had time to ease.
                print(f"[{name}] will retry at the end of the run")
                retry_later.append((company, engine, start_url))
            else:
                db.record_failure(conn, name, error, run_date=run_date)
                exit_code = 1
                failed_companies.append(name)

        time.sleep(1)  # be polite between companies

    if retry_later:
        print(f"\nRetrying {len(retry_later)} failed Workday compan"
              f"{'y' if len(retry_later) == 1 else 'ies'} after a {RETRY_PAUSE}s pause...")
        time.sleep(RETRY_PAUSE)
        for company, engine, start_url in retry_later:
            name = company["name"]
            error = _fetch_and_record(conn, engine, company, start_url, session, run_date)
            if error is not None:
                db.record_failure(conn, name, error, run_date=run_date)
                exit_code = 1
                failed_companies.append(name)
            time.sleep(RETRY_GAP)

    if companies_dirty:
        save_companies(args.companies, companies)

    # With --workday-results, descriptions came from the saved file; asking
    # Workday from here for any it lacks would just get HTTP 429 again.
    fetched = tagging.backfill_descriptions(
        conn, session, companies, skip_engines={"workday"} if args.workday_results else ())
    if fetched:
        print(f"\nFetched job descriptions for {fetched} posting(s) new to interest-tag matching")

    out_path = report.generate(
        conn, args.report,
        tracked_companies=[c["name"] for c in companies],
        unsupported=load_unsupported(args.companies),
    )
    print(f"\nReport written to {out_path}")

    new_jobs = db.new_since(conn, run_date)
    first_look = db.first_look_companies(conn, run_date)
    summary = {
        "run_date": run_date,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total_active": len(db.active_jobs(conn)),
        "new_count": len(new_jobs),
        "new_jobs": new_jobs,
        "failed_companies": failed_companies,
        "first_look_companies": sorted(first_look),
    }
    SUMMARY_PATH.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY_PATH.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Summary written to {SUMMARY_PATH} ({summary['new_count']} new)")

    dashboard_url = None
    if ARTIFACT_URL_PATH.exists():
        dashboard_url = ARTIFACT_URL_PATH.read_text(encoding="utf-8").strip() or None
    if first_look:
        print(f"First look (baseline, not counted as new): {', '.join(sorted(first_look))}")
    if args.no_notify:
        print("[notify_telegram] skipped (--no-notify)")
    else:
        notify_telegram.notify(summary, dashboard_url)

    conn.close()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
