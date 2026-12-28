"""Settings in one place. Everything a reviewer might want to tune lives here."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv():
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()

BASE_URL = os.environ.get("BELLHAVEN_BASE_URL", "https://analyst-assessment-production.up.railway.app").rstrip("/")
API_URL = BASE_URL + "/api/v1"
CRM_TOKEN = os.environ.get("CRM_TOKEN", "")
DB_PATH = Path(os.environ.get("SYNC_DB", ROOT / "data" / "sync.db"))

# The operator whose website is the source of truth, as named in the CRM.
TARGET_PARENT_NAME = "Bellhaven Senior Living"

# Website care offering -> CRM care_type value.
CARE_MAP = {
    "Assisted Living": "Assisted Living",
    "Memory Support": "Memory Care",
    "Short-Term Rehabilitation & Nursing": "Skilled Nursing",
    "Independent Living": "Independent Living",
}

# Tie-break hint only. Source: the site's About page ("In 2025 we welcomed the
# Harborview Care Group family ... in 2026 ... communities joining us from Cedar
# Trail"). When several stale accounts sit at one address and nothing else
# separates them, the record under the most recent prior owner is kept. A case
# decided by this hint is always flagged low confidence for the reviewer.
PREDECESSOR_YEAR = {
    "Cedar Trail Communities": 2026,
    "Harborview Care Group": 2025,
}

# Matching thresholds.
NAME_SAME = 0.85        # token overlap at or above this = same name, different spelling
NAME_NEAR_MISS = 0.6    # shown to the reviewer as "considered and rejected"
STREET_FUZZ = 0.9       # typo tolerance on the street text once the house number agrees

# A PO Box is a valid billing address, so it is not overwritten with the
# physical street from the website. Flip to True to propose that change.
REPLACE_PO_BOX = False

# Daily-run safety. Three layers, because a short scrape would otherwise turn
# into "this account left the operator" proposals for healthy accounts:
#   1. any page that fails to load or parse stops the run (scraper.py)
#   2. the directory's own "N communities listed" must equal what was found
#   3. a scrape below this share of the last good run stops the run
# A smaller drop can be a real sale, so it is allowed through, but every
# removal proposal is then marked low confidence and names what went missing.
MIN_SCRAPE_RATIO = 0.9

SCRAPE_DELAY_SECONDS = 0.05
HTTP_TIMEOUT = 20
USER_AGENT = "ownership-sync/1.0 (daily CRM reconciliation)"
