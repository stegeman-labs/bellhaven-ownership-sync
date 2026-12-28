# Ownership Sync

Keeps the CRM's facility-to-parent links in step with an operator's website.

Every day it scrapes the operator's community list, matches each community to CRM accounts, and queues a proposal for anything that is wrong: an outdated name, the wrong parent, a missing account, a duplicate, or an account the operator no longer lists. A person reviews each proposal with its evidence in a small local app. Only approved proposals write to the CRM.

Built for the Clipboard Health analyst exercise (fictional operator: Bellhaven Senior Living). The matching approach, how AI tools were used, and what comes next are in [WRITEUP.md](WRITEUP.md).

## Run it

Python 3.10 or newer. No packages to install; it uses the standard library only.

```
cp .env.example .env          # then paste your CRM token into .env
python -m sync run            # scrape + match + queue proposals (never writes to the CRM)
python -m sync serve          # review app at http://127.0.0.1:8765
python -m unittest discover -s tests -v
```

`python -m sync run --dry-run` prints the findings and touches nothing.

## How it works

```
website ──scraper.py──┐
                      ├──matcher.py──> cases ──store.py──> review queue (SQLite)
CRM API ──crm.py──────┘   (pure)                               │
   ▲   (read only)                                    app.py: approve / reject
   └────────────── apply.py: the only code that writes ◄───────┘
```

| File | Job |
| --- | --- |
| `sync/scraper.py` | Crawls the site by following links, parses each community page, fails loudly on a page it cannot read. |
| `sync/normalize.py` | Street, name and phone normalization. |
| `sync/matcher.py` | Matching, classification, the billing SOP. A pure function, so it is fully unit tested. |
| `sync/store.py` | SQLite: runs, proposals and decisions, write audit log, ownership history. |
| `sync/apply.py` | Runs an approved proposal against the CRM, re-checking live data first. |
| `sync/pipeline.py` | The daily run. |
| `sync/app.py` + `static/index.html` | The review app. |
| `sync/config.py` | Thresholds and switches in one place. |

### Scraping

The crawler starts at the home page, the About page and the directory, follows each pagination link once, and collects every `/communities/<slug>` link it sees anywhere. Two things on this site made that design matter:

- The directory lists 34 communities, but a 35th (Findlay) is linked only from a home page announcement.
- Asking for a page past the end returns the last page again, so a "keep going until empty" loop would never stop.

### Matching

A CRM account is a candidate for a website location when one of these holds:

1. **Same building.** Same state, same house number, same street after normalization (`Northwest` = `NW`, `Pike` = `Pk`, `Road West` = `Rd W`), and the same city or zip. The house number is a hard gate.
2. **Same identity, no usable street.** The CRM street is a PO Box, the city and state agree, the names are the same words, and a second independent signal agrees (phone, or the website's administrator is a contact on the account).

A name alone never matches. That is what keeps `Amberly Manor` in Hudson, OH apart from `Amberly Manor` in Colorado Springs, `Bellhaven of Carlisle`, PA apart from `Bellhaven of New Carlisle`, OH, and `Bellhaven at Union Square` apart from `Union Square Senior Living` three blocks away. Those near misses are shown to the reviewer as "considered and rejected".

When several accounts sit at one building, one is kept and the rest are marked as duplicates. The record to keep is ranked by: already under the right parent, phone matches the website, administrator is a contact, name matches, has billing history. If the top two are tied on all of those, the case is flagged **low confidence** and the reviewer can pick which record to keep.

### What each case becomes

| Finding | Proposal |
| --- | --- |
| Confident match, nothing differs | No proposal. Listed under "Clean matches" with its evidence. |
| Name differs from the website | Rename. Tagged `rename` (outdated name) or `rename cosmetic` (same words, different spelling). |
| Wrong or missing parent | See the SOP below. |
| Zip, city, care type or status differs | Field fix. |
| Extra accounts at the same building | Mark each `Inactive` with `duplicate_of_account` set to the kept account. |
| No account at that address | Create one under the operator. |
| Account under the operator, not on the website, another owner's account at the same address | It was sold. See the SOP below. |
| Account under the operator, not on the website, no other trace | `Needs Review` plus a note. The parent is kept, because the new owner is unknown. |

### The billing SOP

One function decides it (`is_billing_locked` in `matcher.py`): lifetime revenue above zero **and** outstanding AR above zero.

- **Locked:** the existing account is not touched. A new account is created under the correct parent and the old account's `chow_current_account` is set to the new account's id. That is the only field written on the old account.
- **Not locked:** the existing account is re-parented directly.
- **Sold away from the operator and locked** (Sandusky): the new owner's account already exists in the CRM, so nothing is created. The old account gets the CHOW link to it. This is an interpretation: the SOP as written says to create a new account, but creating one here would add a duplicate of the account the new owner already has.

The check runs twice: when the proposal is built, and again against live data at the moment of approval. If AR shows up in between, the write is refused.

### Nothing writes without approval

- The pipeline's CRM client is built read only and raises on any write.
- `apply.py` is the only code that writes, and it is only called from the Approve button.
- Before each write it re-reads the account. If the fields no longer hold the values the proposal was built on, the proposal is marked stale and nothing is written.
- Every API write is logged in the `audit` table and shown on the applied card.

### Safe to re-run

- A proposal's identity is a fingerprint of what it would change (case, accounts, field values). It never includes the run or the date. Tomorrow's run finds the same row.
- Rejected proposals are never raised again. If the underlying facts change, the fingerprint changes and a new proposal appears.
- Applied changes are not raised again because the matcher reads the CRM's current state first: accounts with `duplicate_of_account` or `chow_current_account` set are treated as resolved.
- An applied change that someone later reverts in the CRM is reopened, with a line saying so.
- A pending proposal the data no longer supports is marked superseded.
- A multi-step proposal (create, then link) saves progress after each step and looks for an existing account before creating, so a retry cannot create twice.
- A failed write is not a decision. If nothing landed, the next run rebuilds the proposal from current data and asks again. If part of it landed, the saved progress is kept so Retry finishes the remaining steps.
- A lock file prevents two runs at once.

### A short scrape must not look like a sale

If the scraper misses locations, their healthy accounts would look like "no longer on the website". Three layers guard that:

1. Any page that fails to load or parse stops the run.
2. The directory's own "N communities listed" must equal the number found, or the run stops.
3. A scrape below 90 percent of the last good run stops the run.

A smaller drop can be a real sale, so it goes through, but the run names the locations that went missing and every removal proposal in that run is marked low confidence with a caution line. If they are still missing the next day, the caution drops away.

### Ownership history

Each approved change adds a row to `ownership_history`: account, event, former and current name, former and current parent, related account, when it was detected, when it was applied, and the source page. The review app shows it as a timeline. Renames and parent moves also stamp the former name and former parent into the CRM `note`, so a rep can still search the old name.

## Daily schedule

- `ops/crontab.txt`: the cron entry (and the Windows Task Scheduler equivalent).
- `.github/workflows/daily-sync.yml`: the same job as a GitHub Actions workflow, with the queue restored and saved around the run. It is switched off in this repository because it needs a `CRM_TOKEN` secret; add the secret and enable the workflow to turn it on.
- `.github/workflows/tests.yml`: runs the offline tests on every push.

The scheduled job only builds the queue. Review happens whenever a person opens the app.

The job and the review app must share one queue database. Cron on the machine that runs the app is the real schedule here. The Actions workflow keeps its own copy of the queue in a cache, so it would not see rejections made in a local app; treat it as the hosted variant, to be pointed at a shared database (Postgres) together with a hosted review app.

## Tests

`tests/test_sync.py` runs offline against `tests/fixtures`, a snapshot of the sandbox's untouched starting state, and a fake CRM. The end-to-end test approves every proposal and then asserts that a second run finds nothing to propose, that every website location has exactly one clean match, and that no billing-locked account changed in any field other than the CHOW link.

## Choices worth knowing about

- **Phone is evidence, not a correction.** The brief scopes the scrape to name, address and care offerings, so a different phone number is never proposed as a change.
- **A PO Box is left alone.** It is a valid billing address. `REPLACE_PO_BOX` in `config.py` flips that.
- **Cosmetic renames are proposed, not auto-applied.** The reviewer decides whether the CRM should carry the website's exact spelling.
- **Kettering is a real judgment call.** Three stale accounts, three different owners, no phone, contact or billing signal to separate them. The tool proposes keeping the Cedar Trail record, because the website's About page names Cedar Trail as the most recent group to join. That is a tie-break, not evidence about Kettering itself, so the case is flagged low confidence and the reviewer can choose.
- **Two facilities sharing one address** (for example a nursing unit and assisted living on one campus) would be treated as one. Not present in this data; care type would be the next signal to add.
