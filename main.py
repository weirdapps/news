"""News Reader orchestrator - main entry point."""

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

# Ensure imports work when called from cron
sys.path.insert(0, str(Path(__file__).resolve().parent))

from news import llm_backend
from news.auth import PROBE_RETRY_WORST_CASE_SECONDS, check_gcloud_auth
from news.changelog_digest import enrich_changelog_digests
from news.config import (
    VALID_PROFILES,
    get_categories,
    get_community_settings,
    get_keywords,
    get_settings,
    get_sources,
)
from news.deliver import (
    build_alert_html,
    build_alert_subject,
    build_monitor_subject,
    build_stack_subject,
    build_subject,
    build_topic_subject,
    notify_macos,
    render_digest_html,
    render_monitor_html,
    render_stack_html,
    render_topic_html,
    save_fallback,
    send_email,
)
from news.fetcher import fetch_all_sources, fetch_rss_feeds
from news.health import format_health_note, stale_sources
from news.llm_policy import (
    MAX_ATTEMPTS,
    PUSH_WAIT_SECONDS,
    ROW_CAPS,
    backoff,
    resolve_deadline,
)
from news.models import Digest
from news.monitor_synth import synthesize_monitor
from news.processor import collapse_same_headlines, process_articles, sources_requiring_mention
from news.storage import (
    backfill_changelog_digests,
    backfill_transcript_abstracts,
    get_article_by_hash,
    get_articles_since,
    get_borrowed_articles,
    get_connection,
    get_digest_texts_since,
    get_last_digest,
    init_db,
    insert_article,
    insert_digest,
    record_fetch_outcomes,
    update_digest_sent,
    urls_already_upgraded,
    urls_awaiting_changelog_upgrade,
)
from news.synthesizer import synthesize
from news.topic_synth import (
    build_google_news_sources,
    build_topic_fallback,
    synthesize_topic,
)
from news.transcripts import enrich_articles, extract_video_id

# Constants
_ATHENS_TZ = ZoneInfo("Europe/Athens")
_PROJECT_ROOT = Path(__file__).resolve().parent
_DEFAULT_LOCK_PATH = _PROJECT_ROOT / "data" / "pipeline.lock"

# Shown in the failure-alert email when synthesis cannot be produced. We withhold
# the unsynthesized article dump and send this one-line notice instead.
#
# It names no cause. It used to volunteer "e.g. an unrecoverable gcloud auth error
# after a re-auth attempt", which is one of at least six reachable causes (timeout,
# rate limit, refusal, empty output, transport error, schema rejection) and was the
# wrong one on 27 Aug 2026: the pipeline was rejecting structurally sound monitor
# output against the digest's schema. An alert that guesses its own cause sends the
# reader after the wrong fault, so this points at the log that knows instead.
_SYNTH_FAIL_REASON = (
    "AI synthesis could not be produced this run: the model call failed or its "
    "output did not satisfy the schema. See logs/news/*.err for the outcome and "
    "data/llm_trace.jsonl for the per-attempt record."
)


def _delivered(synthesis_ok: bool, sent_ok: bool | None) -> bool:
    """Did this run actually deliver a synthesized digest? Drives main()'s exit code.

    Exit 0 was a lie systemd believed. A withheld run triggered `OnSuccess=`, so
    hc-success@ pinged Healthchecks green while the inbox held a "synthesis
    unavailable" notice, and `systemctl --user list-units --failed` stayed empty. A
    dead-man's switch cannot cover a failure the job reports as a success, which left
    the alert email as the only signal that anything was wrong.

    Returned rather than raised so the verdict crosses exactly one boundary, main().
    A pipeline that raised on a degraded run would make every caller, tests included,
    handle an exception for an outcome that is not exceptional.

    ``sent_ok=None`` means no send was attempted (market is store-only), which is not
    a delivery failure. ``False`` is.
    """
    return synthesis_ok and sent_ok is not False


def setup_logging() -> None:
    """Configure logging for the orchestrator."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def acquire_lock(lock_path: str) -> bool:
    """Acquire lock file. Returns True if acquired, False if already locked.

    Args:
        lock_path: Path to lock file

    Returns:
        True if lock acquired successfully, False if already locked
    """
    lock_file = Path(lock_path)

    # Check if lock exists and handle stale locks
    if lock_file.exists():
        try:
            pid = int(lock_file.read_text().strip())
            try:
                os.kill(pid, 0)  # Signal 0 just checks if process exists
                logging.warning(f"Lock held by process {pid}")
                return False
            except OSError:
                logging.info(f"Removing stale lock from process {pid}")
                lock_file.unlink()
        except (ValueError, FileNotFoundError):
            logging.warning("Invalid lock file, removing")
            lock_file.unlink(missing_ok=True)

    # Atomically create lock file with current PID
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
    except FileExistsError:
        logging.warning("Lock file created by another process")
        return False
    logging.info(f"Lock acquired: {lock_path}")
    return True


def release_lock(lock_path: str) -> None:
    """Release lock file.

    Args:
        lock_path: Path to lock file
    """
    lock_file = Path(lock_path)
    lock_file.unlink(missing_ok=True)
    logging.info(f"Lock released: {lock_path}")


# Effective TimeoutStartSec of each scheduled news unit, read live from the VPS on
# 2026-08-10 with `systemctl --user show news-<profile>.service -p TimeoutStartUSec`.
# These four are the whole scheduled set; `topic` is run by hand and has no unit.
# A profile missing from this map gets no deadline rather than a guessed one.
#
# stack went 600 to 1800 on 2026-09-15, and the reason is arithmetic rather than a
# preference about how long the job may run. At 600 its budget was 600 - 150 - 90 =
# 360s, while `_may_wait_for_token_push` needs `now + 1020 + 150 <= deadline`. No value
# of `now` satisfies that, so the one remedy the VPS has for a dead ADC was unreachable
# from this profile at every instant of every run, and a credential that could not mint
# a token at the 13:00 slot was an automatic exit 1: 2026-09-03, -09-11 and -09-14. On
# the last of those news-digest ran the same slot against the same dead credential,
# waited for the Mac's push, and synthesised normally. 1800 leaves 1560s, which funds
# the wait for a pre-flight arriving up to 278s into the run; across the fourteen runs
# before the change the pre-flight arrived between 35s and 108s in.
#
# Raising this alone changes nothing: install_llm_deadline takes min(table, live), so
# the unit file in claude-config/external/vps/systemd/ moves with it or the smaller of
# the two still governs.
_UNIT_TIMEOUT_SECONDS: dict[str, int] = {
    "digest": 2400,
    "monitor": 600,
    "market": 600,
    "stack": 1800,
}

_PROFILE_TO_UNIT: dict[str, str] = {profile: f"news-{profile}" for profile in _UNIT_TIMEOUT_SECONDS}

# TimeoutStopSec on all four units, which is also the user manager's
# DefaultTimeoutStopUSec. Reserved out of the budget so a GIVE_UP still has room to
# render and send the per-slot alert email before systemd's SIGTERM.
_SHUTDOWN_GRACE_SECONDS = 90


def _parse_systemd_duration(s: str) -> int | None:
    """Parse a systemd duration to seconds. Returns None if unrecognised.

    Handles the two forms TimeoutStartUSec can return:
    - Raw microsecond integer: "2400000000" -> 2400
    - Human-readable suffixes from some systemd builds: "40min", "10min", "600s",
      "1h 30min", "1h". Infinity and zero are treated as "no timeout" (None).
    """
    s = s.strip()
    if not s or s in ("infinity", "0"):
        return None
    # Raw microseconds: all digits, no spaces or letters
    if re.fullmatch(r"\d+", s):
        us = int(s)
        return us // 1_000_000 if us >= 1_000_000 else None
    # Duration with suffix(es): accumulate seconds
    total = 0
    _UNIT_RE = re.compile(r"(\d+)\s*(h|min|s)\b", re.IGNORECASE)
    for m in _UNIT_RE.finditer(s):
        n, unit = int(m.group(1)), m.group(2).lower()
        if unit == "h":
            total += n * 3600
        elif unit == "min":
            total += n * 60
        else:
            total += n
    return total if total > 0 else None


def _query_systemd_timeout(profile: str) -> int | None:
    """Ask systemd for a unit's TimeoutStartUSec. Returns seconds, or None on any failure.

    Degrades silently on macOS, CI, and anywhere systemctl is absent or the unit is
    unknown. A cross-check that raises is worse than the table drift it guards against.
    """
    unit = _PROFILE_TO_UNIT.get(profile)
    if not unit:
        return None
    try:
        result = subprocess.run(
            # LoadState first: `systemctl show` does NOT fail on an unknown unit, it
            # exits 0 and prints the manager's defaults. Verified on the VPS: an invented
            # unit name returns "1min 30s" with LoadState=not-found, while news-digest
            # returns "40min" with LoadState=loaded. Trusting the exit code alone made CI
            # adopt 90s as every profile's budget, drive the margin negative, and refuse
            # to run. Only a loaded unit's timeout means anything.
            [
                "systemctl",
                "--user",
                "show",
                f"{unit}.service",
                "-p",
                "LoadState",
                "-p",
                "TimeoutStartUSec",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return None
        fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if fields.get("LoadState") != "loaded":
            return None
        return _parse_systemd_duration(fields.get("TimeoutStartUSec", ""))
    except Exception:  # noqa: BLE001 - FileNotFoundError, TimeoutExpired, etc.
        return None


# Largest single backoff decide() can actually emit: RATE_LIMIT at n=3, so 240s.
# Derived, not written down, so it tracks ROW_CAPS and MAX_ATTEMPTS. n >= 4 is
# unreachable because decide() tests `attempt.total >= MAX_ATTEMPTS` before it consults
# the row and total >= n always holds, which is why backoff()'s own 600s ceiling never
# applies. Reported in the startup log; deliberately NOT part of the reserve below.
_MAX_REACHABLE_BACKOFF_SECONDS = max(
    backoff(n, outcome) for outcome in ROW_CAPS for n in range(1, MAX_ATTEMPTS)
)


def _deadline_reserve_seconds(max_call_seconds: float) -> float:
    """Seconds held back from a unit's TimeoutStartSec. 390s on today's config.

    390 = max_call 300 + shutdown_grace 90. It is a function rather than a literal
    because max_call is each profile's own ``synthesis.timeout``: pinning 390 would
    silently go wrong the moment one profile's timeout differed from another's.

    WHY ``max_backoff`` IS ABSENT, and why restoring it would be a regression rather
    than a correction. Spec §8 writes the reserve as
    ``max_call_seconds + max_backoff + shutdown_grace``. That term is double-counted.
    ``decide()``'s budget test is FORWARD-LOOKING — ``now + sleep_s + max_call_seconds
    > deadline`` at llm_policy.py:278 — so it already refuses any backoff whose sleep
    plus the following call would not fit, and no backoff can push the loop past the
    deadline. Subtracting the maximum again charges for it twice. Literally, the
    reserve is 630s and the margin for news-monitor, news-market and news-stack is
    MINUS 30s, so the startup assertion below would refuse to run three of the four
    production units. Owner signed off on dropping it, 2026-08-10.

    ``max_call_seconds`` is NOT double-counted and must stay. ``invoke_claude`` calls
    ``_run_once()`` unconditionally at the top of its loop (synthesizer.py:366) with no
    deadline test before the FIRST call, so if fetching and tagging have eaten the
    budget that call still starts and can run its whole timeout past the deadline.
    This term is the only thing covering that hole.
    """
    return max_call_seconds + _SHUTDOWN_GRACE_SECONDS


def _llm_budget_seconds(
    profile: str,
    max_call_seconds: float,
    unit_timeout_seconds: float | None = None,
) -> float | None:
    """Seconds of LLM budget this profile's unit can fund. None if it has no unit.

    The reserve, and the reasoning behind which terms it does and does not contain,
    lives in ``_deadline_reserve_seconds``.

    Raises RuntimeError when the margin is not positive. A unit that cannot fund one
    worst-case call plus its shutdown grace cannot produce output at all, and an
    immediate loud failure — nonzero exit, which fires OnFailure=hc-fail@ — beats a
    SIGTERM later with no email. The threshold lands at 391s, which is where spec §8's
    own remedy (raise TimeoutStartSec, as it did for sb-calendar-sync) already applies.
    """
    if unit_timeout_seconds is None:
        unit_timeout_seconds = _UNIT_TIMEOUT_SECONDS.get(profile)
    if unit_timeout_seconds is None:
        return None

    budget = unit_timeout_seconds - _deadline_reserve_seconds(max_call_seconds)
    if budget <= 0:
        raise RuntimeError(
            f"profile '{profile}' cannot fund a single LLM call: TimeoutStartSec="
            f"{unit_timeout_seconds:g}s minus max_call={max_call_seconds:g}s minus "
            f"shutdown_grace={_SHUTDOWN_GRACE_SECONDS}s leaves {budget:g}s. Raise the "
            f"unit's TimeoutStartSec above "
            f"{_deadline_reserve_seconds(max_call_seconds):g}s, or lower "
            f"synthesis.timeout for this profile. Refusing to run."
        )
    return budget


def install_llm_deadline(profile: str, now: float | None = None) -> float | None:
    """Export PTS_LLM_DEADLINE for this run so the policy's budget test is real.

    Nothing in the estate exports this variable, so resolve_deadline() falls back to
    a flat ``now + 900`` for every profile — 1.5x the entire 600s budget of three of
    the four news units. Spec §5 rule 2 exists precisely to keep the retry loop inside
    its unit, and against that default it can only fire once the unit is already dead.
    The port made that consequential: it introduced real backoff sleeps where the old
    nested loops had none, so a persistent 429 now costs 428-780s of in-loop time
    against roughly 8s before.

    ``setdefault``, not assignment: an operator running the pipeline by hand, or a
    future runner that computes a better value, must still win.

    Wall clock, not monotonic. PTS_LLM_DEADLINE is an absolute POSIX time and
    resolve_deadline compares it against ``time.time()``; a monotonic value here would
    switch the whole mechanism off silently.
    """
    logger = logging.getLogger(__name__)
    max_call_seconds = float(get_settings(profile=profile).get("synthesis", {}).get("timeout", 300))

    # Cross-check the table against the live systemd value. The dangerous direction is
    # LOWERED: if the unit's TimeoutStartSec was reduced and the table was not, the code
    # over-budgets and can grant a token-push wait the unit cannot survive, resulting in
    # SIGKILL with no alert email. Querying at startup catches that silently and safely.
    table_timeout = _UNIT_TIMEOUT_SECONDS.get(profile)
    effective_timeout: float | None = table_timeout
    if table_timeout is not None:
        systemd_timeout = _query_systemd_timeout(profile)
        if systemd_timeout is not None and systemd_timeout != table_timeout:
            effective_timeout = min(table_timeout, systemd_timeout)
            logger.warning(
                "unit 'news-%s': live TimeoutStartSec=%gs disagrees with table value=%gs; "
                "using the smaller (%gs). Update _UNIT_TIMEOUT_SECONDS to silence this.",
                profile,
                systemd_timeout,
                table_timeout,
                effective_timeout,
            )

    budget = _llm_budget_seconds(profile, max_call_seconds, unit_timeout_seconds=effective_timeout)
    if budget is None:
        logger.info(
            "profile '%s' has no systemd unit; leaving PTS_LLM_DEADLINE unset "
            "(the policy applies its own default budget)",
            profile,
        )
        return None

    deadline = (time.time() if now is None else now) + budget
    os.environ.setdefault("PTS_LLM_DEADLINE", repr(deadline))
    installed = float(os.environ["PTS_LLM_DEADLINE"])
    if installed != deadline:
        # setdefault kept an inherited value. Report what is actually in effect:
        # announcing the computed budget here would describe a policy the run is
        # not running under.
        logger.info(
            "PTS_LLM_DEADLINE was already set to %g and is kept; the computed "
            "budget for '%s' would have been %gs.",
            installed,
            profile,
            budget,
        )
        return installed
    logger.info(
        "LLM budget for '%s': %gs (TimeoutStartSec=%gs - max_call=%gs - grace=%gs). "
        "Largest backoff the policy can emit is %gs.",
        profile,
        budget,
        effective_timeout,
        max_call_seconds,
        _SHUTDOWN_GRACE_SECONDS,
        _MAX_REACHABLE_BACKOFF_SECONDS,
    )
    return deadline


def _may_wait_for_token_push(max_call_seconds: float, now: float | None = None) -> bool:
    """True when this run's remaining budget can fund a wait for the Mac's token push.

    Deliberately the same test ``decide()`` applies before it returns WAIT_FOR_PUSH
    (``now + wait + max_call_seconds > deadline`` -> UNRECOVERABLE_AUTH), so the
    pre-flight and the reactive path inside the policy loop cannot disagree about what
    the budget affords.

    Derived from the budget, never from the profile's name. On today's numbers only
    news-digest passes — 2010s of budget against the 1020 + 300 the wait needs — while
    the three 600s units sit at 210s and never do. Written this way, changing a unit's
    TimeoutStartSec changes the behaviour automatically, where a hardcoded profile list
    would go stale and silently contradict ``_llm_budget_seconds``.

    Evaluated against the clock rather than granted once at startup, because fetching
    and tagging run first: a slow fetch can consume the room the wait needed, and the
    honest answer then is no.
    """
    now = time.time() if now is None else now
    return now + PUSH_WAIT_SECONDS + max_call_seconds <= resolve_deadline(now, os.environ)


def _probe_retry_budget_seconds(max_call_seconds: float, now: float | None = None) -> float:
    """Seconds this run can spend re-probing gcloud before it accepts the failure as real.

    Same arithmetic as ``_may_wait_for_token_push`` above, asked of a much smaller
    remedy: what is left after reserving one worst-case call is what the pre-flight may
    spend proving a credential is genuinely dead rather than momentarily refused. It
    shrinks as fetching and tagging spend the clock, reaching zero (the historic single
    sample) for a run with nothing left to give.

    Then capped at what ``check_gcloud_auth`` can actually spend, which is 112s and not
    the 1710s of raw slack news-digest starts with. The cap is not cosmetic tidying:
    ``_preflight_auth_ok`` RESERVES this figure before it asks whether the same slack
    can also fund a token-push wait, so an uncapped value would deny the digest a wait
    it can easily afford, while leaving it unreserved lets the two remedies run in
    sequence off one pool of seconds counted once. Both are the double count
    ``_deadline_reserve_seconds`` warns about, in opposite directions.
    """
    now = time.time() if now is None else now
    slack = resolve_deadline(now, os.environ) - now - max_call_seconds
    return max(0.0, min(slack, PROBE_RETRY_WORST_CASE_SECONDS))


def _preflight_auth_ok(synthesis_config: dict) -> bool:
    """Pre-flight gcloud check, permitting a token-push wait only if the budget funds it.

    One clock reading, and the cheap remedy is priced first: the wait permission is
    asked from the far side of a fully spent re-probe budget, because if both remedies
    fire they fire in that order and the seconds are only there once.
    """
    if llm_backend.on_api():
        # NEWS_LLM_BACKEND=api: the calls use an API key, so gcloud has no say. The
        # only thing to check before the run is that there is a key to send.
        if llm_backend.api_key() is None:
            logging.getLogger(__name__).error(
                "NEWS_LLM_BACKEND=api but no API key: set ANTHROPIC_API_KEY or put the "
                "key in the file %s names (default %s)",
                llm_backend.KEY_FILE_ENV,
                llm_backend.DEFAULT_KEY_FILE,
            )
            return False
        return True
    max_call_seconds = float(synthesis_config.get("timeout", 300))
    now = time.time()
    probe_retry_seconds = _probe_retry_budget_seconds(max_call_seconds, now=now)
    return check_gcloud_auth(
        may_wait_for_push=_may_wait_for_token_push(max_call_seconds, now=now + probe_retry_seconds),
        probe_retry_seconds=probe_retry_seconds,
    )


def get_time_window(now: datetime, last_digest_at: datetime | None, tz_name: str) -> str:
    """Build human-readable time window string.

    Args:
        now: Current datetime (UTC)
        last_digest_at: Last digest timestamp (UTC) or None
        tz_name: Timezone name (e.g. "Europe/Athens")

    Returns:
        Formatted string like "09:00–13:00 Athens, April 5 2026"
    """
    tz = ZoneInfo(tz_name)
    now_local = now.astimezone(tz)

    if last_digest_at is None:
        # No previous digest, use generic window
        return f"recent news — {now_local.strftime('%B %-d %Y')}"

    last_local = last_digest_at.astimezone(tz)

    # Format: HH:MM–HH:MM Athens, Month D YYYY
    start_time = last_local.strftime("%H:%M")
    end_time = now_local.strftime("%H:%M")
    date_str = now_local.strftime("%B %-d %Y")

    return f"{start_time}–{end_time} Athens, {date_str}"


def get_next_digest_time(current_time_str: str, schedule: list[str]) -> str:
    """Find next digest time in schedule.

    Args:
        current_time_str: Current time as "HH:MM" string
        schedule: List of times like ["09:00", "13:00", "17:00", "21:00"]

    Returns:
        Next scheduled time string (wraps to first time if past last)
    """
    # Parse current time
    current_hour, current_minute = map(int, current_time_str.split(":"))
    current_minutes = current_hour * 60 + current_minute

    # Find next time
    for time_str in schedule:
        hour, minute = map(int, time_str.split(":"))
        minutes = hour * 60 + minute
        if minutes > current_minutes:
            return time_str

    # Wrap to first time (tomorrow)
    return schedule[0]


def log_run(
    log_path: str,
    run_type: str,
    article_count: int,
    new_count: int,
    synthesis_ok: bool,
    sent_ok: bool | None,
    duration_seconds: float,
) -> None:
    """Append run summary to log file.

    Args:
        log_path: Path to log file
        run_type: "scheduled" or "adhoc"
        article_count: Total articles processed
        new_count: New articles (not duplicates)
        synthesis_ok: Whether synthesis succeeded
        sent_ok: True=sent OK, False=send FAILED, None=no email (store-only run)
        duration_seconds: Total execution time
    """
    log_file = Path(log_path).expanduser()
    log_file.parent.mkdir(parents=True, exist_ok=True)

    now = datetime.now(UTC)
    timestamp = now.isoformat()

    synthesis_status = "synthesis OK" if synthesis_ok else "synthesis FAILED"
    if sent_ok is None:
        email_status = "no email"
    elif sent_ok:
        email_status = "sent OK"
    else:
        email_status = "send FAILED"

    line = (
        f"{timestamp} | {run_type} | "
        f"articles: {article_count} | new: {new_count} | "
        f"{synthesis_status} | {email_status} | "
        f"duration: {duration_seconds:.1f}s\n"
    )

    with open(log_file, "a", encoding="utf-8") as f:
        f.write(line)


async def run_pipeline(
    run_type: str = "scheduled",
    profile: str = "digest",
    query: str | None = None,
    hours: int = 24,
    print_only: bool = False,
) -> bool:
    """Execute the appropriate pipeline based on profile.

    Returns True when the run delivered a synthesized digest, False when it withheld
    one (see _delivered). main() turns False into a non-zero exit.

    Args:
        run_type: "scheduled" or "adhoc"
        profile: "digest", "monitor", or "topic"
        query: Free-text query (required for topic profile)
        hours: Time window in hours (topic profile only)
        print_only: If True, print HTML to stdout instead of emailing (topic only)
    """
    if profile == "monitor":
        return await run_monitor_pipeline(run_type=run_type)
    if profile == "topic":
        assert query is not None, "topic profile requires --query"
        return await run_topic_pipeline(query=query, hours=hours, print_only=print_only)
    if profile == "stack":
        return await run_stack_pipeline(run_type=run_type)
    if profile == "market":
        return await run_market_pipeline(run_type=run_type)
    return await run_digest_pipeline(run_type=run_type)


def _setup_digest_pipeline(settings: dict, sources: dict):
    """Extract and prepare pipeline configuration."""
    pipeline_config = settings["pipeline"]
    email_config = settings["email"]
    storage_config = settings["storage"]
    schedule_config = settings["schedule"]
    synthesis_config = settings.get("synthesis", {})
    scoring_config = settings.get("scoring", {})

    db_path = Path(storage_config["db_path"]).expanduser()
    run_log_path = Path(storage_config["run_log_path"]).expanduser()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Every source type contributes, not just rss_feeds: a tier declared on an
    # html_sources or api_sources entry would otherwise be silently scored as 2.
    all_sources = [
        source
        for key in ("rss_feeds", "html_sources", "api_sources", "changelog_sources")
        for source in sources.get(key, [])
    ]
    source_tiers = {source["name"]: source.get("tier", 2) for source in all_sources}
    # Slow-publishing curated sources may declare a longer age window than the
    # profile's news-wire default; absent here means the default applies.
    source_max_age = {
        source["name"]: source["max_age_hours"]
        for source in all_sources
        if source.get("max_age_hours")
    }
    # A source whose body is boilerplate by nature (exchange filings: "please see
    # the attached announcement") may declare a lower word floor. 0 is a real value.
    source_min_words = {
        source["name"]: source["min_words"] for source in all_sources if "min_words" in source
    }
    # Written by the Mac harvester and rsynced here; read-only on this side.
    transcripts_db_path = Path(
        storage_config.get("transcripts_db_path", db_path.parent / "transcripts.db")
    ).expanduser()

    return {
        "pipeline": pipeline_config,
        "email": email_config,
        "schedule": schedule_config,
        "synthesis": synthesis_config,
        "scoring": scoring_config,
        "db_path": db_path,
        "run_log_path": run_log_path,
        "source_tiers": source_tiers,
        "source_max_age": source_max_age,
        "source_min_words": source_min_words,
        "transcripts_db_path": transcripts_db_path,
    }


# Every kind of thing that counts as "a source". The footer reports a count and a
# silent-source tally side by side, and they were computed from different key sets:
# the count from rss_feeds alone, the tally from all four. A stack run printed
# "79 sources ... 33 silent" where the 33 was out of 82. One tuple, one denominator.
_SOURCE_KEYS = ("rss_feeds", "html_sources", "api_sources", "changelog_sources")


def _configured_source_names(sources: dict) -> list[str]:
    """Every configured source name across all source kinds."""
    return [src["name"] for key in _SOURCE_KEYS for src in sources.get(key, []) if src.get("name")]


def _record_fetch(conn, sources: dict, raw_articles: list, fetch_errors: list[str]) -> None:
    """Record each source's fetch outcome for the health note. Never raises."""
    try:
        record_fetch_outcomes(conn, sources, raw_articles, fetch_errors)
    except Exception as e:
        logging.getLogger(__name__).warning(
            f"Recording fetch outcomes failed: {type(e).__name__}: {e}"
        )


def _source_health_note(conn, sources: dict, pipeline: str | None) -> str:
    """One-line footer note naming sources that have gone quiet for real.

    Keyed on when each source last produced an article, not on this run's yield,
    so a quiet Saturday does not read the same as a broken feed. Never raises:
    a health report is not worth failing a digest over.
    """
    try:
        configured = _configured_source_names(sources)
        return format_health_note(stale_sources(conn, configured, pipeline=pipeline))
    except Exception as e:
        logging.getLogger(__name__).warning(f"Source health check failed: {type(e).__name__}: {e}")
        return ""


def _select_digest_articles(all_recent: list, pipeline_config: dict):
    """Select top articles for digest with per-source diversity cap."""
    max_digest = pipeline_config.get("max_digest_articles", 300)
    max_per_source = pipeline_config.get("max_articles_per_source", 20)

    all_recent.sort(key=lambda a: a.relevance_score, reverse=True)
    source_counts: dict[str, int] = {}
    capped_articles = []

    for article in all_recent:
        count = source_counts.get(article.source, 0)
        if count < max_per_source:
            capped_articles.append(article)
            source_counts[article.source] = count + 1
        if len(capped_articles) >= max_digest:
            break

    return capped_articles


# The five pipelines share one shape, fetch -> process -> store -> synthesize ->
# deliver, and used to paste the same three blocks apiece: the synthesis dispatch,
# the deliver branch and the run tail (#41). These helpers are those blocks, so a
# sixth profile gets them by calling, not by copying.

_AUTH_EXPIRED_FALLBACK = "gcloud auth expired — skipping synthesis, using fallback"


def _previous_highlights(last_digest) -> list[str]:
    """The last digest's executive_brief, for continuity; [] when absent or unreadable."""
    if not (last_digest and last_digest.synthesis_text):
        return []
    try:
        previous_synthesis = json.loads(last_digest.synthesis_text)
    except json.JSONDecodeError:
        return []
    if isinstance(previous_synthesis, dict):
        return previous_synthesis.get("executive_brief", [])
    return []


def _log_fetch_errors(fetch_errors: list) -> None:
    """Count every fetch error, show the first five."""
    if fetch_errors:
        logger = logging.getLogger(__name__)
        logger.warning(f"Fetch errors: {len(fetch_errors)}")
        for error in fetch_errors[:5]:
            logger.warning(f"  {error}")


def _existing_hashes(conn, articles: list, pipeline: str | None = None) -> set[str]:
    """Hash every fetched article (tagging its pipeline first) and return those stored."""
    existing: set[str] = set()
    for article in articles:
        if pipeline:
            article.pipeline = pipeline
        article.compute_hash()
        if get_article_by_hash(conn, article.content_hash):
            existing.add(article.content_hash)
    return existing


def _synthesize_or_fallback(
    synthesize_fn,
    fallback_fn,
    articles: list,
    synthesis_config: dict,
    *,
    auth_ok: bool,
    require_articles: bool = True,
    auth_warning: str = _AUTH_EXPIRED_FALLBACK,
    **prompt_inputs,
):
    """SYNTHESIZE, or substitute the profile's fallback with synthesis_ok=False.

    Returns ``(result, synthesis_ok)``: a dict on success, the fallback str otherwise.
    Digest and monitor synthesize even an empty pool (``require_articles=False``).
    """
    if auth_ok and (articles or not require_articles):
        return synthesize_fn(
            articles=articles,
            **prompt_inputs,
            max_retries=synthesis_config.get("max_retries", 2),
            timeout=synthesis_config.get("timeout", 300),
            claude_command=synthesis_config.get("claude_command", "claude"),
            claude_args=synthesis_config.get("claude_args", []),
        )
    logger = logging.getLogger(__name__)
    if not auth_ok:
        logger.warning(auth_warning)
    else:
        logger.warning("No articles fetched — using fallback")
    return fallback_fn(articles), False


def _synthesis_payload(synthesis_result, synthesis_ok: bool, clean=None) -> tuple[dict, str]:
    """``(synthesis_data, synthesis_text)``: what the renderer reads, what the row keeps.

    Contract: every synthesizer returns a dict on success and a str on failure.
    ``clean`` is the profile's review and citation filtering, applied on success only.
    """
    if synthesis_ok:
        assert isinstance(synthesis_result, dict)
        synthesis_data = clean(synthesis_result) if clean else synthesis_result
        return synthesis_data, json.dumps(synthesis_data)
    # Fallback case - plain text
    assert isinstance(synthesis_result, str)
    return {"fallback_text": synthesis_result}, synthesis_result


def _reviewed(synthesis: dict, articles: list, job: str, synthesis_config: dict) -> dict:
    """VERACITY REVIEW, which runs before citation_filter.

    citation_filter flattens bullets to plain strings and would destroy the
    article_ids the review needs. Strikes claims the cited article does not actually
    support. Degrades to the unreviewed digest on any failure; never empties it.
    """
    from news.reviewer import review_and_log

    return review_and_log(synthesis, articles, job=job, synthesis_config=synthesis_config)


def _clean_digest_synthesis(synthesis: dict, *, articles: list, synthesis_config: dict) -> dict:
    from news.citation_filter import (
        enrich_section_articles,
        filter_unsourced_bullets,
        filter_unsourced_sections,
    )

    synthesis_data = _reviewed(synthesis, articles, "digest", synthesis_config)
    synthesis_data["executive_brief"] = filter_unsourced_bullets(
        synthesis_data.get("executive_brief", []), articles
    )
    synthesis_data["what_changed"] = filter_unsourced_bullets(
        synthesis_data.get("what_changed", []), articles
    )
    synthesis_data["sections"] = enrich_section_articles(
        filter_unsourced_sections(synthesis_data.get("sections", []), articles),
        articles,
    )
    return synthesis_data


def _clean_monitor_synthesis(synthesis: dict, *, articles: list, synthesis_config: dict) -> dict:
    from news.citation_filter import (
        enrich_mentions,
        filter_competitor_watch,
        filter_unsourced_bullets,
    )

    synthesis_data = _reviewed(synthesis, articles, "monitor", synthesis_config)
    synthesis_data["executive_brief"] = filter_unsourced_bullets(
        synthesis_data.get("executive_brief", []), articles
    )
    synthesis_data["alerts"] = filter_unsourced_bullets(synthesis_data.get("alerts", []), articles)
    synthesis_data["company_mentions"] = enrich_mentions(
        synthesis_data.get("company_mentions", []), articles
    )
    synthesis_data["competitor_watch"] = filter_competitor_watch(
        synthesis_data.get("competitor_watch"), articles
    )
    synthesis_data["mention_count"] = len(synthesis_data["company_mentions"])
    return synthesis_data


def _clean_stack_synthesis(synthesis: dict, *, articles: list, synthesis_config: dict) -> dict:
    from news.citation_filter import (
        filter_unsourced_bullets,
        filter_unsourced_sections,
    )

    synthesis_data = _reviewed(synthesis, articles, "stack", synthesis_config)
    for key in ("executive_brief", "try_this", "recommendations"):
        synthesis_data[key] = filter_unsourced_bullets(synthesis_data.get(key, []), articles)
    synthesis_data["sections"] = filter_unsourced_sections(
        synthesis_data.get("sections", []), articles
    )
    return synthesis_data


def _clean_market_synthesis(synthesis: dict, *, articles: list) -> dict:
    from news.citation_filter import (
        filter_unsourced_bullets,
        filter_unsourced_sections,
    )

    synthesis["executive_brief"] = filter_unsourced_bullets(
        synthesis.get("executive_brief", []), articles
    )
    synthesis["sections"] = filter_unsourced_sections(synthesis.get("sections", []), articles)
    return synthesis


def _athens_clock(start_time: datetime) -> tuple[datetime, str, str]:
    """``(now_athens, time_display, date_display)`` for the run's header and subject."""
    now_athens = start_time.astimezone(_ATHENS_TZ)
    return now_athens, now_athens.strftime("%H:%M"), now_athens.strftime("%a %-d %b").lower()


def _render_or_alert(
    synthesis_ok: bool, render, alert_label: str, now_athens: datetime, next_run: str
) -> tuple[str, str]:
    """DELIVER: ``(subject, html)`` of the rendered digest, or of a one-line alert.

    Synthesis failed: send a one-line alert, NOT the unsynthesized dump. ``render``
    is only called on success, so the source-health query runs only then too.
    """
    if synthesis_ok:
        return render()
    _, time_display, date_display = _athens_clock(now_athens)
    subject = build_alert_subject(alert_label, now_athens)
    html_output = build_alert_html(
        label=alert_label,
        time_display=time_display,
        date_display=date_display,
        reason=_SYNTH_FAIL_REASON,
        next_run=next_run,
    )
    return subject, html_output


def _send_or_save(
    subject: str,
    html_output: str,
    recipient: str,
    *,
    label: str,
    failure_log: str,
    failure_title: str,
) -> bool:
    """Send the email; on failure save the HTML under ``label`` and raise a notification."""
    email_sent = send_email(subject=subject, html_body=html_output, recipient=recipient)
    if not email_sent:
        logging.getLogger(__name__).error(failure_log)
        fallback_path = save_fallback(html_output, label=label)
        notify_macos(title=failure_title, message=f"Saved to {fallback_path}")
    return email_sent


def _record_digest(conn, digest: Digest, email_sent: bool) -> None:
    """Record the digest row, stamped sent only if the email went out."""
    digest_id = insert_digest(conn, digest)
    if email_sent:
        update_digest_sent(conn, digest_id)


def _finish_run(
    conn,
    start_time: datetime,
    run_log_path,
    run_type: str,
    *,
    article_count: int,
    new_count: int,
    synthesis_ok: bool,
    sent_ok: bool | None,
    done_message: str | None,
) -> bool:
    """The tail: close the db, append to runs.log, log the duration, return the verdict."""
    conn.close()
    duration = (datetime.now(UTC) - start_time).total_seconds()
    log_run(
        log_path=str(run_log_path),
        run_type=run_type,
        article_count=article_count,
        new_count=new_count,
        synthesis_ok=synthesis_ok,
        sent_ok=sent_ok,
        duration_seconds=duration,
    )
    if done_message:
        logging.getLogger(__name__).info(f"{done_message} in {duration:.1f}s")
    return _delivered(synthesis_ok, sent_ok)


async def run_digest_pipeline(run_type: str = "scheduled") -> bool:
    """Execute the full news digest pipeline.

    Args:
        run_type: "scheduled" or "adhoc"
    """
    start_time = datetime.now(UTC)
    logger = logging.getLogger(__name__)
    logger.info(f"Starting {run_type} pipeline run")

    # Load configurations
    settings = get_settings()
    sources = get_sources()
    categories_config = get_categories()

    # Setup pipeline configuration and paths
    config = _setup_digest_pipeline(settings, sources)

    # Connect to database
    conn = get_connection(config["db_path"])
    init_db(conn)

    # Get last digest for time window calculation
    last_digest = get_last_digest(conn)
    last_digest_at = last_digest.created_at if last_digest else None

    # Calculate time window
    time_window = get_time_window(
        start_time,
        last_digest_at,
        config["schedule"]["timezone"],
    )
    logger.info(f"Time window: {time_window}")

    # Get previous highlights from last digest
    previous_highlights = _previous_highlights(last_digest)

    # FETCH: Get articles from RSS feeds (+ any feed-less HTML sources)
    logger.info(f"Fetching {len(sources['rss_feeds'])} RSS feeds")
    raw_articles, fetch_errors = await fetch_all_sources(sources)
    _record_fetch(conn, sources, raw_articles, fetch_errors)
    logger.info(f"Fetched {len(raw_articles)} articles")
    _log_fetch_errors(fetch_errors)

    # PROCESS: Get existing hashes and process articles
    logger.info("Processing articles")
    existing_hashes = _existing_hashes(conn, raw_articles)

    processed_articles, process_stats = process_articles(
        articles=raw_articles,
        existing_hashes=existing_hashes,
        categories_config=categories_config,
        scoring_config=config["scoring"],
        source_tiers=config["source_tiers"],
        min_words=config["pipeline"]["min_article_length_words"],
        max_age_hours=config["pipeline"]["max_article_age_hours"],
        source_max_age=config["source_max_age"],
    )

    logger.info(
        f"Processing complete: {process_stats['output_count']} new articles "
        f"({process_stats['duplicates']} duplicates, {process_stats['quality_dropped']} quality drops)"
    )

    # STORE: Insert new articles into database
    for article in processed_articles:
        insert_article(conn, article)

    # DIGEST POOL: Pull last 48h of articles from DB for synthesis
    digest_window = timedelta(hours=config["pipeline"].get("digest_window_hours", 48))
    digest_since = start_time - digest_window
    all_recent = get_articles_since(conn, digest_since, min_score=0)

    # Select top articles by relevance score, with per-source diversity limit
    capped_articles = _select_digest_articles(all_recent, config["pipeline"])

    logger.info(
        f"Digest pool: {len(all_recent)} articles from last "
        f"{config['pipeline'].get('digest_window_hours', 48)}h, "
        f"selected top {len(capped_articles)} by score"
    )

    # SYNTHESIZE: Check auth first — skip synthesis if expired (avoid wasted retries)
    from news.synthesizer import build_fallback_digest

    synthesis_result, synthesis_ok = _synthesize_or_fallback(
        synthesize,
        build_fallback_digest,
        capped_articles,
        config["synthesis"],
        auth_ok=_preflight_auth_ok(config["synthesis"]),
        require_articles=False,
        previous_highlights=previous_highlights,
        time_window=time_window,
    )

    relevant_articles = all_recent

    # Prepare synthesis data for rendering
    synthesis_data, synthesis_text = _synthesis_payload(
        synthesis_result,
        synthesis_ok,
        partial(
            _clean_digest_synthesis,
            articles=capped_articles,
            synthesis_config=config["synthesis"],
        ),
    )

    # Calculate next digest time
    now_athens, time_display, date_display = _athens_clock(start_time)
    next_digest = get_next_digest_time(time_display, config["schedule"]["runs"])

    # DELIVER: Render HTML and send email
    source_count = len(_configured_source_names(sources))

    def render() -> tuple[str, str]:
        subject = build_subject(
            dt=now_athens,
            is_adhoc=(run_type == "adhoc"),
            partial_sources=(len(fetch_errors) > 0),
            synthesis_failed=False,
            article_count=len(relevant_articles),
            source_count=source_count,
        )
        html_output = render_digest_html(
            synthesis=synthesis_data,
            article_count=len(relevant_articles),
            source_count=source_count,
            time_display=time_display,
            date_display=date_display,
            next_digest=next_digest,
            subject=subject,
            health_note=_source_health_note(conn, sources, "digest"),
        )
        return subject, html_output

    subject, html_output = _render_or_alert(
        synthesis_ok, render, "News Digest", now_athens, next_digest
    )

    email_sent = _send_or_save(
        subject,
        html_output,
        config["email"]["recipient"],
        label="digest",
        failure_log="Email send failed - saving fallback and notifying",
        failure_title="News Digest Send Failed",
    )

    # Record digest in database
    digest = Digest(
        digest_type=run_type,
        created_at=start_time,
        article_count=len(relevant_articles),
        synthesis_text=synthesis_text,
        html_output=html_output,
        sent_at=None,
    )
    _record_digest(conn, digest, email_sent)

    return _finish_run(
        conn,
        start_time,
        config["run_log_path"],
        run_type,
        article_count=len(processed_articles),
        new_count=process_stats["output_count"],
        synthesis_ok=synthesis_ok,
        sent_ok=email_sent,
        done_message="Pipeline complete",
    )


async def run_monitor_pipeline(run_type: str = "scheduled") -> bool:
    """Execute the brand monitoring pipeline.

    Args:
        run_type: "scheduled" or "adhoc"
    """
    start_time = datetime.now(UTC)
    logger = logging.getLogger(__name__)
    logger.info(f"Starting monitor {run_type} pipeline run")

    # Load monitor-specific configurations
    settings = get_settings(profile="monitor")
    sources = get_sources(profile="monitor")
    keywords_config = get_keywords(profile="monitor")

    # Setup pipeline configuration and paths
    config = _setup_digest_pipeline(settings, sources)

    # Connect to database
    conn = get_connection(config["db_path"])
    init_db(conn)

    # Get last monitor digest for continuity
    last_digest = get_last_digest(conn, pipeline="monitor")
    last_digest_at = last_digest.created_at if last_digest else None

    # Calculate time window
    time_window = get_time_window(
        start_time,
        last_digest_at,
        config["schedule"]["timezone"],
    )
    logger.info(f"Monitor time window: {time_window}")

    # Get previous synthesis for trend comparison
    previous_summary = None
    if last_digest and last_digest.synthesis_text:
        try:
            previous_summary = json.loads(last_digest.synthesis_text)
        except json.JSONDecodeError:
            pass

    # FETCH: Get articles from monitor RSS feeds (+ any feed-less HTML sources)
    rss_feeds = sources.get("rss_feeds", [])
    logger.info(f"Fetching {len(rss_feeds)} monitor RSS feeds")
    raw_articles, fetch_errors = await fetch_all_sources(sources)
    _record_fetch(conn, sources, raw_articles, fetch_errors)
    logger.info(f"Fetched {len(raw_articles)} articles")
    _log_fetch_errors(fetch_errors)

    # PROCESS: Dedup, classify, score
    existing_hashes = _existing_hashes(conn, raw_articles, pipeline="monitor")

    # Use keywords config as categories for classification.
    # keywords_config is also threaded into compute_relevance_score so the
    # company/competitor bonuses match the configured names instead of a
    # hardcoded brand list.
    processed_articles, process_stats = process_articles(
        articles=raw_articles,
        existing_hashes=existing_hashes,
        categories_config=keywords_config,
        scoring_config=config["scoring"],
        source_tiers=config["source_tiers"],
        min_words=config["pipeline"]["min_article_length_words"],
        max_age_hours=config["pipeline"]["max_article_age_hours"],
        source_max_age=config["source_max_age"],
        keywords_config=keywords_config,
        require_mention_sources=sources_requiring_mention(sources),
        source_min_words=config["source_min_words"],
    )

    # Set pipeline on all processed articles
    for article in processed_articles:
        article.pipeline = "monitor"

    logger.info(
        f"Processing complete: {process_stats['output_count']} new articles "
        f"({process_stats['duplicates']} duplicates, {process_stats['quality_dropped']} quality drops, "
        f"{process_stats['unmentioned_dropped']} off-topic from require_mention feeds)"
    )

    # Check skip_empty setting
    skip_empty = config["pipeline"].get("skip_empty", True)
    if skip_empty and process_stats["output_count"] == 0 and run_type != "adhoc":
        logger.info("No new mentions — skipping synthesis and delivery")
        # Nothing to say is a delivered outcome, not a withheld one.
        return _finish_run(
            conn,
            start_time,
            config["run_log_path"],
            f"monitor-{run_type}",
            article_count=0,
            new_count=0,
            synthesis_ok=True,
            sent_ok=True,
            done_message=None,
        )

    # STORE: Insert new articles
    for article in processed_articles:
        insert_article(conn, article)

    # DIGEST POOL: Pull recent monitor articles
    digest_window = timedelta(hours=config["pipeline"].get("digest_window_hours", 24))
    digest_since = start_time - digest_window
    all_recent = get_articles_since(conn, digest_since, min_score=0, pipeline="monitor")
    # One slot per story: a syndicated press release arrives through a dozen feeds.
    distinct = collapse_same_headlines(all_recent)

    # Select top articles
    capped_articles = _select_digest_articles(distinct, config["pipeline"])

    logger.info(
        f"Monitor pool: {len(all_recent)} articles, {len(distinct)} distinct headlines, "
        f"selected top {len(capped_articles)}"
    )

    # SYNTHESIZE: Check auth first — skip synthesis if expired (avoid wasted retries)
    from news.monitor_synth import build_monitor_fallback

    synthesis_result, synthesis_ok = _synthesize_or_fallback(
        synthesize_monitor,
        build_monitor_fallback,
        capped_articles,
        config["synthesis"],
        auth_ok=_preflight_auth_ok(config["synthesis"]),
        require_articles=False,
        auth_warning="gcloud auth expired — skipping monitor synthesis, using fallback",
        keywords_config=keywords_config,
        previous_summary=previous_summary,
        time_window=time_window,
        last_run_at=last_digest_at,
    )

    # Prepare synthesis data
    synthesis_data, synthesis_text = _synthesis_payload(
        synthesis_result,
        synthesis_ok,
        partial(
            _clean_monitor_synthesis,
            articles=capped_articles,
            synthesis_config=config["synthesis"],
        ),
    )

    # Calculate next scan time
    now_athens, time_display, date_display = _athens_clock(start_time)
    next_scan = get_next_digest_time(time_display, config["schedule"]["runs"])

    # DELIVER: Render monitor HTML and send email
    source_count = len(_configured_source_names(sources))

    def render() -> tuple[str, str]:
        mention_count = len(synthesis_data.get("company_mentions", []))
        subject = build_monitor_subject(
            dt=now_athens,
            keywords_config=keywords_config,
            is_adhoc=(run_type == "adhoc"),
            mention_count=mention_count,
            source_count=source_count,
            has_alerts=bool(synthesis_data.get("alerts")),
            synthesis_failed=False,
        )
        html_output = render_monitor_html(
            synthesis=synthesis_data,
            mention_count=mention_count,
            source_count=source_count,
            time_display=time_display,
            date_display=date_display,
            keywords_config=keywords_config,
            next_scan=next_scan,
            subject=subject,
            health_note=_source_health_note(conn, sources, "monitor"),
        )
        return subject, html_output

    monitor_label = keywords_config.get("display", {}).get("monitor_label", "Brand Monitor")
    subject, html_output = _render_or_alert(
        synthesis_ok, render, monitor_label, now_athens, next_scan
    )

    email_sent = _send_or_save(
        subject,
        html_output,
        config["email"]["recipient"],
        label="monitor",
        failure_log="Monitor email send failed - saving fallback",
        failure_title="Monitor Send Failed",
    )

    # Record monitor digest in database
    digest = Digest(
        digest_type=run_type,
        created_at=start_time,
        article_count=len(capped_articles),
        synthesis_text=synthesis_text,
        html_output=html_output,
        sent_at=None,
        pipeline="monitor",
    )
    _record_digest(conn, digest, email_sent)

    return _finish_run(
        conn,
        start_time,
        config["run_log_path"],
        f"monitor-{run_type}",
        article_count=len(processed_articles),
        new_count=process_stats["output_count"],
        synthesis_ok=synthesis_ok,
        sent_ok=email_sent,
        done_message="Monitor pipeline complete",
    )


async def _enrich_stack_fetch(conn, raw_articles: list, sources: dict, config: dict) -> None:
    """ENRICH the raw fetch: fill thin bodies, then attach transcript abstracts.

    Both run before hashing and scoring. Bodies are hash input, so they must land
    first; the transcript abstract is a separate field, so the hash input is
    untouched, and doing it here is what lets process_articles score on what was
    actually said.

    Body fill is opt-in per source via `extract_content: true`, bounded by a fetch
    cap and a wall-clock budget. Without it, Hugging Face Blog (median 0 content
    words) and Google Research Blog (3) lose every article to the 10-word quality gate.
    """
    from news.content_enrich import enrich_thin_articles

    logger = logging.getLogger(__name__)
    body_filled, body_tried = await enrich_thin_articles(
        raw_articles,
        sources,
        min_words=config["pipeline"]["min_article_length_words"],
        default_max_age_hours=config["pipeline"]["max_article_age_hours"],
    )
    if body_tried:
        logger.info(f"Content enrichment: {body_filled}/{body_tried} thin articles filled")

    enriched, video_total = enrich_articles(raw_articles, config["transcripts_db_path"])
    if not video_total:
        return
    logger.info(f"Transcript enrichment: {enriched}/{video_total} YouTube items enriched")
    # A video first stored before the harvester reached it is dropped as a
    # duplicate on every later run (its hash is unchanged by design), so it
    # would never receive its abstract. Backfill it onto the stored row.
    backfilled = backfill_transcript_abstracts(conn, raw_articles)
    if backfilled:
        logger.info(f"Backfilled abstracts onto {backfilled} previously-stored article(s)")


def _upgrade_changelog_digests(
    conn,
    processed_articles: list,
    raw_articles: list,
    *,
    auth_ok: bool,
    digest_since: datetime,
    start_time: datetime,
) -> list:
    """ENRICH: upgrade the parse-time changelog delta to prose, before STORE.

    Returns the entries that carry a delta to write back after STORE (see
    _backfill_changelog). Deliberately post-dedup and not beside the transcript
    enrichment: at that point the candidate set is the raw fetch, 159 entries, which
    at the measured per-call cost is ~2,900s against a 600s unit. Post-dedup the
    steady state is under three calls a week and ~92% of runs make none at all.
    """
    survived = [a for a in processed_articles if a.changelog_digest]
    fresh_urls = {a.url for a in processed_articles}
    # A body edit outside the first 200 characters moves content_hash but not the
    # url, so an already-upgraded entry can survive dedup and look new. Paying for
    # it again buys nothing: insert_article will not overwrite the stored row and
    # backfill refuses a row that already reads 'llm'.
    already = urls_already_upgraded(conn, [a.url for a in survived])
    fresh = [a for a in survived if a.url not in already]
    # An entry whose upgrade timed out is a dedup drop on every later run, so
    # without this half it would keep the deterministic fallback forever. One
    # query, then an O(1) membership test per article.
    retry_urls = urls_awaiting_changelog_upgrade(
        conn,
        [a.url for a in raw_articles if a.changelog_digest and a.url not in fresh_urls],
        since=digest_since,
    )
    stale = [a for a in raw_articles if a.url in retry_urls]
    if auth_ok and (fresh or stale):
        candidates = sorted(
            fresh + stale,
            key=lambda a: a.published_at or start_time,
            reverse=True,
        )
        upgraded, attempted = enrich_changelog_digests(candidates)
        logging.getLogger(__name__).info(
            f"Changelog digests: {upgraded}/{attempted} upgraded to prose"
        )
    return fresh + stale


def _backfill_changelog(conn, pending: list) -> None:
    """Write the (possibly upgraded) changelog digests onto rows already stored."""
    if pending:
        rewritten = backfill_changelog_digests(conn, pending)
        if rewritten:
            logging.getLogger(__name__).info(
                f"Backfilled changelog digests onto {rewritten} stored article(s)"
            )


async def _stack_community(conn, start_time: datetime):
    """The weekly community block (news/community.py); None when not configured.

    Items a stack brief already cited inside the lookback window are dropped, so the
    block carries only what the daily briefs missed. Never raises.
    """
    from news.community import gather_community

    settings = get_community_settings(profile="stack")
    if not settings:
        return None
    since = start_time - timedelta(days=int(settings.get("lookback_days", 7)))
    seen = get_digest_texts_since(conn, since, pipeline="stack")
    result = await gather_community(settings, start_time, seen_text=seen, env=dict(os.environ))
    if result.groups or result.failed:
        counts = {name: len(items) for name, items in result.groups.items()}
        logging.getLogger(__name__).info(
            f"Community block: {counts}, failed: {result.failed or 'none'}"
        )
    return result


async def run_stack_pipeline(run_type: str = "scheduled") -> bool:
    """Execute the stack (AI/dev intelligence) pipeline."""
    start_time = datetime.now(UTC)
    logger = logging.getLogger(__name__)
    logger.info(f"Starting stack {run_type} pipeline run")

    settings = get_settings(profile="stack")
    sources = get_sources(profile="stack")
    categories_config = get_categories(profile="stack")

    config = _setup_digest_pipeline(settings, sources)

    conn = get_connection(config["db_path"])
    init_db(conn)

    last_digest = get_last_digest(conn, pipeline="stack")
    last_digest_at = last_digest.created_at if last_digest else None

    time_window = get_time_window(
        start_time,
        last_digest_at,
        config["schedule"]["timezone"],
    )
    logger.info(f"Stack time window: {time_window}")

    previous_highlights = _previous_highlights(last_digest)

    # FETCH (RSS feeds + any feed-less HTML sources)
    rss_feeds = sources.get("rss_feeds", [])
    logger.info(f"Fetching {len(rss_feeds)} stack RSS feeds")
    raw_articles, fetch_errors = await fetch_all_sources(sources)
    _record_fetch(conn, sources, raw_articles, fetch_errors)
    logger.info(f"Fetched {len(raw_articles)} articles")
    _log_fetch_errors(fetch_errors)

    await _enrich_stack_fetch(conn, raw_articles, sources, config)

    # PROCESS
    existing_hashes = _existing_hashes(conn, raw_articles, pipeline="stack")

    processed_articles, process_stats = process_articles(
        articles=raw_articles,
        existing_hashes=existing_hashes,
        categories_config=categories_config,
        scoring_config=config["scoring"],
        source_tiers=config["source_tiers"],
        min_words=config["pipeline"]["min_article_length_words"],
        max_age_hours=config["pipeline"]["max_article_age_hours"],
        source_max_age=config["source_max_age"],
    )

    for article in processed_articles:
        article.pipeline = "stack"

    logger.info(
        f"Processing complete: {process_stats['output_count']} new articles "
        f"({process_stats['duplicates']} duplicates, "
        f"{process_stats['quality_dropped']} quality drops)"
    )

    digest_window = timedelta(hours=config["pipeline"].get("digest_window_hours", 36))
    digest_since = start_time - digest_window

    # Resolved before the enrichment rather than at synthesis, because every
    # changelog upgrade is a claude CLI call too: on a run with expired ADC the
    # enrichment would otherwise spend its whole 135s worst case on calls that
    # cannot succeed, and only then discover the credential is dead.
    auth_ok = _preflight_auth_ok(config["synthesis"])

    changelog_pending = _upgrade_changelog_digests(
        conn,
        processed_articles,
        raw_articles,
        auth_ok=auth_ok,
        digest_since=digest_since,
        start_time=start_time,
    )

    # STORE
    for article in processed_articles:
        insert_article(conn, article)

    _backfill_changelog(conn, changelog_pending)

    # POOL: pull recent stack articles, plus the ones this run's feeds returned that
    # another profile had already stored (a shared url is stored once, under the first
    # profile to fetch it, so without this the shared feeds never reach the brief).
    all_recent = get_articles_since(conn, digest_since, min_score=0, pipeline="stack")
    own_urls = {a.url for a in all_recent}
    all_recent += [
        a
        for a in get_borrowed_articles(
            conn, [a.url for a in raw_articles], digest_since, pipeline="stack"
        )
        if a.url not in own_urls
    ]

    capped_articles = _select_digest_articles(all_recent, config["pipeline"])
    logger.info(f"Stack pool: {len(all_recent)} articles, selected top {len(capped_articles)}")

    # Coverage is measured over the articles that actually reach the brief, not
    # over everything fetched this run. The fetch set includes duplicates and
    # quality drops, so counting it would report a reassuring figure about
    # videos the reader never sees.
    brief_videos = [a for a in capped_articles if extract_video_id(a.url)]
    brief_enriched = sum(1 for a in brief_videos if a.transcript_abstract)

    # SYNTHESIZE
    from news.stack_synth import build_stack_fallback, synthesize_stack

    synthesis_result, synthesis_ok = _synthesize_or_fallback(
        synthesize_stack,
        build_stack_fallback,
        capped_articles,
        config["synthesis"],
        auth_ok=auth_ok,
        previous_highlights=previous_highlights,
        time_window=time_window,
    )

    # Prepare synthesis data
    synthesis_data, synthesis_text = _synthesis_payload(
        synthesis_result,
        synthesis_ok,
        partial(
            _clean_stack_synthesis,
            articles=capped_articles,
            synthesis_config=config["synthesis"],
        ),
    )

    # DELIVER
    now_athens, time_display, date_display = _athens_clock(start_time)
    next_run = get_next_digest_time(time_display, config["schedule"]["runs"])

    source_count = len(_configured_source_names(sources))
    community = await _stack_community(conn, start_time)

    def render() -> tuple[str, str]:
        subject = build_stack_subject(
            dt=now_athens,
            is_adhoc=(run_type == "adhoc"),
            synthesis_failed=False,
            article_count=len(all_recent),
            source_count=source_count,
        )
        html_output = render_stack_html(
            synthesis=synthesis_data,
            article_count=len(all_recent),
            source_count=source_count,
            time_display=time_display,
            date_display=date_display,
            next_run=next_run,
            subject=subject,
            transcript_coverage=(
                f"{brief_enriched}/{len(brief_videos)} videos transcribed" if brief_videos else ""
            ),
            # Every profile counts: the stack shares feeds with the digest, and a shared
            # url is stored under whichever ran first (see get_borrowed_articles).
            health_note=_source_health_note(conn, sources, None),
            community=community,
        )
        return subject, html_output

    subject, html_output = _render_or_alert(synthesis_ok, render, "Stack", now_athens, next_run)

    email_sent = _send_or_save(
        subject,
        html_output,
        config["email"]["recipient"],
        label="stack",
        failure_log="Stack email send failed - saving fallback",
        failure_title="Stack Send Failed",
    )

    digest = Digest(
        digest_type=run_type,
        created_at=start_time,
        article_count=len(all_recent),
        synthesis_text=synthesis_text,
        html_output=html_output,
        sent_at=None,
        pipeline="stack",
    )
    _record_digest(conn, digest, email_sent)

    return _finish_run(
        conn,
        start_time,
        config["run_log_path"],
        f"stack-{run_type}",
        article_count=len(processed_articles),
        new_count=process_stats["output_count"],
        synthesis_ok=synthesis_ok,
        sent_ok=email_sent,
        done_message="Stack pipeline complete",
    )


async def run_market_pipeline(run_type: str = "scheduled") -> bool:
    """Execute the market (market-moving news) pipeline — STORE-ONLY.

    Fetches + tags + synthesizes market-moving news and persists it to news.db
    (pipeline='market'). The trading Investment Brief consumes it via
    recent_for_tickers (holdings) + digest_history(pipeline='market'). No email
    is sent by design; the brief is the consumer.
    """
    start_time = datetime.now(UTC)
    logger = logging.getLogger(__name__)
    logger.info(f"Starting market {run_type} pipeline run")

    settings = get_settings(profile="market")
    sources = get_sources(profile="market")
    categories_config = get_categories(profile="market")

    config = _setup_digest_pipeline(settings, sources)

    conn = get_connection(config["db_path"])
    init_db(conn)

    last_digest = get_last_digest(conn, pipeline="market")
    last_digest_at = last_digest.created_at if last_digest else None

    time_window = get_time_window(
        start_time,
        last_digest_at,
        config["schedule"]["timezone"],
    )
    logger.info(f"Market time window: {time_window}")

    previous_highlights = _previous_highlights(last_digest)

    # FETCH (RSS feeds + any feed-less HTML sources)
    rss_feeds = sources.get("rss_feeds", [])
    logger.info(f"Fetching {len(rss_feeds)} market RSS feeds")
    raw_articles, fetch_errors = await fetch_all_sources(sources)
    _record_fetch(conn, sources, raw_articles, fetch_errors)
    logger.info(f"Fetched {len(raw_articles)} articles")
    _log_fetch_errors(fetch_errors)

    # PROCESS
    existing_hashes = _existing_hashes(conn, raw_articles, pipeline="market")

    processed_articles, process_stats = process_articles(
        articles=raw_articles,
        existing_hashes=existing_hashes,
        categories_config=categories_config,
        scoring_config=config["scoring"],
        source_tiers=config["source_tiers"],
        min_words=config["pipeline"]["min_article_length_words"],
        max_age_hours=config["pipeline"]["max_article_age_hours"],
        source_max_age=config["source_max_age"],
    )

    for article in processed_articles:
        article.pipeline = "market"

    logger.info(
        f"Processing complete: {process_stats['output_count']} new articles "
        f"({process_stats['duplicates']} duplicates, "
        f"{process_stats['quality_dropped']} quality drops)"
    )

    # STORE
    for article in processed_articles:
        insert_article(conn, article)

    # POOL: pull recent market articles
    digest_window = timedelta(hours=config["pipeline"].get("digest_window_hours", 18))
    digest_since = start_time - digest_window
    all_recent = get_articles_since(conn, digest_since, min_score=0, pipeline="market")

    capped_articles = _select_digest_articles(all_recent, config["pipeline"])
    logger.info(f"Market pool: {len(all_recent)} articles, selected top {len(capped_articles)}")

    # SYNTHESIZE
    from news.market_synth import build_market_fallback, synthesize_market

    synthesis_result, synthesis_ok = _synthesize_or_fallback(
        synthesize_market,
        build_market_fallback,
        capped_articles,
        config["synthesis"],
        auth_ok=_preflight_auth_ok(config["synthesis"]),
        previous_highlights=previous_highlights,
        time_window=time_window,
    )

    _, synthesis_text = _synthesis_payload(
        synthesis_result,
        synthesis_ok,
        partial(_clean_market_synthesis, articles=capped_articles),
    )

    # STORE DIGEST (store-only — the Investment Brief consumes this; no email)
    digest = Digest(
        digest_type=run_type,
        created_at=start_time,
        article_count=len(all_recent),
        synthesis_text=synthesis_text,
        html_output="",
        sent_at=None,
        pipeline="market",
    )
    insert_digest(conn, digest)

    # Market is store-only; the standalone email described in the config comment
    # ("set NEWS_MARKET_RECIPIENT to also receive a standalone email") is not yet
    # implemented: there is no render_market_html() function or market HTML template.
    # NEWS_MARKET_RECIPIENT is therefore unreferenced in this file. When a market
    # email template is added, this should check the env var and call send_email().
    return _finish_run(
        conn,
        start_time,
        config["run_log_path"],
        f"market-{run_type}",
        article_count=len(processed_articles),
        new_count=process_stats["output_count"],
        synthesis_ok=synthesis_ok,
        sent_ok=None,  # no email — store-only, no send attempted
        done_message="Market pipeline complete",
    )


async def run_topic_pipeline(
    query: str,
    hours: int = 24,
    print_only: bool = False,
) -> bool:
    """Execute the ad-hoc topic-brief pipeline.

    Args:
        query: User's free-text topic query
        hours: Time window in hours (1-168)
        print_only: If True, print rendered HTML to stdout instead of emailing
    """
    start_time = datetime.now(UTC)
    logger = logging.getLogger(__name__)
    logger.info(f"Starting topic pipeline run | query={query!r} hours={hours}")

    # Load topic-specific configuration
    settings = get_settings(profile="topic")
    pipeline_config = settings["pipeline"]
    email_config = settings["email"]
    storage_config = settings["storage"]
    synthesis_config = settings.get("synthesis", {})
    scoring_config = settings.get("scoring", {})

    db_path = Path(storage_config["db_path"]).expanduser()
    run_log_path = Path(storage_config["run_log_path"]).expanduser()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Connect to database (shared with digest/monitor)
    conn = get_connection(db_path)
    init_db(conn)

    # FETCH: one Google News RSS source per edition (US English + Greek)
    source_configs = build_google_news_sources(query, hours=hours)
    for source_config in source_configs:
        logger.info(f"Fetching Google News RSS for topic | url={source_config['url']}")
    raw_articles, fetch_errors = await fetch_rss_feeds(source_configs)
    logger.info(f"Fetched {len(raw_articles)} articles")
    if fetch_errors:
        for error in fetch_errors:
            logger.warning(f"  fetch error: {error}")

    # PROCESS: dedup + quality filter only — no categorization (no relevant categories)
    existing_hashes = _existing_hashes(conn, raw_articles, pipeline="topic")

    processed_articles, process_stats = process_articles(
        articles=raw_articles,
        existing_hashes=existing_hashes,
        categories_config={"categories": {}},  # no categories for ad-hoc topic
        scoring_config=scoring_config,
        source_tiers={sc["name"]: sc["tier"] for sc in source_configs},
        min_words=pipeline_config["min_article_length_words"],
        max_age_hours=pipeline_config["max_article_age_hours"],
    )

    for article in processed_articles:
        article.pipeline = "topic"

    logger.info(
        f"Processing complete: {process_stats['output_count']} new "
        f"({process_stats['duplicates']} duplicates, "
        f"{process_stats['quality_dropped']} quality drops)"
    )

    # STORE: insert new articles
    for article in processed_articles:
        insert_article(conn, article)

    # SELECT: top N by score for synthesis input
    max_articles = pipeline_config.get("max_digest_articles", 100)
    candidates = sorted(processed_articles, key=lambda a: a.relevance_score, reverse=True)[
        :max_articles
    ]

    # SYNTHESIZE
    synthesis_result, synthesis_ok = _synthesize_or_fallback(
        synthesize_topic,
        build_topic_fallback,
        candidates,
        synthesis_config,
        auth_ok=_preflight_auth_ok(synthesis_config),
        query=query,
        hours=hours,
    )

    synthesis_data, synthesis_text = _synthesis_payload(synthesis_result, synthesis_ok)

    # DELIVER: render HTML; either print or email
    now_athens, time_display, date_display = _athens_clock(start_time)
    source_count = len(candidates)

    subject = build_topic_subject(
        dt=now_athens,
        query=query,
        is_adhoc=True,
        synthesis_failed=(not synthesis_ok),
    )

    html_output = render_topic_html(
        synthesis=synthesis_data,
        query=query,
        hours=hours,
        source_count=source_count,
        time_display=time_display,
        date_display=date_display,
        subject=subject,
    )

    email_sent = False
    if print_only:
        print(html_output)
        logger.info("Printed topic brief to stdout (--print)")
    else:
        email_sent = _send_or_save(
            subject,
            html_output,
            email_config["recipient"],
            label="topic",
            failure_log="Topic email send failed - saving fallback",
            failure_title="Topic Brief Send Failed",
        )

    # Record topic digest in database
    digest = Digest(
        digest_type="adhoc",
        created_at=start_time,
        article_count=source_count,
        synthesis_text=synthesis_text,
        html_output=html_output,
        sent_at=None,
        pipeline="topic",
    )
    _record_digest(conn, digest, email_sent)

    return _finish_run(
        conn,
        start_time,
        run_log_path,
        "topic-adhoc",
        article_count=len(processed_articles),
        new_count=process_stats["output_count"],
        synthesis_ok=synthesis_ok,
        sent_ok=(email_sent or print_only),
        done_message="Topic pipeline complete",
    )


def main() -> None:
    """Main entry point with CLI parsing and lock management."""
    setup_logging()
    logger = logging.getLogger(__name__)

    # Parse arguments
    parser = argparse.ArgumentParser(description="News Reader Pipeline")
    parser.add_argument(
        "--scheduled",
        action="store_const",
        const="scheduled",
        dest="run_type",
        help="Scheduled run (default)",
    )
    parser.add_argument(
        "--adhoc",
        action="store_const",
        const="adhoc",
        dest="run_type",
        help="Ad-hoc run",
    )
    parser.add_argument(
        "--profile",
        choices=VALID_PROFILES,
        default="digest",
        help=(
            "Pipeline profile: 'digest' (default), 'monitor' (brand monitoring), "
            "'stack' (AI/dev intelligence), or 'topic' (ad-hoc topical brief — requires --query)"
        ),
    )
    parser.add_argument(
        "--query",
        type=str,
        default=None,
        help="Free-text topic query (REQUIRED with --profile topic)",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=24,
        help="Time window in hours for --profile topic (1–168, default 24)",
    )
    parser.add_argument(
        "--print",
        action="store_true",
        dest="print_only",
        help="Print rendered HTML to stdout instead of emailing (topic profile)",
    )
    parser.set_defaults(run_type="scheduled")

    args = parser.parse_args()

    # Validation: --query and --profile topic are mutually required.
    # These errors must be raised BEFORE lock acquisition so they exit cleanly.
    if args.profile == "topic" and not args.query:
        parser.error("--profile topic requires --query 'your topic'")
    if args.query is not None and args.profile != "topic":
        parser.error("--query is only valid with --profile topic")
    if args.profile == "topic" and not (1 <= args.hours <= 168):
        parser.error("--hours must be between 1 and 168 (1 week max)")

    # Bound the policy loop to this unit's budget BEFORE any LLM call. Ahead of the
    # lock, so a refusal exits without having taken one.
    try:
        install_llm_deadline(args.profile)
    except RuntimeError as e:
        logger.error(str(e))
        sys.exit(1)

    # Use profile-specific lock to allow digest and monitor to run concurrently
    lock_path = _PROJECT_ROOT / "data" / f"pipeline-{args.profile}.lock"

    # Acquire lock
    if not acquire_lock(str(lock_path)):
        logger.error(f"Failed to acquire lock for {args.profile} - another instance running?")
        sys.exit(1)

    try:
        # Run pipeline
        delivered = asyncio.run(
            run_pipeline(
                run_type=args.run_type,
                profile=args.profile,
                query=args.query,
                hours=args.hours,
                print_only=args.print_only,
            )
        )
        if not delivered:
            # A verdict, not a crash: the alert email is already out and the run is
            # recorded, so no traceback. But exit non-zero, so systemd marks the unit
            # failed and hc-fail@ pings Healthchecks instead of hc-success@.
            logger.error(f"{args.profile} run degraded: no synthesized digest delivered")
            sys.exit(1)
    except Exception as e:
        logger.error(f"Pipeline failed with exception: {e}", exc_info=True)
        sys.exit(1)
    finally:
        # Always release lock
        release_lock(str(lock_path))


if __name__ == "__main__":
    main()
