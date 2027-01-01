"""RSS feed fetcher with parallel async fetching.

Also supports feed-less sites via ``parse_html_listing`` / ``fetch_html_sources``:
some sources publish no RSS/Atom and are not indexed by Google News, so we scrape
their server-rendered listing pages for article links + titles instead.
"""

import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from string import Formatter
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import feedparser
import httpx
import lxml.etree
import lxml.html

from news.changelog_delta import changelog_delta, select_predecessor
from news.models import Article
from news.processor import fold, html_to_text

logger = logging.getLogger(__name__)

_REQUEST_TIMEOUT = 30
_RETRY_STATUSES = frozenset({429, 502, 503, 504})
_RETRY_BACKOFF = (3.0, 8.0)
_RETRY_WAIT_CAP = 15.0
_MAX_CONCURRENT = 10

# API source walk: page size per section listing, and sections that carry
# editorial boilerplate rather than articles.
_API_PAGE_SIZE = 100
_API_SKIP_SECTIONS = frozenset({"about"})

# Changelog sources: vendor release notes that publish no feed. Two layouts are
# in the wild, both keyed on a "Month D, YYYY" entry date. The day is optionally
# an ordinal: the platform page writes 33 of its 130 dated headings as
# "April 9th, 2025", and a pattern that misses them does not skip those entries,
# it welds each one into the body of the entry above.
_CHANGELOG_DATE = r"[A-Z][a-z]+ \d{1,2}(?:st|nd|rd|th)?, \d{4}"
_CHANGELOG_ORDINAL_RE = re.compile(r"(?<=\d)(?:st|nd|rd|th)(?=,)")
_CHANGELOG_HEADING_RE = re.compile(rf"^#{{1,4}}[ \t]+({_CHANGELOG_DATE})[ \t]*$", re.MULTILINE)
# Every quantifier here is disjoint from its neighbour, which is what keeps the
# match linear. The original ``[ \t]+(.+?)[ \t]*$`` overlapped twice over: ``.``
# matches a space, so the separator and the capture competed for the same run,
# and the lazy capture competed again with the trailing whitespace group. On a
# whitespace-heavy heading that backtracks super-linearly, and the input is a
# 471 KB document served by a third party. Requiring ``\S`` first also means a
# heading with no text is not a model heading, which is the right reading.
_CHANGELOG_MODEL_SPLIT_RE = re.compile(r"^##[ \t]+(\S.*)$", re.MULTILINE)
_CHANGELOG_ACCORDION_RE = re.compile(
    rf'<Accordion title="({_CHANGELOG_DATE})">\n(.*?)\n[ \t]*</Accordion>', re.DOTALL
)
_CHANGELOG_INDENT_RE = re.compile(r"^[ \t]{1,4}", re.MULTILINE)


def normalize_rss_entry(entry: dict[str, Any], source_config: dict[str, Any]) -> Article:
    """Convert feedparser entry to Article model.

    Args:
        entry: feedparser entry dictionary
        source_config: source configuration with name, category, tier, language

    Returns:
        Article instance with normalized fields
    """
    # Extract title and url (required)
    title = entry.get("title", "")
    url = entry.get("link", "")

    # Extract author (optional)
    author = entry.get("author", "")

    # Extract summary/description (optional)
    summary = ""
    if "summary" in entry:
        summary = entry["summary"]
    elif "description" in entry:
        summary = entry["description"]

    # Extract content (optional)
    content = ""
    if "content" in entry and entry["content"]:
        # feedparser stores content as list of dicts with 'value' key
        content = entry["content"][0].get("value", "")
    elif summary:
        content = summary

    # Extract published date (optional)
    published_at = None
    if "published_parsed" in entry and entry["published_parsed"]:
        parsed = entry["published_parsed"]
        published_at = datetime(
            parsed[0],
            parsed[1],
            parsed[2],
            parsed[3],
            parsed[4],
            parsed[5],
            tzinfo=UTC,
        )
    elif "updated_parsed" in entry and entry["updated_parsed"]:
        parsed = entry["updated_parsed"]
        published_at = datetime(
            parsed[0],
            parsed[1],
            parsed[2],
            parsed[3],
            parsed[4],
            parsed[5],
            tzinfo=UTC,
        )
    elif "published" in entry:
        try:
            published_at = parsedate_to_datetime(entry["published"])
        except (TypeError, ValueError):
            pass

    if published_at is None:
        # Fall back to first-seen. Some feeds carry no date at all -- the four
        # GitHubTrendingRSS feeds are the live example, a daily-regenerated list
        # with no per-item timestamp.
        #
        # None used to survive all the way to the INSERT, where published_at is
        # NOT NULL, and storage.insert_article booked the resulting IntegrityError
        # as a duplicate URL. Every article from every dateless feed was therefore
        # discarded in silence and its source reported "(never)" in the footer.
        # First-seen is also the honest value: a feed that will not say when an
        # item was published is telling us only that it is current now.
        published_at = datetime.now(UTC)

    # Create article with source metadata
    return Article(
        url=url,
        title=title,
        source=source_config["name"],
        content=content,
        categories=[source_config["category"]],
        language=source_config["language"],
        author=author,
        published_at=published_at,
        summary=summary,
    )


def parse_rss_feed(xml_content: str, source_config: dict[str, Any]) -> list[Article]:
    """Parse RSS/Atom feed XML and extract articles.

    Args:
        xml_content: Raw XML content of RSS/Atom feed
        source_config: source configuration with name, category, tier, language

    Returns:
        List of Article instances
    """
    feed = feedparser.parse(xml_content)
    articles = []
    # An exchange's announcement feed carries every listed issuer. `issuers` keeps
    # the tracked tickers, read from the helex company data each item carries.
    issuers = set(source_config.get("issuers") or [])

    for entry in feed.entries:
        # Skip entries without required fields
        if not entry.get("link") or not entry.get("title"):
            continue
        if issuers and entry.get("hlxcd_company-ticker-symbol", "").strip() not in issuers:
            continue

        article = normalize_rss_entry(entry, source_config)
        company = entry.get("hlxcd_company-name", "").strip()
        if issuers and company:
            # Filing titles are generic ("ANNOUNCEMENT ON PURCHASE OF OWN SHARES")
            # and repeat across issuers and across weeks, so the company name goes in
            # the title and the filing time in the body: without both, next month's
            # board notice hashes like this month's and is dropped as a duplicate.
            article.title = f"{company}: {article.title}"
            article.content = f"{article.published_at:%Y-%m-%d %H:%M} {article.content}"
        articles.append(article)

    return articles


# Third-party XML: never resolve entities or reach the network while parsing it.
_SAFE_XML_PARSER = lxml.etree.XMLParser(resolve_entities=False, no_network=True)


def _sitemap_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.strip()).astimezone(UTC)
    except ValueError:
        return None


def parse_news_sitemap(xml_content: bytes | str, source_config: dict[str, Any]) -> list[Article]:
    """Extract articles from a Google News sitemap (outlets that publish no RSS).

    Each <url> carries the article link, its headline and its publication time,
    and nothing else, so the article body stays empty: give such a source
    min_words: 0, and require_mention if it covers everything the outlet prints.

    Args:
        xml_content: Raw sitemap XML
        source_config: source configuration with name, category, language

    Returns:
        List of Article instances; empty when the markup is not a news sitemap
    """
    raw = xml_content.encode("utf-8") if isinstance(xml_content, str) else xml_content
    try:
        root = lxml.etree.fromstring(raw, parser=_SAFE_XML_PARSER)
    except lxml.etree.XMLSyntaxError:
        return []

    articles: list[Article] = []
    # {*} matches any namespace: the sitemap and sitemap-news namespaces are
    # identifiers, and matching by local name also accepts a variant URI.
    for node in root.findall("{*}url"):
        url = (node.findtext("{*}loc") or "").strip()
        title = " ".join((node.findtext("{*}news/{*}title") or "").split())
        if not url or not title:
            continue
        published_at = (
            _sitemap_datetime(node.findtext("{*}news/{*}publication_date"))
            or _sitemap_datetime(node.findtext("{*}lastmod"))
            or datetime.now(UTC)
        )
        articles.append(
            Article(
                url=url,
                title=title,
                source=source_config["name"],
                content="",
                categories=[source_config["category"]],
                language=source_config["language"],
                published_at=published_at,
            )
        )
    return articles


# A plain sitemap gives a page's address and when it last changed, nothing else, so
# each new page is fetched once for its title and description. Capped per run: a
# site redesign that touches every lastmod must not become hundreds of requests.
_SITEMAP_MAX_PAGES = 10


def parse_sitemap(
    xml_content: bytes | str, source_config: dict[str, Any], now: datetime | None = None
) -> list[tuple[str, datetime]]:
    """Recent pages from a plain sitemap: (url, lastmod), newest first.

    Kept: a page whose path contains one of the source's ``include`` fragments and
    whose lastmod falls within ``max_age_hours`` (72 by default). lastmod is a
    modification time, so an edited old post comes back; the store's url key drops
    it as a repeat. Undated pages are skipped: nothing says they are new.
    """
    raw = xml_content.encode("utf-8") if isinstance(xml_content, str) else xml_content
    try:
        root = lxml.etree.fromstring(raw, parser=_SAFE_XML_PARSER)
    except lxml.etree.XMLSyntaxError:
        return []
    include = source_config.get("include") or ["/"]
    horizon = (now or datetime.now(UTC)) - timedelta(
        hours=float(source_config.get("max_age_hours", 72))
    )
    entries = []
    for node in root.findall("{*}url"):
        url = (node.findtext("{*}loc") or "").strip()
        modified = _sitemap_datetime(node.findtext("{*}lastmod"))
        if not url or modified is None or modified < horizon:
            continue
        if any(fragment in urlsplit(url).path for fragment in include):
            entries.append((url, modified))
    entries.sort(key=lambda e: e[1], reverse=True)
    return entries


def page_title_and_description(html_content: str) -> tuple[str, str]:
    """A page's title, without a trailing " \\ Site" or " | Site", and its meta description."""
    try:
        doc = lxml.html.fromstring(html_content)
    except (lxml.etree.ParserError, ValueError):
        return "", ""
    title = " ".join((doc.findtext(".//title") or "").split())
    for separator in (" \\ ", " | "):
        head, found, site = title.rpartition(separator)
        if found and head and len(site) <= 40:
            title = head
            break
    description = ""
    for meta in doc.iter("meta"):
        if (meta.get("name") or meta.get("property") or "").lower() in (
            "description",
            "og:description",
        ):
            description = " ".join((meta.get("content") or "").split())
            if description:
                break
    return title, description


async def _fetch_sitemap(source: dict[str, Any], client: httpx.AsyncClient) -> list[Article]:
    """A plain-sitemap source: the sitemap, then each recent page for its title."""
    response = await _request_page(source, client, source["url"])
    articles = []
    for url, modified in parse_sitemap(response.content, source)[:_SITEMAP_MAX_PAGES]:
        try:
            page = await _request_page(source, client, url)
        except Exception as exc:  # noqa: BLE001 - one bad page must not cost the rest
            logger.warning(f"{source['name']}: {url} failed ({type(exc).__name__}); skipped")
            continue
        title, description = page_title_and_description(page.text)
        if not title:
            continue
        articles.append(
            Article(
                url=url,
                title=title,
                source=source["name"],
                content=description,
                categories=[source["category"]],
                language=source["language"],
                published_at=modified,
            )
        )
    return articles


# Angular TransferState escaping, used by server-rendered newsrooms that ship their
# items as JSON inside a <script> tag. "&a;" is undone last, or "&a;q;" would
# unescape twice.
_TRANSFER_STATE_ESCAPES = (("&q;", '"'), ("&s;", "'"), ("&l;", "<"), ("&g;", ">"), ("&a;", "&"))

_MONTHS = {
    "ιαν": 1, "φεβ": 2, "μαρ": 3, "απρ": 4, "μαι": 5, "ιουν": 6, "ιουλ": 7,
    "αυγ": 8, "σεπ": 9, "οκτ": 10, "νοε": 11, "δεκ": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7,
    "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}  # fmt: skip
_MONTH_NAME_DATE_RE = re.compile(r"([^\W\d_]+)\.?\s+(\d{1,2}),?\s+(\d{4})")
_NUMERIC_DATE_RE = re.compile(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})")


def _loose_date(value: Any) -> tuple[datetime | None, bool]:
    """Parse the date formats newsrooms use: ISO 8601, "SEP. 7, 2026" in Greek or
    English, and dd.mm.yyyy. Returns (moment in UTC, whether it carries no time)."""
    text = str(value or "").strip()
    if not text:
        return None, False
    try:
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        moment = moment.astimezone(UTC)
        return moment, (moment.hour, moment.minute, moment.second) == (0, 0, 0)
    except ValueError:
        pass
    folded = fold(text)
    named = _MONTH_NAME_DATE_RE.search(folded)
    if named:
        word, day, year = named.groups()
        month = _MONTHS.get(word[:4]) or _MONTHS.get(word[:3])
        if month:
            try:
                return datetime(int(year), month, int(day), tzinfo=UTC), True
            except ValueError:
                return None, False
    numeric = _NUMERIC_DATE_RE.search(folded)
    if numeric:
        day, month, year = (int(g) for g in numeric.groups())
        try:
            return datetime(year, month, day, tzinfo=UTC), True
        except ValueError:
            return None, False
    return None, False


def _find_list(node: Any, key: str) -> list | None:
    """The first list stored under `key`, depth first. Robust to where a page puts
    its components, which a fixed path into the state is not."""
    if isinstance(node, dict):
        if isinstance(node.get(key), list):
            return node[key]
        children = list(node.values())
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_list(child, key)
        if found is not None:
            return found
    return None


def _fill(template: str, item: dict[str, Any]) -> str | None:
    """Format `template` with the item's fields; None when a referenced field is empty."""
    names = [name for _, name, _, _ in Formatter().parse(template) if name]
    if any(item.get(name) in (None, "") for name in names):
        return None
    return template.format_map({name: item[name] for name in names})


def parse_json_items(text: str, source_config: dict[str, Any]) -> list[Article]:
    """Extract articles from a newsroom that serves JSON instead of RSS.

    The source config says where the list is (`items_key`, found anywhere in the
    document), how to build each field (`title` and `link` are templates over the
    item's keys, `date` names a field, `summary` is an optional template), and,
    for a server-rendered page, which <script> carries the JSON (`script_id`).

    A date with no time (a press office stamping only the day) counts as the end
    of that day, never later than now: midnight would age a late-evening release
    out of the 24h window before a run saw it. The day goes into the body, so
    weekly notices that share a title do not collapse into one content hash.
    """
    script_id = source_config.get("script_id")
    if script_id:
        match = re.search(
            rf'<script[^>]*\bid="{re.escape(script_id)}"[^>]*>(.*?)</script>', text, re.DOTALL
        )
        if not match:
            return []
        text = match.group(1)
        for escaped, char in _TRANSFER_STATE_ESCAPES:
            text = text.replace(escaped, char)
    try:
        payload = json.loads(text)
    except ValueError:
        return []

    now = datetime.now(UTC)
    articles: list[Article] = []
    for item in _find_list(payload, source_config["items_key"]) or []:
        if not isinstance(item, dict):
            continue
        title = " ".join((_fill(source_config["title"], item) or "").split())
        url = (_fill(source_config["link"], item) or "").strip()
        if not title or not url:
            continue
        moment, date_only = _loose_date(item.get(source_config.get("date", "")))
        if moment is None:
            published_at = now
        elif date_only:
            published_at = min(now, moment + timedelta(days=1))
        else:
            published_at = moment
        summary = html_to_text(_fill(source_config.get("summary", ""), item) or "")
        stamp = f"{moment:%Y-%m-%d %H:%M}" if moment else ""
        articles.append(
            Article(
                url=url,
                title=title,
                source=source_config["name"],
                content=f"{stamp} {summary}".strip(),
                categories=[source_config["category"]],
                language=source_config["language"],
                published_at=published_at,
            )
        )
    return articles


def _retry_wait(response: httpx.Response, attempt: int) -> float:
    """Seconds to wait before asking again: the host's Retry-After, capped, else a backoff."""
    try:
        asked = float(response.headers.get("Retry-After", ""))
    except ValueError:
        asked = 0.0
    wait = asked if asked > 0 else _RETRY_BACKOFF[attempt]
    return min(wait, _RETRY_WAIT_CAP)


async def _request_page(
    source: dict[str, Any], client: httpx.AsyncClient, url: str
) -> httpx.Response:
    """One page, asked again after a throttle (429) or a passing server error (502-504).

    Google News throttles a burst of site: searches and YouTube's feed endpoint
    answers 503 for seconds at a time; either used to fail the source for the whole
    run. Any other status fails at once.
    """
    for attempt in range(len(_RETRY_BACKOFF) + 1):
        if str(source.get("method", "GET")).upper() == "POST":
            response = await client.post(
                url, json=source.get("body"), timeout=_REQUEST_TIMEOUT, follow_redirects=True
            )
        else:
            response = await client.get(url, timeout=_REQUEST_TIMEOUT, follow_redirects=True)
        if response.status_code not in _RETRY_STATUSES or attempt == len(_RETRY_BACKOFF):
            break
        await asyncio.sleep(_retry_wait(response, attempt))
    response.raise_for_status()
    return response


def _entry_times(xml_content: str) -> list[datetime]:
    times = []
    for entry in feedparser.parse(xml_content).entries:
        parsed = entry.get("published_parsed") or entry.get("updated_parsed")
        if parsed:
            year, month, day, hour, minute, second = parsed[:6]
            times.append(datetime(year, month, day, hour, minute, second, tzinfo=UTC))
    return times


def _parse_page(
    response: httpx.Response, source: dict[str, Any]
) -> tuple[list[Article], list[datetime]]:
    """Articles to keep from one page, plus the time of every item on it.

    The times drive the paging cursor. They come from every item, not just the
    kept ones: an issuer-filtered exchange feed may keep nothing from a page and
    still have to step back past it.
    """
    fmt = source.get("format")
    if fmt == "news_sitemap":
        articles = parse_news_sitemap(response.content, source)
    elif fmt == "json":
        articles = parse_json_items(response.text, source)
    else:
        articles = parse_rss_feed(response.text, source)
        return articles, _entry_times(response.text) if source.get("paging") else []
    return articles, [a.published_at for a in articles if a.published_at]


def _next_page_url(url: str, paging: dict[str, Any], page: int, oldest: datetime) -> str:
    """The URL of page `page` (0 is `url` itself): an offset, or a date cursor."""
    parts = urlsplit(url)
    param = paging["param"]
    if paging.get("mode") == "offset":
        value = str(page * int(paging.get("step", 100)))
    else:
        value = oldest.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != param]
    query.append((param, value))
    return urlunsplit(parts._replace(query=urlencode(query, safe=":")))


async def _fetch_pages(source: dict[str, Any], client: httpx.AsyncClient) -> list[Article]:
    """Fetch a source, walking back through pages when it declares `paging`.

    A feed that shows only its latest items (an exchange's last 20 filings, a
    wire's last 100 stories) can be outrun between two runs. Paging steps back,
    by date cursor or by offset, until an item older than `lookback_hours` or
    `max_pages` pages; stopping at the cap is logged, never silent. A cursor the
    feed ignores (the same page again) ends the walk.
    """
    if source.get("format") == "sitemap":
        return await _fetch_sitemap(source, client)
    response = await _request_page(source, client, source["url"])
    articles, times = _parse_page(response, source)
    paging = source.get("paging")
    if not paging:
        return articles

    horizon = datetime.now(UTC) - timedelta(hours=float(paging.get("lookback_hours", 12)))
    max_pages = int(paging.get("max_pages", 5))
    seen = {a.url for a in articles}
    for page in range(1, max_pages):
        if not times or min(times) <= horizon:
            return articles
        next_url = _next_page_url(source["url"], paging, page, min(times))
        try:
            response = await _request_page(source, client, next_url)
        except Exception as exc:  # noqa: BLE001 - keep what the earlier pages gave
            logger.warning(
                f"{source['name']}: page {page + 1} failed ({type(exc).__name__}); keeping {len(articles)}"
            )
            return articles
        batch, batch_times = _parse_page(response, source)
        articles.extend(a for a in batch if a.url not in seen)
        seen.update(a.url for a in batch)
        if not batch_times or min(batch_times) >= min(times):
            return articles
        times = batch_times
    if times and min(times) > horizon:
        logger.warning(
            f"{source['name']}: paging stopped at {max_pages} pages; items before "
            f"{min(times):%Y-%m-%d %H:%M} UTC were not fetched"
        )
    return articles


async def _fetch_single_feed(
    source: dict[str, Any],
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
) -> tuple[list[Article], str | None]:
    """Fetch and parse a single feed: RSS/Atom, a news sitemap or a JSON newsroom.

    Args:
        source: source configuration dict
        client: httpx async client
        semaphore: concurrency limiter

    Returns:
        Tuple of (articles list, error message or None)
    """
    async with semaphore:
        try:
            return await _fetch_pages(source, client), None
        except Exception as e:
            error_msg = f"{source['name']}: {type(e).__name__}: {str(e)}"
            return [], error_msg


def parse_html_listing(html_content: str, source_config: dict[str, Any]) -> list[Article]:
    """Extract articles from a server-rendered listing page (feed-less sites).

    Finds anchors whose href matches ``link_pattern`` (a regex), uses the inner
    heading (h1-h4) as the title — falling back to the anchor text — and resolves
    relative links against ``base_url`` (defaults to the source ``url``).

    Args:
        html_content: Raw HTML of the listing page
        source_config: source config with name, url, link_pattern, category,
            language, and optional base_url

    Returns:
        List of Article instances (deduplicated by URL)
    """
    pattern = re.compile(source_config["link_pattern"])
    base = source_config.get("base_url") or source_config["url"]

    try:
        doc = lxml.html.fromstring(html_content)
    except (lxml.etree.ParserError, ValueError):
        return []

    articles: list[Article] = []
    seen: set[str] = set()
    for anchor in doc.xpath("//a[@href]"):
        href = anchor.get("href", "")
        if not pattern.search(href):
            continue
        url = urljoin(base, href)
        if url in seen:
            continue

        heading = anchor.xpath(".//h1 | .//h2 | .//h3 | .//h4")
        raw_title = heading[0].text_content() if heading else anchor.text_content()
        title = " ".join(raw_title.split())
        if not title:
            continue

        seen.add(url)
        articles.append(
            Article(
                url=url,
                title=title,
                source=source_config["name"],
                content="",
                categories=[source_config["category"]],
                language=source_config["language"],
            )
        )

    return articles


def parse_api_items(
    items: list[dict[str, Any]],
    source_config: dict[str, Any],
    view_id: str,
    section_id: str,
) -> list[Article]:
    """Convert content-platform API items into Articles.

    Speaks the public ``/api/views/:view/sections/:section/items`` contract used by
    the-agent-daily.org: each item is a metadata sidecar carrying title, summary,
    author and publishedAt, with the public permalink assembled from view, section
    and slug. The item's ``summary`` becomes the article content — it is real
    editorial prose, unlike the empty anchors the listing pages serve.

    Args:
        items: item dicts from a section listing response
        source_config: source config with name, base_url, category, language
        view_id: the view the items belong to
        section_id: the section the items belong to

    Returns:
        List of Article instances (items missing title or slug are skipped)
    """
    base = source_config["base_url"].rstrip("/")
    articles: list[Article] = []

    for item in items:
        title = (item.get("title") or "").strip()
        slug = (item.get("slug") or "").strip()
        if not title or not slug:
            continue

        published_at = None
        raw_published = item.get("publishedAt")
        if raw_published:
            try:
                published_at = datetime.fromisoformat(raw_published.replace("Z", "+00:00"))
            except (AttributeError, ValueError):
                pass

        summary = item.get("summary") or ""
        articles.append(
            Article(
                url=f"{base}/{view_id}/{section_id}/{slug}",
                title=title,
                source=source_config["name"],
                content=summary,
                categories=[source_config["category"]],
                language=source_config["language"],
                author=item.get("author") or "",
                published_at=published_at,
                summary=summary,
            )
        )

    return articles


def _changelog_slug(text: str) -> str:
    """Lowercase anchor slug: ``Claude Opus 4.5 January 18, 2026`` -> ``claude-opus-4-5-january-18-2026``."""
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", text.lower())).strip("-")


def _changelog_published_at(date_str: str) -> datetime:
    """Parse a changelog entry date, tolerating an ordinal day.

    ``strptime`` has no directive for "9th", so the suffix comes off first.
    Letting the ValueError escape would be caught by ``_fetch_single_changelog``'s
    bare ``except``, which turns one unreadable date into a zero-article source.

    Args:
        date_str: entry date as written on the page, e.g. ``April 9th, 2025``

    Returns:
        Midnight UTC on that date
    """
    return datetime.strptime(_CHANGELOG_ORDINAL_RE.sub("", date_str), "%B %d, %Y").replace(
        tzinfo=UTC
    )


def _changelog_article(
    label: str,
    title: str,
    date_str: str,
    body: str,
    source_config: dict[str, Any],
    layout: str,
    *,
    predecessor_body: str | None = None,
    predecessor_label: str = "",
    cross_model: bool = False,
) -> Article:
    """Build one Article from one dated changelog entry.

    The url carries a per-entry anchor because the whole changelog is a single
    document: without it every entry collapses onto one url and all but the
    first are lost to the articles table's url PRIMARY KEY.

    The digest is computed here, at parse time, because the baseline body is
    only in scope while the document is still whole. It costs ~250 ms for the
    whole 159-entry corpus, most of which is thrown away as duplicates.
    """
    page_url = source_config["url"].removesuffix(".md")

    return Article(
        url=f"{page_url}#{_changelog_slug(label)}",
        title=title,
        source=source_config["name"],
        content=body,
        categories=[source_config["category"]],
        language=source_config["language"],
        published_at=_changelog_published_at(date_str),
        changelog_digest=changelog_delta(
            body,
            predecessor_body,
            layout,
            predecessor_label=predecessor_label,
            cross_model=cross_model,
        ),
        changelog_digest_source="deterministic",
    )


def parse_changelog_sections(markdown: str, source_config: dict[str, Any]) -> list[Article]:
    """Split a vendor changelog document into one Article per dated entry.

    Release notes publish no feed, but the docs site serves a markdown twin at
    the same path plus ``.md``: one long document whose dated sections are the
    actual news items. Two layouts, selected by the source's ``layout`` key:

    ``headings``
        Flat ``### August 11, 2026`` sections, as on the Claude Platform release
        notes. Text before the first dated heading is front matter and banners,
        so it is dropped rather than attached to the newest entry.
    ``accordions``
        ``## <model>`` headings with ``<Accordion title="July 24, 2026">``
        entries beneath, as on the system prompts page. The model qualifies the
        entry: the same date ships under two models there, so a date-only anchor
        would silently drop one of them.

    Args:
        markdown: raw markdown of the changelog document
        source_config: source config with name, url, layout, category, language

    Returns:
        List of Article instances in document order (newest first, as published)
    """
    if source_config.get("layout") == "accordions":
        return _parse_changelog_accordions(markdown, source_config)
    return _parse_changelog_headings(markdown, source_config)


def _parse_changelog_headings(markdown: str, source_config: dict[str, Any]) -> list[Article]:
    """Entries are flat dated headings; each body runs to the next heading."""
    matches = list(_CHANGELOG_HEADING_RE.finditer(markdown))
    articles: list[Article] = []

    for index, match in enumerate(matches):
        date_str = match.group(1)
        end = matches[index + 1].start() if index + 1 < len(matches) else len(markdown)
        body = markdown[match.end() : end].strip()
        articles.append(
            _changelog_article(
                label=date_str,
                title=f"{source_config['name']}: {date_str}",
                date_str=date_str,
                body=body,
                source_config=source_config,
                layout="headings",
            )
        )

    return articles


def _parse_changelog_accordions(markdown: str, source_config: dict[str, Any]) -> list[Article]:
    """Entries are accordions nested under the model heading that scopes them.

    Two passes, because the digest's baseline is document-wide: an entry's
    predecessor may be the same model's next accordion further down the page or,
    failing that, a different model's chronologically earlier entry.
    """
    # re.split with a capturing group yields [preamble, model, chunk, model, ...],
    # always 2n+1 parts, so the two slices below are always equal length.
    parts = _CHANGELOG_MODEL_SPLIT_RE.split(markdown)
    entries: list[dict[str, str]] = []

    for raw_model, chunk in zip(parts[1::2], parts[2::2], strict=True):
        model = raw_model.strip()
        for match in _CHANGELOG_ACCORDION_RE.finditer(chunk):
            entries.append(
                {
                    "model": model,
                    "date": match.group(1),
                    "body": _CHANGELOG_INDENT_RE.sub("", match.group(2)).strip(),
                }
            )

    articles: list[Article] = []
    for index, entry in enumerate(entries):
        predecessor, cross_model = select_predecessor(entries, index)
        model, date_str = entry["model"], entry["date"]
        articles.append(
            _changelog_article(
                label=f"{model} {date_str}",
                title=f"{model} system prompt ({date_str})",
                date_str=date_str,
                body=entry["body"],
                source_config=source_config,
                layout="accordions",
                predecessor_body=entries[predecessor]["body"] if predecessor is not None else None,
                predecessor_label=(
                    f"{entries[predecessor]['model']} / {entries[predecessor]['date']}"
                    if predecessor is not None
                    else ""
                ),
                cross_model=cross_model,
            )
        )

    return articles


async def _fetch_single_changelog(
    source: dict[str, Any],
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
) -> tuple[list[Article], str | None]:
    """Fetch and split a single changelog document.

    Args:
        source: source configuration dict (with layout)
        client: httpx async client
        semaphore: concurrency limiter

    Returns:
        Tuple of (articles list, error message or None)
    """
    async with semaphore:
        try:
            response = await client.get(
                source["url"],
                timeout=_REQUEST_TIMEOUT,
                follow_redirects=True,
            )
            response.raise_for_status()
            articles = parse_changelog_sections(response.text, source)
            return articles, None
        except Exception as e:
            error_msg = f"{source['name']}: {type(e).__name__}: {str(e)}"
            return [], error_msg


async def fetch_changelog_sources(
    sources: list[dict[str, Any]],
) -> tuple[list[Article], list[str]]:
    """Fetch multiple vendor changelog documents in parallel.

    Args:
        sources: list of changelog source config dicts (with url, name, layout,
            category, language)

    Returns:
        Tuple of (all articles, error messages)
    """
    all_articles: list[Article] = []
    errors: list[str] = []

    semaphore = asyncio.Semaphore(_MAX_CONCURRENT)

    async with httpx.AsyncClient(
        headers={"User-Agent": "NewsReader/1.0 (Changelog Fetcher)"}
    ) as client:
        tasks = [_fetch_single_changelog(source, client, semaphore) for source in sources]
        results = await asyncio.gather(*tasks)

        for articles, error in results:
            all_articles.extend(articles)
            if error:
                errors.append(error)

    return all_articles, errors


async def _fetch_single_html(
    source: dict[str, Any],
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
) -> tuple[list[Article], str | None]:
    """Fetch and scrape a single HTML listing page.

    Args:
        source: source configuration dict (with link_pattern)
        client: httpx async client
        semaphore: concurrency limiter

    Returns:
        Tuple of (articles list, error message or None)
    """
    async with semaphore:
        try:
            response = await client.get(
                source["url"],
                timeout=_REQUEST_TIMEOUT,
                follow_redirects=True,
            )
            response.raise_for_status()
            articles = parse_html_listing(response.text, source)
            return articles, None
        except Exception as e:
            error_msg = f"{source['name']}: {type(e).__name__}: {str(e)}"
            return [], error_msg


async def fetch_html_sources(
    sources: list[dict[str, Any]],
) -> tuple[list[Article], list[str]]:
    """Scrape multiple HTML listing pages in parallel (feed-less sources).

    Args:
        sources: list of HTML source config dicts (with url, name, link_pattern,
            category, language)

    Returns:
        Tuple of (all articles, error messages)
    """
    all_articles: list[Article] = []
    errors: list[str] = []

    semaphore = asyncio.Semaphore(_MAX_CONCURRENT)

    async with httpx.AsyncClient(
        headers={"User-Agent": "NewsReader/1.0 (HTML Source Fetcher)"}
    ) as client:
        tasks = [_fetch_single_html(source, client, semaphore) for source in sources]
        results = await asyncio.gather(*tasks)

        for articles, error in results:
            all_articles.extend(articles)
            if error:
                errors.append(error)

    return all_articles, errors


async def _fetch_single_api_source(
    source: dict[str, Any],
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
) -> tuple[list[Article], str | None]:
    """Walk one content platform's views and sections, collecting every item.

    Three hops: ``/api/views`` for the view list, ``/api/views/:view`` for that
    view's sections, then ``/api/views/:view/sections/:section/items`` for the
    items. ``about`` sections are editorial boilerplate, not news, so they are
    skipped. A failure anywhere aborts this source rather than returning a
    partial set that would look like a quiet publishing day.

    Args:
        source: source config with name, base_url, category, language
        client: httpx async client
        semaphore: concurrency limiter

    Returns:
        Tuple of (articles list, error message or None)
    """
    base = source["base_url"].rstrip("/")

    async def _get_json(path: str) -> Any:
        response = await client.get(f"{base}{path}", timeout=_REQUEST_TIMEOUT)
        response.raise_for_status()
        return response.json()

    async with semaphore:
        try:
            articles: list[Article] = []
            views = await _get_json("/api/views")
            for view in views.get("views", []):
                view_id = view.get("id")
                if not view_id:
                    continue
                sections = await _get_json(f"/api/views/{view_id}")
                for section in sections.get("sections", []):
                    section_id = section.get("id")
                    if not section_id or section_id in _API_SKIP_SECTIONS:
                        continue
                    listing = await _get_json(
                        f"/api/views/{view_id}/sections/{section_id}/items?size={_API_PAGE_SIZE}"
                    )
                    articles.extend(
                        parse_api_items(listing.get("items", []), source, view_id, section_id)
                    )
            return articles, None
        except Exception as e:
            error_msg = f"{source['name']}: {type(e).__name__}: {str(e)}"
            return [], error_msg


async def fetch_api_sources(
    sources: list[dict[str, Any]],
) -> tuple[list[Article], list[str]]:
    """Fetch multiple content-platform API sources in parallel.

    Args:
        sources: list of API source config dicts (with name, base_url, category,
            language)

    Returns:
        Tuple of (all articles, error messages)
    """
    all_articles: list[Article] = []
    errors: list[str] = []

    semaphore = asyncio.Semaphore(_MAX_CONCURRENT)

    async with httpx.AsyncClient(
        headers={"User-Agent": "NewsReader/1.0 (API Source Fetcher)"}
    ) as client:
        tasks = [_fetch_single_api_source(source, client, semaphore) for source in sources]
        results = await asyncio.gather(*tasks)

        for articles, error in results:
            all_articles.extend(articles)
            if error:
                errors.append(error)

    return all_articles, errors


async def fetch_rss_feeds(
    sources: list[dict[str, Any]],
) -> tuple[list[Article], list[str]]:
    """Fetch multiple RSS feeds in parallel.

    Args:
        sources: list of source configuration dicts with url, name, category, tier, language

    Returns:
        Tuple of (all articles, error messages)
    """
    all_articles: list[Article] = []
    errors: list[str] = []

    semaphore = asyncio.Semaphore(_MAX_CONCURRENT)

    async with httpx.AsyncClient(
        headers={"User-Agent": "NewsReader/1.0 (RSS Feed Fetcher)"}
    ) as client:
        tasks = [_fetch_single_feed(source, client, semaphore) for source in sources]
        results = await asyncio.gather(*tasks)

        for articles, error in results:
            all_articles.extend(articles)
            if error:
                errors.append(error)

    return all_articles, errors


async def fetch_all_sources(
    sources: dict[str, Any],
) -> tuple[list[Article], list[str]]:
    """Fetch a profile's RSS feeds plus any feed-less HTML or API sources.

    Single entry point for a profile's full source set: reads ``rss_feeds`` and
    the optional ``html_sources`` and ``api_sources`` lists from the loaded
    sources.yaml dict, so a profile gains a feed-less site just by adding
    ``html_sources:`` or ``api_sources:`` to its YAML.

    Args:
        sources: loaded sources config (the sources.yaml dict)

    Returns:
        Tuple of (all articles, error messages) merged across both source types
    """
    articles, errors = await fetch_rss_feeds(sources.get("rss_feeds", []))

    html_sources = sources.get("html_sources", [])
    if html_sources:
        logger.info(f"Scraping {len(html_sources)} HTML sources")
        html_articles, html_errors = await fetch_html_sources(html_sources)
        logger.info(f"Scraped {len(html_articles)} articles from HTML sources")
        articles.extend(html_articles)
        errors.extend(html_errors)

    api_sources = sources.get("api_sources", [])
    if api_sources:
        logger.info(f"Querying {len(api_sources)} API sources")
        api_articles, api_errors = await fetch_api_sources(api_sources)
        logger.info(f"Retrieved {len(api_articles)} articles from API sources")
        articles.extend(api_articles)
        errors.extend(api_errors)

    changelog_sources = sources.get("changelog_sources", [])
    if changelog_sources:
        logger.info(f"Splitting {len(changelog_sources)} changelog documents")
        changelog_articles, changelog_errors = await fetch_changelog_sources(changelog_sources)
        logger.info(f"Extracted {len(changelog_articles)} entries from changelog documents")
        articles.extend(changelog_articles)
        errors.extend(changelog_errors)

    _warn_on_silent_sources(sources, articles, errors)

    return articles, errors


def _warn_on_silent_sources(
    sources: dict[str, Any],
    articles: list[Article],
    errors: list[str],
) -> None:
    """Log sources that produced nothing without raising.

    A source whose markup or contract changes under us returns an empty list and
    no error, which reads identically to a quiet publishing day. Naming those
    sources is the difference between noticing in a day and noticing in a month.
    """
    configured = {
        source["name"]
        for key in ("rss_feeds", "html_sources", "api_sources", "changelog_sources")
        for source in sources.get(key, [])
        if source.get("name")
    }
    produced = {article.source for article in articles}
    # Errors are formatted "<name>: <ExcType>: <msg>"; match on the name prefix
    # rather than splitting, since source names themselves contain colons.
    errored = {name for name in configured if any(e.startswith(f"{name}:") for e in errors)}

    silent = sorted(configured - produced - errored)
    if silent:
        logger.warning(
            f"{len(silent)} source(s) returned no articles and no error "
            f"(possible dead source): {', '.join(silent)}"
        )
