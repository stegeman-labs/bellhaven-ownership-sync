"""Scrape every community from the operator website.

Discovery is link based, not page-number based:
  * start at the home page, About page and the directory
  * follow every directory pagination link once (the site answers out-of-range
    page numbers with the last page again, so counting pages would loop)
  * collect every /communities/<slug> link seen anywhere, which also catches a
    community that is announced on the home page but missing from the directory
Any detail page that does not parse cleanly raises ScrapeError, so a markup
change stops the run instead of silently producing a short list.
"""
import re
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser

from . import config

DETAIL_RE = re.compile(r"^/communities/([a-z0-9][a-z0-9-]*)$")
LISTING_RE = re.compile(r"^/communities(\?page=\d+)?$")
ADDRESS_RE = re.compile(r"^(?P<city>.+?),\s*(?P<state>[A-Z]{2})\s+(?P<zip>\d{5})(?:-\d{4})?$")
SEEDS = ["/", "/about", "/communities"]


class ScrapeError(RuntimeError):
    pass


class _Page(HTMLParser):
    """Pulls out links, the <h1>, and the <dt>/<dd> pairs of a detail page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self.h1, self.fields, self.badges, self.text = [], "", {}, {}, []
        self._in_h1 = self._in_dt = self._in_dd = self._in_badge = False
        self._label = ""

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        elif tag == "h1":
            self._in_h1 = True
        elif tag == "dt":
            self._in_dt, self._label = True, ""
        elif tag == "dd":
            self._in_dd = True
            self.fields[self._label] = ""
            self.badges[self._label] = []
        elif tag == "br" and self._in_dd:
            self.fields[self._label] += "\n"
        elif tag == "span" and self._in_dd and "badge" in attrs.get("class", ""):
            self._in_badge = True
            self.badges[self._label].append("")

    def handle_endtag(self, tag):
        if tag == "h1":
            self._in_h1 = False
        elif tag == "dt":
            self._in_dt, self._label = False, self._label.strip()
        elif tag == "dd":
            self._in_dd = False
        elif tag == "span":
            self._in_badge = False

    def handle_data(self, data):
        self.text.append(data)
        if self._in_h1:
            self.h1 += data
        elif self._in_dt:
            self._label += data
        elif self._in_dd:
            if self._in_badge:
                self.badges[self._label][-1] += data
            else:
                self.fields[self._label] += data


def _fetch(path):
    request = urllib.request.Request(config.BASE_URL + path, headers={"User-Agent": config.USER_AGENT})
    last_error = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=config.HTTP_TIMEOUT) as response:
                return response.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError) as error:
            last_error = error
            if isinstance(error, urllib.error.HTTPError) and error.code < 500:
                break
            time.sleep(1 + attempt)
    raise ScrapeError(f"could not fetch {path}: {last_error}")


def _parse(html):
    page = _Page()
    page.feed(html)
    return page


def parse_detail(slug, html, sources=()):
    page = _parse(html)
    fields = {k.lower(): v for k, v in page.fields.items()}
    badges = {k.lower(): v for k, v in page.badges.items()}
    lines = [line.strip() for line in fields.get("address", "").split("\n") if line.strip()]
    match = ADDRESS_RE.match(lines[-1]) if len(lines) >= 2 else None
    name = " ".join(page.h1.split())
    if not name or not match:
        raise ScrapeError(f"/communities/{slug}: could not read name and address (markup changed?)")
    return {
        "slug": slug,
        "name": name,
        "street": " ".join(lines[:-1]),
        "city": match["city"].strip(),
        "state": match["state"],
        "zip": match["zip"],
        "care_offerings": [b.strip() for b in badges.get("care offerings", []) if b.strip()],
        "administrator": " ".join(fields.get("administrator", "").split()),
        "phone": " ".join(fields.get("phone", "").split()),
        "url": f"{config.BASE_URL}/communities/{slug}",
        "found_on": sorted(sources),
    }


def scrape(fetch=_fetch, delay=None):
    """Returns (locations, warnings). `fetch` is injectable so tests run offline."""
    delay = config.SCRAPE_DELAY_SECONDS if delay is None else delay
    queue, seen_pages, found, warnings = list(SEEDS), set(), {}, []
    listed_count = None
    while queue:
        path = queue.pop(0)
        if path in seen_pages or len(seen_pages) > 200:
            continue
        seen_pages.add(path)
        page = _parse(fetch(path))
        for href in page.links:
            detail = DETAIL_RE.match(href)
            if detail:
                found.setdefault(detail.group(1), set()).add("directory" if path.startswith("/communities") else path)
            elif LISTING_RE.match(href) and href not in seen_pages:
                queue.append(href)
        if path.startswith("/communities"):
            count = re.search(r"(\d+)\s+communities listed", " ".join(page.text))
            if count:
                listed_count = int(count.group(1))
        time.sleep(delay)

    if not found:
        raise ScrapeError("no community links found on the website")
    in_directory = sum(1 for sources in found.values() if "directory" in sources)
    if listed_count is not None and listed_count != in_directory:
        raise ScrapeError(f"directory says {listed_count} communities listed but {in_directory} were found; partial scrape")

    locations = []
    for slug, sources in found.items():
        locations.append(parse_detail(slug, fetch(f"/communities/{slug}"), sources))
        time.sleep(delay)
    for location in locations:
        if "directory" not in location["found_on"]:
            warnings.append(f"{location['name']} is not in the directory; linked only from {', '.join(location['found_on'])}")
    return sorted(locations, key=lambda l: l["slug"]), warnings
