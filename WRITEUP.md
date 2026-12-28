# Writeup

## Matching approach

The website is the source of truth and the CRM is what gets corrected. The scraper follows links instead of counting pages, which caught a 35th community that is only linked from the home page. An account matches a location when it is the same building: same state, same house number, same street after normalizing. A name alone never matches, which keeps Amberly Manor in Ohio apart from the one in Colorado. Each location becomes one review card: clean match, rename, parent fix, duplicate, new account, or no longer on the website.

One function applies the billing SOP. Revenue plus open AR means the old account is left alone, a new one is created under the right parent, and the only field written on the old account is the CHOW link. It is checked again at the moment of approval. Kettering was the real judgment call: three stale accounts and nothing to separate them. The tool flags it low confidence and I chose which record to keep. Re-runs are safe because a proposal's identity is what it would change, never the run that found it.

## How I used AI tools

I built this with Claude Code. I had it read every location page and every account first, so there was a hand-checked answer key before any code. I then had a second model (Grok) review the code and the judgment calls. It agreed on all eight calls and found three gaps, which I fixed. I checked the work with 29 offline tests, including one that approves everything against a fake CRM and confirms no account with revenue and open AR changed beyond the CHOW link. No LLM runs inside the pipeline, and I reviewed every card myself before approving.

## What I'd build next

1. Ownership history as a related CRM object: every past owner and past name with dates, the way call history sits on an account. The tool already logs this.
2. More operators and outside sources such as CMS ownership data, so a facility that leaves one operator is linked to its new owner automatically.
3. Contact carry-over on duplicates, a daily change digest, and auto-approval for the proven high confidence changes.

Design detail is in the [README](README.md).
