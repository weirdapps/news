"""A feed host that answers 429 or 503 once is asked again before the source counts as failed.

Google News throttles a burst of site: searches and YouTube's feed endpoint returns
503 for a few seconds at a time; both made the 09:00 digest say "partial sources".
"""

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from news.fetcher import fetch_rss_feeds

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Story</title><link>https://example.com/a</link>
<description>Body text.</description><pubDate>Sat, 05 Apr 2026 08:00:00 GMT</pubDate></item>
</channel></rss>"""

SOURCE = {
    "name": "Throttled",
    "url": "https://news.google.com/rss/x",
    "category": "tech",
    "tier": 1,
    "language": "en",
}


def _resp(status, text="", headers=None):
    return httpx.Response(
        status, text=text, headers=headers or {}, request=httpx.Request("GET", SOURCE["url"])
    )


def _client(responses):
    client = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.get = AsyncMock(side_effect=responses)
    return client


@pytest.mark.parametrize("status", [429, 502, 503, 504])
async def test_a_transient_status_is_retried_and_the_feed_succeeds(status):
    client = _client([_resp(status), _resp(200, RSS)])
    with (
        patch("news.fetcher.httpx.AsyncClient", return_value=client),
        patch("news.fetcher.asyncio.sleep", new=AsyncMock()),
    ):
        articles, errors = await fetch_rss_feeds([SOURCE])
    assert errors == []
    assert len(articles) == 1
    assert client.get.await_count == 2


async def test_a_feed_still_throttled_after_the_retries_is_reported():
    client = _client([_resp(429)] * 5)
    with (
        patch("news.fetcher.httpx.AsyncClient", return_value=client),
        patch("news.fetcher.asyncio.sleep", new=AsyncMock()),
    ):
        articles, errors = await fetch_rss_feeds([SOURCE])
    assert articles == []
    assert len(errors) == 1 and "429" in errors[0]
    assert client.get.await_count == 3


async def test_retry_after_is_honoured_but_capped():
    sleep = AsyncMock()
    client = _client([_resp(429, headers={"Retry-After": "600"}), _resp(200, RSS)])
    with (
        patch("news.fetcher.httpx.AsyncClient", return_value=client),
        patch("news.fetcher.asyncio.sleep", new=sleep),
    ):
        await fetch_rss_feeds([SOURCE])
    assert 0 < sleep.await_args.args[0] <= 15


async def test_a_not_found_is_not_retried():
    client = _client([_resp(404)] * 3)
    with (
        patch("news.fetcher.httpx.AsyncClient", return_value=client),
        patch("news.fetcher.asyncio.sleep", new=AsyncMock()),
    ):
        _, errors = await fetch_rss_feeds([SOURCE])
    assert len(errors) == 1
    assert client.get.await_count == 1
