"""The daily run: scrape -> read CRM -> match -> fold findings into the review queue.

It never writes to the CRM (the client is read only). Safe to run any number of
times a day, late, or twice at once: findings map onto existing proposals by
fingerprint, and decided proposals are not raised again.
"""
import json
import os
import time
from datetime import datetime, timezone

from . import config
from .crm import CRM
from .matcher import build_cases
from .scraper import ScrapeError, scrape
from .store import Store

LOCK_STALE_SECONDS = 1800


class _RunLock:
    """One run at a time, so an overlapping cron start cannot double-insert."""

    def __init__(self):
        self.path = config.DB_PATH.parent / "run.lock"

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and time.time() - self.path.stat().st_mtime > LOCK_STALE_SECONDS:
            self.path.unlink()
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            raise RuntimeError("another sync run is in progress") from None
        return self

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


def collect(fixtures=None):
    """Returns (locations, warnings, accounts, contacts) from the live systems or a fixtures folder."""
    if fixtures:
        load = lambda name: json.loads((fixtures / name).read_text(encoding="utf-8"))
        return load("locations.json"), [], load("accounts.json"), load("contacts.json")
    locations, warnings = scrape()
    crm = CRM(read_only=True)
    return locations, warnings, crm.list_accounts(), crm.list_contacts()


def run(dry_run=False, fixtures=None, store=None, log=print):
    store = store or Store()
    today = datetime.now(timezone.utc).date().isoformat()
    with _RunLock():
        run_id = None if dry_run else store.start_run()
        try:
            locations, warnings, accounts, contacts = collect(fixtures)
            previous = store.last_good_run()
            if previous and len(locations) < previous["locations"] * config.MIN_SCRAPE_RATIO:
                raise ScrapeError(f"scrape returned {len(locations)} locations, last good run had {previous['locations']}; "
                                  "refusing to propose removals from a partial scrape")
            if not locations or not accounts:
                raise ScrapeError("zero locations or zero accounts")
            cases = build_cases(locations, accounts, contacts, today)
            missing = store.missing_locations(previous["id"], {l["slug"] for l in locations}) if previous else []
            if missing:
                names = ", ".join(missing)
                warnings.append(f"missing from the website since the last good run: {names}")
                for case in cases:
                    if "off_site" in case["tags"]:
                        case["confidence"] = "low"
                        case["reasons"].insert(0, f"CAUTION: {len(missing)} location(s) listed in the last good run are missing today "
                                                  f"({names}). Open the website and confirm before approving any removal.")
        except Exception as error:
            if run_id:
                store.finish_run(run_id, "failed", error=str(error))
            log(f"RUN FAILED: {error}")
            raise

        clean = [c for c in cases if not c["actions"]]
        proposed = [c for c in cases if c["actions"]]
        log(f"website locations: {len(locations)} | CRM accounts: {len(accounts)} | clean matches: {len(clean)} "
            f"| findings needing a change: {len(proposed)}")
        for warning in warnings:
            log(f"  warning: {warning}")
        if dry_run:
            for case in proposed:
                log(f"  [{case['confidence']:6}] {case['title']}: {case['summary']}")
            return {"cases": cases}
        stats = store.sync_cases(run_id, cases)
        store.save_locations(run_id, locations)
        store.finish_run(run_id, "ok", len(locations), len(accounts), stats, warnings, clean)
        log(f"review queue: {stats['new']} new | {stats['still_pending']} still pending | "
            f"{stats['already_decided']} already decided (not re-proposed) | {stats['reopened']} reopened | "
            f"{stats['superseded']} superseded")
        return {"run_id": run_id, "stats": stats, "cases": cases, "warnings": warnings}
