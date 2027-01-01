"""A feed that keeps only matching items is judged by whether it answers, not by what it kept.

A brand monitor keeps a wire feed's item only when it names the brand. A wire that answers
every run with dozens of items, none about the brand, stores nothing for weeks, and judged by
stored articles alone it read as "never produced anything": the same verdict as a feed whose
address died. So each run records, per source, whether the fetch returned items, and the
health check counts that answer as a sign of life.
"""

from datetime import UTC, datetime, timedelta

from news.health import stale_sources
from news.models import Article
from news.storage import record_fetch_outcomes

SOURCES = {
    "rss_feeds": [
        {"name": "Wire World", "url": "https://wire.example/world.rss"},
        {"name": "Dead Wire", "url": "https://wire.example/gone.rss"},
    ]
}


def _item(source: str) -> Article:
    return Article(
        url=f"https://wire.example/{source}/1",
        title="A story about something else",
        source=source,
        content="Body.",
        categories=["sector"],
        language="en",
    )


def _row(db, name):
    return db.execute(
        "SELECT fetch_count, error_count, last_fetched, last_yield_at FROM sources WHERE name = ?",
        (name,),
    ).fetchone()


def test_a_feed_that_answered_with_items_is_not_stale_though_none_were_kept(db):
    record_fetch_outcomes(db, SOURCES, [_item("Wire World")], [])

    assert stale_sources(db, ["Wire World"], pipeline="monitor", days=7) == []


def test_a_feed_that_errors_every_run_is_still_never_produced(db):
    record_fetch_outcomes(db, SOURCES, [], ["Dead Wire: ConnectError: no route"])

    assert stale_sources(db, ["Dead Wire"], pipeline="monitor", days=7) == [("Dead Wire", None)]


def test_a_feed_that_stopped_answering_ages_from_its_last_answer(db):
    long_ago = datetime.now(UTC) - timedelta(days=10)
    record_fetch_outcomes(db, SOURCES, [_item("Wire World")], [], now=long_ago)
    record_fetch_outcomes(db, SOURCES, [], [])

    stale = stale_sources(db, ["Wire World"], pipeline="monitor", days=7)

    assert len(stale) == 1 and stale[0][0] == "Wire World" and stale[0][1] >= 9


def test_each_run_counts_fetches_and_errors_and_keeps_the_last_answer(db):
    first = datetime(2027, 1, 1, 10, tzinfo=UTC)
    record_fetch_outcomes(db, SOURCES, [_item("Wire World")], [], now=first)
    record_fetch_outcomes(
        db, SOURCES, [], ["Wire World: ReadTimeout: slow"], now=first + timedelta(hours=2)
    )

    fetches, errors, last_fetched, last_yield = _row(db, "Wire World")
    assert (fetches, errors) == (2, 1)
    assert last_fetched.startswith("2027-01-01T12:00")
    assert last_yield.startswith("2027-01-01T10:00")
