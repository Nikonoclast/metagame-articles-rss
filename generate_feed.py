"""Builds feed.xml from the article archive on metagame.info.

Reads the archive pages directly (newest first), remembers every article it
has seen in metagame-articles.json, and always writes a feed, even if the
website is unreachable this run (it just reuses what it remembered).
"""

import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

import feedlib

BASE = "https://metagame.info"
ARCHIVE = f"{BASE}/en-us/mtg/articles"
HISTORY_FILE = "metagame-articles.json"
OUTPUT_FILE = "feed.xml"
FEED_URL = f"{feedlib.SITE_BASE}/feed.xml"
MAX_PAGES = 8           # pages to read on the very first run
INCREMENTAL_PAGES = 3   # pages to read on later runs (new articles are always on top)
MAX_ITEMS = 100
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

GOOGLE_NEWS = (
    "https://news.google.com/rss/search?"
    "q=site:metagame.info/en-us/mtg/articles+when:30d&hl=en-US&gl=US&ceid=US:en"
)

DATE = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2},\s+\d{4}"
DATE_RE = re.compile(DATE)
ARTICLE_PATH = re.compile(r"^/en-us/mtg/articles/([^/]+)/?$")


def find_title(anchor, text, date_match, slug):
    heading = anchor.find(["h1", "h2", "h3", "h4", "h5", "h6"])
    if heading:
        title = feedlib.clean(heading.get_text(" ", strip=True))
        if title:
            return title
    # Archive cards read: "<title> article <title> shoppingmode <category> ..."
    match = re.match(r"^(.+?)\s+article\s+\1(?:\s|$)", text)
    if match:
        return match.group(1)
    match = re.match(r"^(.+?)\s+article\s+(?:shoppingmode|face)\b", text)
    if match:
        return match.group(1)
    # Sidebar cards read: "<category> · by <author> · <date> <title>"
    after = text[date_match.end():].strip()
    if after:
        return after
    return slug.replace("-", " ").title()


def parse_card(anchor):
    """Turn one <a> tag into an article dict, or None if it isn't an article card."""
    parsed = urlparse(urljoin(BASE, anchor.get("href", "")))
    if parsed.netloc not in ("metagame.info", "www.metagame.info"):
        return None
    match = ARTICLE_PATH.match(parsed.path)
    if not match:
        return None
    slug = match.group(1)

    text = feedlib.clean(anchor.get_text(" ", strip=True))
    date_match = DATE_RE.search(text)
    if not date_match:
        return None  # e.g. translated duplicate links in the sidebar
    try:
        published = datetime.strptime(date_match.group(0), "%b %d, %Y")
    except ValueError:
        return None
    published = published.replace(tzinfo=timezone.utc)

    author = category = ""
    found = re.search(r"\bface\s+(.+?)\s+" + DATE, text)
    if found:
        author = found.group(1)
    found = re.search(r"\bshoppingmode\s+(.+?)\s+favorite\b", text)
    if found:
        category = found.group(1)
    if not author:
        found = re.search(r"\bby\s+(.+?)\s+·\s+" + DATE, text)
        if found:
            author = found.group(1)
    if not category:
        found = re.match(r"^(.+?)\s+·\s+by\b", text)
        if found:
            category = found.group(1)

    description = category
    if author:
        description = f"{category} - by {author}" if category else f"By {author}"

    return {
        "title": find_title(anchor, text, date_match, slug),
        "link": f"{BASE}/en-us/mtg/articles/{slug}",
        "published": feedlib.to_iso(published),
        "source": "site",
        "author": author,
        "category": category,
        "description": description,
    }


def extract_cards(soup):
    cards = {}
    for anchor in soup.find_all("a", href=True):
        card = parse_card(anchor)
        if not card:
            continue
        existing = cards.get(card["link"])
        if existing is None or len(card["title"]) > len(existing["title"]):
            cards[card["link"]] = card
    return cards


def normalize(title):
    """Lower-case letters and digits only, for comparing titles."""
    return re.sub(r"[^a-z0-9]+", "", title.lower())


def fetch_as_browser(url):
    """Retry a blocked page using a real-Chrome-style connection (if available)."""
    try:
        from curl_cffi import requests as browser_requests
    except ImportError:
        raise requests.RequestException("browser-style fetching is not installed")
    try:
        response = browser_requests.get(url, impersonate="chrome", timeout=30)
    except Exception as error:  # the library raises its own error types
        raise requests.RequestException(str(error))
    if response.status_code != 200:
        raise requests.RequestException(f"HTTP {response.status_code} for {url}")
    return response.text


def get_page(session, url):
    try:
        return feedlib.fetch_text(session, url)
    except requests.RequestException as first_error:
        print(f"Normal request failed ({first_error}); retrying like a browser")
        try:
            return fetch_as_browser(url)
        except requests.RequestException as second_error:
            print(f"Browser-style request failed too: {second_error}")
            raise first_error


def fetch_google_news(session):
    """Backup source: Google News' feed of metagame.info articles."""
    root = ET.fromstring(feedlib.fetch_text(session, GOOGLE_NEWS).encode("utf-8"))
    items = []
    for node in root.iter("item"):
        title = (node.findtext("title") or "").strip()
        link = (node.findtext("link") or "").strip()
        source = (node.findtext("source") or "").strip()
        if source and title.endswith(f" - {source}"):
            title = title[: -len(source) - 3]
        try:
            moment = parsedate_to_datetime(node.findtext("pubDate") or "")
        except (TypeError, ValueError):
            continue
        if not title or not link or feedlib.is_future(moment):
            continue
        items.append({
            "title": feedlib.clean(title),
            "link": link,
            "published": feedlib.to_iso(moment),
            "source": "google",
            "author": "",
            "category": "",
            "description": "",
        })
    return items


def main():
    history = feedlib.load_history(HISTORY_FILE)
    session = feedlib.make_session(USER_AGENT)
    session.headers.update({
        "Referer": "https://www.google.com/",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-User": "?1",
    })
    collected = {}
    fetch_error = None

    page_limit = INCREMENTAL_PAGES if history else MAX_PAGES
    for page in range(1, page_limit + 1):
        url = ARCHIVE if page == 1 else f"{ARCHIVE}?page={page}"
        try:
            page_html = get_page(session, url)
        except requests.RequestException as error:
            fetch_error = error
            print(f"Could not load {url}: {error}")
            break

        cards = extract_cards(BeautifulSoup(page_html, "html.parser"))
        print(f"Page {page}: found {len(cards)} articles")
        if not cards:
            break

        unknown = [link for link in cards if link not in history and link not in collected]
        for link, card in cards.items():
            collected.setdefault(link, card)

        # Once a whole page is already known there is nothing older to find.
        if history and not unknown:
            break
        time.sleep(1)

    # Titles we already hold from the real website.
    site_titles = {normalize(c["title"]) for c in collected.values()}
    site_titles |= {normalize(i["title"]) for i in history.values() if i.get("source") != "google"}

    # Drop backup (Google) entries once the real article is known.
    for link in [l for l, i in history.items()
                 if i.get("source") == "google" and normalize(i["title"]) in site_titles]:
        del history[link]

    # The website could not be read at all: use Google News for new articles.
    backup_ok = False   # True when Google News answered with a real list
    if not collected and fetch_error:
        print("Website blocked this run; trying the Google News backup")
        try:
            known_titles = site_titles | {normalize(i["title"]) for i in history.values()}
            google_items = fetch_google_news(session)
            for item in google_items:
                if item["link"] not in history and normalize(item["title"]) not in known_titles:
                    collected[item["link"]] = item
            backup_ok = len(google_items) > 0
            print(f"Google News returned {len(google_items)} articles; {len(collected)} are new")
        except (requests.RequestException, ET.ParseError) as error:
            print(f"Google News backup failed too: {error}")

    if not collected and not history:
        print("ERROR: no articles found and nothing saved from earlier runs.")
        sys.exit(1)

    items = feedlib.merge_items(history, list(collected.values()), MAX_ITEMS)
    new_count = sum(1 for item in items if item["link"] not in history)

    feedlib.save_history(HISTORY_FILE, items)
    feedlib.write_text(
        OUTPUT_FILE,
        feedlib.build_rss(
            title="Metagame.info - Magic: The Gathering Articles",
            link=ARCHIVE,
            description="Latest Magic: The Gathering articles from Metagame.info",
            feed_url=FEED_URL,
            items=items,
        ),
    )
    print(f"Wrote {OUTPUT_FILE}: {len(items)} articles ({new_count} new)")

    if fetch_error and backup_ok:
        # The website is blocked but the backup works: not a failure.
        print("::notice::metagame.info blocked direct access; Google News was used instead.")
    elif fetch_error:
        sys.exit(1)  # neither the website nor the backup worked: flag it


if __name__ == "__main__":
    main()
