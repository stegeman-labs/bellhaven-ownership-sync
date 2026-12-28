"""Offline tests. Fixtures are a snapshot of the sandbox's untouched starting state
(fictional data). Run: python -m unittest discover -s tests -v
"""
import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from sync import config, pipeline
from sync.apply import StaleProposal, apply_proposal, reject_proposal
from sync.matcher import build_cases, is_billing_locked, same_address
from sync.normalize import house_number, is_po_box, name_similarity, phone_key, street_key
from sync.scraper import ScrapeError, parse_detail, scrape
from sync.store import Store, fingerprint

FIXTURES = Path(__file__).parent / "fixtures"
TODAY = "2026-12-28"


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class FakeCRM:
    """In-memory stand-in for the CRM API with the same method names as sync.crm.CRM."""

    def __init__(self):
        self.accounts = {a["account_id"]: copy.deepcopy(a) for a in load("accounts")}
        self.contacts = load("contacts")
        self.writes = []

    def list_accounts(self):
        return [copy.deepcopy(a) for a in self.accounts.values()]

    def list_contacts(self):
        return self.contacts

    def get_account(self, account_id):
        return copy.deepcopy(self.accounts[account_id])

    def _name_parent(self, account):
        parent = self.accounts.get(account["parent_id"])
        account["parent_name"] = parent["name"] if parent else ""

    def update_account(self, account_id, fields):
        self.writes.append(("PATCH", account_id, dict(fields)))
        self.accounts[account_id].update(fields)
        self._name_parent(self.accounts[account_id])
        return self.get_account(account_id)

    def create_account(self, fields):
        account_id = f"001NEW{len(self.accounts):012d}"
        account = {"account_id": account_id, "lifetime_revenue": 0, "outstanding_ar": 0, "chow_current_account": "",
                   "duplicate_of_account": "", "created_by_candidate": True, **fields}
        self._name_parent(account)
        self.accounts[account_id] = account
        self.writes.append(("POST", account_id, dict(fields)))
        return copy.deepcopy(account)


def cases_by_title(cases):
    return {c["title"]: c for c in cases}


class NormalizeTests(unittest.TestCase):
    def test_street_variants_agree(self):
        self.assertEqual(street_key("1250 Northwest Franklin St"), street_key("1250 NW Franklin Street"))
        self.assertEqual(street_key("199 Barks Road West"), street_key("199 Barks Rd W"))
        self.assertEqual(street_key("3313 Wilmington Pk"), street_key("3313 Wilmington Pike"))
        self.assertEqual(house_number("55 Ridgewood Ave"), "55")

    def test_po_box_and_phone(self):
        self.assertTrue(is_po_box("PO Box 517"))
        self.assertFalse(is_po_box("3156 W Prospect Rd"))
        self.assertEqual(phone_key("(260) 440-4975"), phone_key("260.440.4975"))

    def test_name_similarity(self):
        same = name_similarity("Bellhaven Rehab and Nursing of Grove City", "Bellhaven Rehabilitation & Nursing of Grove City")
        self.assertEqual(same, 1.0)
        self.assertEqual(name_similarity("Bellhaven Health Care Center of Ashland", "Bellhaven Healthcare Centre of Ashland"), 1.0)
        self.assertLess(name_similarity("Bellhaven of Marion", "Bellhaven of Marietta"), config.NAME_SAME)
        self.assertLess(name_similarity("Bellhaven of New Carlisle", "Bellhaven of Carlisle"), config.NAME_SAME)

    def test_house_number_is_a_hard_gate(self):
        a = {"street": "118 Union Square Dr", "city": "New Albany", "state": "OH", "zip": "43054"}
        b = {"street": "240 Market St", "city": "New Albany", "state": "OH", "zip": "43054"}
        self.assertFalse(same_address(a, b))


class ScraperTests(unittest.TestCase):
    DETAIL = ('<h1>Bellhaven of Test</h1><dl class="detail"><dt>Address</dt><dd>10 Main St<br>Dayton, OH 45406</dd>'
              '<dt>Care Offerings</dt><dd><span class="badge">Assisted Living</span><span class="badge">Memory Support</span></dd>'
              '<dt>Administrator</dt><dd>Pat Doe</dd><dt>Phone</dt><dd>(555) 010-0000</dd></dl>')

    def test_detail_page(self):
        location = parse_detail("bellhaven-of-test", self.DETAIL)
        self.assertEqual((location["street"], location["city"], location["state"], location["zip"]),
                         ("10 Main St", "Dayton", "OH", "45406"))
        self.assertEqual(location["care_offerings"], ["Assisted Living", "Memory Support"])

    def test_crawl_handles_looping_pagination_and_unlisted_pages(self):
        pages = {
            "/": '<a href="/communities/hidden-one">new</a>',
            "/about": "",
            "/communities": '2 communities listed <a href="/communities/a">A</a><a href="/communities?page=2">Next</a>',
            # the real site repeats its last page for any higher page number
            "/communities?page=2": '<a href="/communities/b">B</a><a href="/communities?page=2">Next</a>',
        }
        fetch = lambda path: pages.get(path, self.DETAIL)
        locations, warnings = scrape(fetch=fetch, delay=0)
        self.assertEqual([l["slug"] for l in locations], ["a", "b", "hidden-one"])
        self.assertTrue(any("not in the directory" in w for w in warnings))

    def test_directory_count_mismatch_stops_the_run(self):
        pages = {"/": "", "/about": "", "/communities": '3 communities listed <a href="/communities/a">A</a>'}
        with self.assertRaises(ScrapeError):
            scrape(fetch=lambda path: pages.get(path, self.DETAIL), delay=0)


class MatcherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.accounts = load("accounts")
        cls.cases = cases_by_title(build_cases(load("locations"), cls.accounts, load("contacts"), TODAY))

    def tags(self, title):
        return set(self.cases[title]["tags"])

    def test_counts(self):
        clean = [c for c in self.cases.values() if not c["actions"]]
        self.assertEqual(len(self.cases), 38)  # 35 website locations + 3 CRM accounts the site dropped
        self.assertEqual(len(clean), 13)

    def test_clean_matches_survive_formatting_noise(self):
        for title in ("Bellhaven of Marion", "Bellhaven Woods of Toledo", "Bellhaven of Saline", "Bellhaven of Ashtabula"):
            self.assertEqual(self.tags(title), {"match"}, title)

    def test_sop_chow_when_revenue_and_open_ar(self):
        for title in ("Bellhaven of Tiffin", "Bellhaven of Marietta"):
            case = self.cases[title]
            self.assertEqual(self.tags(title), {"chow"})
            create, link = case["actions"]
            self.assertEqual(create["op"], "create")
            self.assertEqual(link["fields"], {"chow_current_account": "$new"})  # the ONLY change to the old account

    def test_direct_reparent_when_not_billing_locked(self):
        self.assertEqual(self.tags("Bellhaven Crossings of Lima"), {"reparent"})       # revenue but no open AR
        self.assertEqual(self.tags("Bellhaven Meadows of Findlay"), {"reparent"})      # revenue, no parent at all
        self.assertEqual(self.tags("Bellhaven of Zanesville"), {"reparent", "rename"})

    def test_same_name_elsewhere_is_not_a_match(self):
        for title in ("Amberly Manor", "Bellhaven at Union Square", "Bellhaven of Carlisle", "Bellhaven of Batavia"):
            self.assertEqual(self.tags(title), {"new_account"}, title)

    def test_duplicates_and_ambiguity(self):
        self.assertEqual(self.tags("Bellhaven Gardens of Monroe"), {"duplicate"})
        self.assertEqual(len(self.cases["Bellhaven Gardens of Monroe"]["actions"]), 2)
        self.assertEqual(self.cases["Bellhaven of Kettering"]["confidence"], "low")
        self.assertEqual(len(self.cases["Bellhaven of Kettering"]["evidence"]["survivor_options"]), 3)

    def test_accounts_the_website_dropped(self):
        sandusky = self.cases["Bellhaven of Sandusky"]
        self.assertEqual(set(sandusky["tags"]), {"off_site", "chow_link"})
        self.assertEqual(list(sandusky["actions"][0]["fields"]), ["chow_current_account"])  # no create: successor exists
        self.assertEqual(set(self.cases["Bellhaven of Coldwater"]["tags"]), {"off_site", "needs_review"})

    def test_every_rename_keeps_the_old_name_in_the_note(self):
        for title, old in (("Bellhaven at Sycamore Ridge", "Bellhaven of Sycamore Ridge"),   # cosmetic
                           ("Bellhaven of Chesterton", "Chesterton Senior Commons")):       # outdated
            note = self.cases[title]["actions"][0]["fields"]["note"]
            self.assertIn(f"renamed from '{old}'", note)

    def test_kettering_reason_is_worded_as_a_tie_break(self):
        text = " ".join(self.cases["Bellhaven of Kettering"]["reasons"])
        self.assertIn("Tie-break only", text)

    def test_every_card_has_a_plain_language_brief(self):
        for case in self.cases.values():
            brief = case["evidence"]["brief"]
            self.assertTrue(brief["today"] and brief["proof"], case["title"])
        chesterton = self.cases["Bellhaven of Chesterton"]["evidence"]["brief"]
        self.assertIn("'Chesterton Senior Commons'", chesterton["today"])
        self.assertIn("administrator (Karen Reyes)", chesterton["proof"])

    def test_sop_predicate(self):
        self.assertTrue(is_billing_locked({"lifetime_revenue": 1, "outstanding_ar": 1}))
        self.assertFalse(is_billing_locked({"lifetime_revenue": 47000, "outstanding_ar": 0}))
        self.assertFalse(is_billing_locked({"lifetime_revenue": 0, "outstanding_ar": 500}))


class EndToEndTests(unittest.TestCase):
    """Propose -> decide -> write -> re-run, against the fake CRM."""

    def setUp(self):
        self.crm, self.store, self.locations = FakeCRM(), Store(":memory:"), load("locations")

    def run_pipeline(self):
        cases = build_cases(self.locations, self.crm.list_accounts(), self.crm.list_contacts(), TODAY)
        return self.store.sync_cases(self.store.start_run(), cases)

    def pending(self):
        return [p for p in self.store.list_proposals() if p["status"] == "pending"]

    def test_proposing_never_writes(self):
        self.run_pipeline()
        self.assertEqual(self.crm.writes, [])

    def test_rerun_does_not_duplicate_or_repropose(self):
        self.assertEqual(self.run_pipeline()["new"], 25)
        self.assertEqual(self.run_pipeline(), {"new": 0, "still_pending": 25, "already_decided": 0, "reopened": 0, "superseded": 0})
        rejected = self.pending()[0]
        reject_proposal(self.store, rejected["id"], "not now")
        stats = self.run_pipeline()
        self.assertEqual((stats["new"], stats["already_decided"]), (0, 1))
        self.assertEqual(self.store.get_proposal(rejected["id"])["status"], "rejected")

    def test_approve_everything_converges_to_a_clean_crm(self):
        self.run_pipeline()
        before = copy.deepcopy(self.crm.accounts)
        for proposal in self.pending():
            apply_proposal(self.store, proposal["id"], crm=self.crm)
        stats = self.run_pipeline()
        self.assertEqual(stats, {"new": 0, "still_pending": 0, "already_decided": 0, "reopened": 0, "superseded": 0})
        cases = build_cases(self.locations, self.crm.list_accounts(), self.crm.list_contacts(), TODAY)
        self.assertTrue(all(not c["actions"] for c in cases))
        self.assertEqual(len(cases), 35)  # every website location now has exactly one clean match

        # SOP: billing-locked accounts keep their parent and every other field; only the CHOW link is set.
        for old in before.values():
            if is_billing_locked(old):
                new = self.crm.accounts[old["account_id"]]
                changed = {k for k in old if old[k] != new[k]}
                self.assertLessEqual(changed, {"chow_current_account"}, old["name"])
        target = next(a for a in before.values() if a["name"].startswith(config.TARGET_PARENT_NAME))["account_id"]
        children = [a for a in self.crm.accounts.values() if a["parent_id"] == target and a["status"] == "Active"
                    and not a["chow_current_account"] and not a["duplicate_of_account"]]
        self.assertEqual(len(children), 35)
        self.assertEqual(len(self.store.snapshot()["history"]), len(self.crm.writes))

    def test_stale_proposal_is_refused(self):
        self.run_pipeline()
        lima = next(p for p in self.pending() if p["title"] == "Bellhaven Crossings of Lima")
        account_id = lima["actions"][0]["account_id"]
        self.crm.accounts[account_id]["outstanding_ar"] = 900  # AR appears after the proposal was created
        with self.assertRaises(StaleProposal):
            apply_proposal(self.store, lima["id"], crm=self.crm)
        self.assertEqual(self.crm.writes, [])

    def test_duplicate_that_became_billing_locked_is_not_retired(self):
        self.run_pipeline()
        owosso = next(p for p in self.pending() if p["title"] == "Bellhaven of Owosso")
        loser = owosso["actions"][0]["account_id"]
        self.crm.accounts[loser].update(lifetime_revenue=5000, outstanding_ar=250)
        with self.assertRaises(StaleProposal):
            apply_proposal(self.store, owosso["id"], crm=self.crm)
        self.assertEqual(self.crm.writes, [])

    def test_failed_write_is_not_a_decision(self):
        self.run_pipeline()
        untouched, partial = self.pending()[0], next(p for p in self.pending() if p["title"] == "Bellhaven of Tiffin")
        self.store.decide(untouched["id"], "failed", error="HTTP 503")       # nothing was written
        partial["actions"][0].update(done=True, result_id="001NEWX")         # create landed, link did not
        self.store.save_progress(partial["id"], partial["actions"])
        self.store.decide(partial["id"], "failed", error="HTTP 503")
        stats = self.run_pipeline()
        self.assertEqual(stats["already_decided"], 0)
        self.assertEqual(self.store.get_proposal(untouched["id"])["status"], "pending")   # rebuilt and asked again
        kept = self.store.get_proposal(partial["id"])
        self.assertEqual((kept["status"], kept["actions"][0]["done"]), ("failed", True))  # progress kept for Retry

    def test_interrupted_chow_does_not_create_twice(self):
        self.run_pipeline()
        tiffin = next(p for p in self.pending() if p["title"] == "Bellhaven of Tiffin")
        apply_proposal(self.store, tiffin["id"], crm=self.crm)
        creates = [w for w in self.crm.writes if w[0] == "POST"]
        self.assertEqual(len(creates), 1)
        # simulate "create landed, link step lost": clear progress and the link, then retry
        old_id = tiffin["actions"][1]["account_id"]
        self.crm.accounts[old_id]["chow_current_account"] = ""
        self.store.save_progress(tiffin["id"], tiffin["actions"])
        self.store.decide(tiffin["id"], "failed")
        apply_proposal(self.store, tiffin["id"], crm=self.crm)
        self.assertEqual(len([w for w in self.crm.writes if w[0] == "POST"]), 1)
        self.assertEqual(self.crm.accounts[old_id]["chow_current_account"], creates[0][1])

    def test_reviewer_can_pick_the_record_to_keep(self):
        self.run_pipeline()
        kettering = next(p for p in self.pending() if p["title"] == "Bellhaven of Kettering")
        default, other = kettering["evidence"]["survivor_options"][:2]
        apply_proposal(self.store, kettering["id"], survivor_id=other, crm=self.crm)
        self.assertEqual(self.crm.accounts[other]["name"], "Bellhaven of Kettering")
        self.assertEqual(self.crm.accounts[default]["duplicate_of_account"], other)

    def test_fingerprint_ignores_dates(self):
        a = build_cases(self.locations, self.crm.list_accounts(), self.crm.list_contacts(), "2026-12-28")
        b = build_cases(self.locations, self.crm.list_accounts(), self.crm.list_contacts(), "2027-01-15")
        self.assertEqual([fingerprint(c) for c in a], [fingerprint(c) for c in b])


class ScrapeGuardTests(unittest.TestCase):
    """The daily run must not turn a short scrape into 'this account left the operator'."""

    def setUp(self):
        self.tmp, self.real_db = Path(tempfile.mkdtemp()), config.DB_PATH
        config.DB_PATH = self.tmp / "sync.db"   # keeps the run lock out of the real data folder
        self.store = Store(":memory:")
        pipeline.run(fixtures=FIXTURES, store=self.store, log=lambda *_: None)

    def tearDown(self):
        config.DB_PATH = self.real_db
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fixtures_without(self, names=(), keep=None):
        folder = self.tmp / f"case{len(list(self.tmp.iterdir()))}"
        folder.mkdir()
        for name in ("accounts.json", "contacts.json"):
            shutil.copy(FIXTURES / name, folder / name)
        locations = [l for l in load("locations") if l["name"] not in names][:keep]
        (folder / "locations.json").write_text(json.dumps(locations), encoding="utf-8")
        return folder

    def test_small_drop_is_allowed_but_flagged(self):
        gone = ("Bellhaven of Marion", "Bellhaven of Saline")
        result = pipeline.run(fixtures=self.fixtures_without(gone), store=self.store, log=lambda *_: None)
        off_site = [c for c in result["cases"] if "off_site" in c["tags"]]
        self.assertEqual(len(off_site), 5)  # the 3 real ones plus the 2 that vanished
        self.assertTrue(all(c["confidence"] == "low" and c["reasons"][0].startswith("CAUTION") for c in off_site))
        self.assertTrue(any("Bellhaven of Marion" in w for w in result["warnings"]))

    def test_large_drop_stops_before_proposing(self):
        before = len(self.store.list_proposals())
        with self.assertRaises(ScrapeError):
            pipeline.run(fixtures=self.fixtures_without(keep=30), store=self.store, log=lambda *_: None)
        self.assertEqual(len(self.store.list_proposals()), before)
        self.assertEqual(self.store.snapshot()["last_run"]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
