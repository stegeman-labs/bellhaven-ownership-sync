# Writeup (draft for the submission form)

AJ: this is a draft in your voice. Edit anything that does not sound like you before you paste it.

## Matching approach

The website is the source of truth for what Bellhaven owns today. The CRM is the thing being corrected.

**Scraper.** It follows links instead of counting pages. That mattered twice. The directory lists 34 communities but the home page says 35, and the 35th (Findlay) is only linked from a home page announcement. Also, asking for a page past the end returns the last page again, so a loop that waits for an empty page never stops. A page that will not parse stops the run instead of producing a short list.

**Matching.** An account matches a location when it is the same building: same state, same house number, same street after normalizing things like Northwest and NW or Pike and Pk, and the same city or zip. The house number is a hard gate. If the CRM only has a PO Box, I require the same name plus a second signal, either the phone or the website's administrator showing up as a contact on the account. A name by itself never matches. That is what keeps Amberly Manor in Ohio apart from Amberly Manor in Colorado, Carlisle PA apart from New Carlisle OH, and Bellhaven at Union Square apart from Union Square Senior Living down the road. The app shows those near misses so the reviewer can see they were considered.

**Classification.** Each location, and each Bellhaven account the website no longer lists, becomes one card:

- Clean match: no proposal, listed with its evidence.
- Outdated name: rename, with the old name kept in the note.
- Wrong parent: the billing SOP decides (below).
- Extra accounts at the same building: marked Inactive with duplicate_of_account pointing at the one kept.
- No account: create one under Bellhaven.
- Under Bellhaven but gone from the website: if another owner's account sits at the same address it was sold. If there is no trace, I set Needs Review with a note and keep the parent, because I do not know the new owner and I would rather a person confirm than guess.

**The SOP.** One function checks it: revenue history and open AR. If both, the old account is not touched, a new account is created under the right parent, and the only field written on the old account is chow_current_account. If not, it is re-parented directly. Tiffin and Marietta went the CHOW route. Lima and Findlay had revenue but no open AR, so they moved directly. Sandusky was the reverse case: Bellhaven sold it to Millstone, it has revenue and open AR, and Millstone's account already exists. So nothing new is created and the old account just gets the CHOW link. That is my interpretation of the SOP: it says to create a new account, but here the new owner's account already exists and creating another would add a duplicate. The check runs again against live data at the moment of approval, so AR that appears after the proposal was built still blocks the move.

**Judgment calls I made.**

- Kettering has three stale accounts under three different owners and nothing to tell them apart. I kept the Cedar Trail record because the About page names Cedar Trail as the most recent group to join. That is a tie-break, not proof, so the tool flags it low confidence and lets the reviewer pick a different record. Keeping one existing record beats creating a fourth.
- Phone numbers differ a lot between the site and the CRM. The brief scoped the scrape to name, address and care offerings, so phone is used as evidence and never proposed as a change.
- Ashtabula's CRM address is a PO Box. That is a valid billing address, so I matched on name, phone and administrator and left it.
- Four names differ only in spelling. I approved three of them so the CRM carries the operator's own wording (for example "Rehab and Nursing" became "Rehabilitation & Nursing"). I rejected the fourth, The Arbors at Bellhaven - Dayton, because the only difference is a leading "The" and a dash. It is the one item in the queue I rejected, and it has not been proposed again since.

**Safe re-runs.** A proposal's identity is a hash of what it would change, never the run or the date. Rejected items stay rejected. Applied items do not come back because the matcher reads the CRM's current state first. If someone reverts an applied change, it is reopened. A short scrape cannot turn into removals: a page that fails to parse stops the run, the directory's own count has to match what was found, and a drop of more than 10 percent stops the run. A smaller drop goes through but every removal is marked low confidence and names what went missing.

## How I used AI tools

I built this with Claude Code. I gave it the brief, pointed it at the site and the sandbox, and had it read every location page and every account before writing any code, so there was a hand-checked answer key to test the matcher against. I also sent the code and the judgment calls to a second model (Grok) for an independent review and had Claude make the final call. Grok reran the tests and the fixtures offline, cross-checked all 35 locations against the 121 accounts, and agreed with all eight judgment calls. It also found three gaps in how the system behaves over time, which I fixed: a failed write was being treated like a rejection, the short-scrape guard would have let up to seven missing locations through, and spelling-only renames were not keeping the old name in the note.

How I checked its work:

- The matcher is a pure function, so it is tested offline against a snapshot of the sandbox. There are 28 tests.
- One test approves every proposal against a fake CRM, runs the pipeline again, and asserts there is nothing left to propose, that all 35 locations have exactly one clean match, and that no account with revenue and open AR changed in any field except the CHOW link.
- The pipeline's CRM client is read only. The only code that writes runs from the Approve button, and I reviewed every card myself before approving.
- No LLM runs inside the pipeline. The rules are deterministic, so the same inputs always give the same proposals and every decision can be explained.

## What I'd build next

1. **Ownership history as a real CRM object.** The tool already keeps an ownership history table: for each change, the former and current name, former and current parent, the related account, when it was detected and when it was applied. With full CRM access I would make that a related list on the account, the same way call summaries hang off an account, so a rep can see every past owner and past name with dates. It also makes the next sale easier to spot: a facility that has changed hands twice in three years is worth watching.
2. **More operators.** The scraper is the only operator-specific part. Add one small scraper per operator site and run the same matcher. Then a facility that leaves one operator's site and appears on another's is linked automatically instead of landing in Needs Review.
3. **Outside sources for ownership.** CMS publishes ownership and change of ownership data for nursing homes. That would confirm sales the website only hints at and give real effective dates.
4. **Contacts.** Move contacts from a retired duplicate to the surviving account as its own proposal, and flag an administrator on the website who is not a contact yet. The Owosso duplicate still holds an admissions director who should follow the surviving account.
5. **Daily change digest.** The tool already stores every location with the first and last run it was seen in. A short daily summary of what changed on the website (new, removed, renamed, address or care change) would give sales ops something to read each morning.
6. **Undo.** Every write is logged with the before values. Generate the reverse writes as a new proposal that also needs approval, so a wrong approval can be backed out cleanly.
7. **Shared queue and alerts.** Move the queue from SQLite to Postgres so the scheduled job and several reviewers share it, and post a daily summary to Slack with the new items and anything low confidence.
8. **Auto-approve the boring ones.** After enough reviewed history, let high confidence cosmetic fixes apply on their own and keep people on parent changes, CHOW and anything ambiguous.
