"""Ticker tagger: rules first, optional Haiku fallback.

The rules layer matches:
  - Cashtags ($AAPL, $MSFT) — high confidence
  - Company names from a curated dict (apple -> AAPL) — word-boundary match

The Haiku fallback (separate function) is invoked only for articles in
market-adjacent categories where the rules layer found nothing — to keep
cost low while improving recall on names not in the dictionary.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from news import llm_backend
from news.auth import refresh_auth
from news.config import vertex_cli_model_and_env
from news.llm_policy import running_on_linux

logger = logging.getLogger(__name__)

CASHTAG_RE = re.compile(r"\$([A-Z][A-Z0-9.\-]{0,5})\b")


@lru_cache(maxsize=1)
def load_ticker_dict() -> dict[str, str]:
    """Load name -> ticker mapping from config/tickers.yaml."""
    path = Path(__file__).parent.parent / "config" / "tickers.yaml"
    if not path.exists():
        return {}
    with path.open() as f:
        return yaml.safe_load(f).get("tickers", {})


@lru_cache(maxsize=4)
def _compile_dict_patterns(dict_id: int, dict_keys_tuple: tuple) -> tuple:
    """Compile two regex alternations: short keys (≤3 chars) and long keys (≥4 chars).

    Sorted longest-first so longer alternatives win in regex matching.
    Returns (short_pattern, long_pattern). Either can be None if no keys in that bucket.

    The dict_id arg is just for cache-key uniqueness; the actual regex is built from keys_tuple.
    """
    short_keys = sorted([k for k in dict_keys_tuple if len(k) <= 3], key=len, reverse=True)
    long_keys = sorted([k for k in dict_keys_tuple if len(k) > 3], key=len, reverse=True)

    short_pattern = None
    if short_keys:
        # Short keys must match in original text in UPPERCASE form
        short_alt = "|".join(re.escape(k.upper()) for k in short_keys)
        short_pattern = re.compile(r"\b(" + short_alt + r")\b")

    long_pattern = None
    if long_keys:
        # Long keys: case-insensitive search; capitalization check happens after match
        long_alt = "|".join(re.escape(k) for k in long_keys)
        long_pattern = re.compile(r"\b(" + long_alt + r")\b", re.IGNORECASE)

    return (short_pattern, long_pattern)


def _extract_cashtags(text: str) -> set[str]:
    """Extract cashtag ($TICKER) mentions from text."""
    return {m.group(1).upper() for m in CASHTAG_RE.finditer(text)}


def _extract_short_keys(text: str, pattern, ticker_dict: dict[str, str]) -> set[str]:
    """Extract tickers from short keys (ALL-CAPS required)."""
    found = set()
    if pattern:
        for m in pattern.finditer(text):
            ticker = ticker_dict.get(m.group(1).lower())
            if ticker:
                found.add(ticker)
    return found


def _extract_long_keys(text: str, pattern, ticker_dict: dict[str, str]) -> set[str]:
    """Extract tickers from long keys (capitalized first letter required)."""
    found = set()
    if pattern:
        for m in pattern.finditer(text):
            if text[m.start()].isupper():
                ticker = ticker_dict.get(m.group(1).lower())
                if ticker:
                    found.add(ticker)
    return found


def extract_tickers_rules(text: str, ticker_dict: dict[str, str]) -> list[str]:
    """Return sorted unique uppercase tickers found in text via rules.

    Optimized: uses TWO pre-compiled alternation regexes (short + long keys)
    for O(text) match time instead of O(text × keys).

    Cashtags ($AAPL) — always captured.
    Long names (≥4 chars): case-insensitive match, requires capital first letter in original.
    Short names (≤3 chars): require ALL-CAPS match (proper-noun heuristic for ticker mentions).
    """
    found = _extract_cashtags(text)

    if not ticker_dict:
        return sorted(found)

    short_pat, long_pat = _compile_dict_patterns(id(ticker_dict), tuple(ticker_dict.keys()))

    found.update(_extract_short_keys(text, short_pat, ticker_dict))
    found.update(_extract_long_keys(text, long_pat, ticker_dict))

    return sorted(found)


# One re-auth attempt per process. A per-article budget would call the login
# script once per article during an outage — same problem as the five nested
# retry loops that Task 3 removed. Resettable for tests.
_reauth_attempted = False


def _reset_reauth_latch() -> None:
    """Reset the per-process reauth latch. For tests only."""
    global _reauth_attempted
    _reauth_attempted = False


# Circuit breaker: after _LLM_SHUTOFF_THRESHOLD consecutive CLI invocation failures,
# LLM tagging is disabled for the rest of the run. Remaining articles pass through
# with rules-based tags only, so the unit reaches synthesis and its alert email.
#
# N=3 rationale: 3 x 30s timeout = 90s maximum budget burned before the shutoff
# engages. On the smallest unit (600s), 90s leaves 510s for synthesis — comfortably
# inside budget. Three consecutive failures are very unlikely to be random one-offs
# (p^3 << p for any realistic per-article failure rate), keeping false positives low.
# Mirrors the existing one-shot reauth latch pattern. State resets per run (this is a
# module global in a single-run process). Resettable for tests.
_LLM_SHUTOFF_THRESHOLD = 3
_llm_consecutive_failures: int = 0
_llm_shutoff: bool = False


def _reset_llm_shutoff() -> None:
    """Reset the per-process LLM shutoff state. For tests only."""
    global _llm_consecutive_failures, _llm_shutoff
    _llm_consecutive_failures = 0
    _llm_shutoff = False


def _count_llm_failure() -> list[str]:
    """Count one LLM give-up toward the shutoff. Returns the empty tag list to hand back."""
    global _llm_consecutive_failures, _llm_shutoff
    _llm_consecutive_failures += 1
    if _llm_consecutive_failures >= _LLM_SHUTOFF_THRESHOLD:
        _llm_shutoff = True
        logger.error(
            "tagger: %d consecutive LLM failures, disabling LLM tagging for "
            "this run. Remaining market-adjacent articles will be tagged by "
            "rules only. Check for an auth outage or CLI issue.",
            _llm_consecutive_failures,
        )
    return []


def _failure_detail(proc: subprocess.CompletedProcess, envelope: Any) -> str:
    """What to log for a non-zero exit: stderr, else the envelope's result, else stdout.

    With ``--output-format json`` a Vertex error (a 429, a credential failure) arrives
    as an ``is_error`` envelope on STDOUT with stderr empty, which is why this path
    used to log ``stderr: (none)`` and nothing else.
    """
    stderr = (proc.stderr or "").strip()
    if stderr:
        return stderr[:300]
    if isinstance(envelope, dict) and envelope.get("result"):
        return str(envelope["result"]).strip()[:300]
    return (proc.stdout or "").strip()[:300] or "(no output on stderr or stdout)"


def _invoke_once(
    cmd: list[str], prompt: str, timeout: int, env: dict[str, str] | None = None
) -> dict[str, Any] | None:
    """Run the claude CLI once. Returns the parsed JSON envelope, or None on failure.

    Every None return logs at ERROR, and the four causes are distinguishable in the
    log. A blanket ``except Exception: return None`` used to collapse them, which
    mattered most for TimeoutExpired: spec §15 measured the CLI taking 200.6 s to
    report ``invalid_grant``, because it retries the credential refresh internally.
    At this module's 30 s default the subprocess therefore times out long before the
    auth envelope arrives, so a credential outage reached the caller as a silent []
    and never touched the auth branch below. The timeout IS the observable shape of
    that outage here, and it is the record an operator has to be able to find.

    A timeout is deliberately NOT inferred to be an auth error. A slow model raises
    the identical exception, and acting on the guess would spend the one-shot re-auth
    budget on a hunch.

    A non-zero exit returns None, except when its stdout is a credential-error
    envelope: that one is returned so the caller's auth branch can see it, which it
    never could while this path threw stdout away.
    """
    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        logger.error(
            "tagger: claude CLI timed out after %ss — article tagged empty. "
            "Repeated across articles this is the signature of a credential outage, "
            "which the CLI takes ~200s to report.",
            timeout,
        )
        return None
    except Exception as exc:  # noqa: BLE001 - log and degrade, never raise
        logger.error("tagger: could not invoke claude CLI (%s) — article tagged empty", exc)
        return None
    if proc.returncode != 0:
        try:
            envelope = json.loads(proc.stdout or "")
        except (json.JSONDecodeError, ValueError):
            envelope = None
        detail = _failure_detail(proc, envelope)
        if isinstance(envelope, dict) and _is_auth_error(envelope):
            logger.error(
                "tagger: claude CLI exited %s with a credential error: %s",
                proc.returncode,
                detail,
            )
            return envelope
        logger.error(
            "tagger: claude CLI exited %s — article tagged empty. %s",
            proc.returncode,
            detail,
        )
        return None
    raw = (proc.stdout or "").strip()
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        logger.error(
            "tagger: claude CLI output was not JSON (%r) — article tagged empty", raw[:200]
        )
        return None


def _tickers_from_envelope(envelope: dict[str, Any] | None) -> list[str]:
    """Extract tickers from a parsed envelope. Returns [] on any failure."""
    if envelope is None or envelope.get("is_error"):
        return []
    result = str(envelope.get("result", "")).strip()
    # Be lenient: strip markdown fences if the model wraps the JSON
    if result.startswith("```"):
        result = result.strip("`").lstrip("json").strip()
    try:
        data = json.loads(result)
    except (json.JSONDecodeError, ValueError):
        return []
    tickers = data.get("tickers", [])
    if not isinstance(tickers, list):
        return []
    return sorted({t.upper() for t in tickers if isinstance(t, str)})


_AUTH_ERROR_MARKERS = ("invalid_rapt", "invalid_grant", "reauth", "unauthenticated")


def _is_auth_error(env: dict[str, Any] | None) -> bool:
    """True if the envelope is an error AND looks like a gcloud auth-class failure."""
    if not env or not env.get("is_error"):
        return False
    result = str(env.get("result", "")).lower()
    return any(marker in result for marker in _AUTH_ERROR_MARKERS)


_TAGGER_PROMPT = """Extract stock tickers explicitly mentioned in this news article.

Rules:
- Return ONLY tickers for publicly-traded companies that the article is actually about (subject of the story, not passing mentions).
- Use canonical NYSE/NASDAQ ticker format (e.g. AAPL, MSFT, GOOG, BRK.B).
- For non-US listings, use the company's home-exchange ticker symbol (e.g. OPAP on the Athens exchange), even when the article names only the company. Leave it out if you are not sure of the symbol.
- If the article mentions no specific company, return an empty list.

Output STRICT JSON only, no prose:
{"tickers": ["AAPL", "MSFT"]}

Article:
"""


def extract_tickers_llm(
    text: str,
    model: str = "sonnet",
    max_chars: int = 4000,
    timeout: int = 30,
) -> list[str]:
    """Call the local `claude` CLI to extract tickers. Returns sorted unique uppercase list.

    Runs on Vertex, or on an API key when NEWS_LLM_BACKEND=api (see news/llm_backend.py).
    Returns [] on any error. On a credential failure, attempts one re-auth on macOS (using the
    module-level one-shot latch) before giving up. On Linux, the wait for the Mac's token push
    would exceed TimeoutStartSec (600 s) and trigger SIGKILL, so re-auth is skipped and the
    article is tagged empty. Every give-up path logs at ERROR so the run is not silent.

    ``timeout`` stays at 30 s, and that is a ruling rather than a leftover. Spec §15
    measured the CLI taking 200.6 s to report ``invalid_grant``, so at 30 s the auth
    branch below is unreachable for the failure that actually occurs: the subprocess
    times out first. Raising the timeout past ~210 s would make it reachable, and is
    still wrong. All five news pipelines run only on the VPS, where that branch does
    nothing but log — ``running_on_linux()`` fast-fails without re-authing — while the
    cost is paid per article on every host. This function is called once per
    market-adjacent article with no rules hit, measured at 10-81 per day and routinely
    ~20 in a single digest run, so an outage would grow from ~600 s of timeouts to
    ~4000 s, which SIGTERMs even the 2400 s digest before its alert email. Task 6's
    mandate was to stop degrading silently; ``_invoke_once``'s ERROR log delivers that
    for a seventh of the wall clock. Re-auth on a credential outage remains synthesis's
    job, where the policy loop and the per-slot alert live.

    After _LLM_SHUTOFF_THRESHOLD consecutive give-ups (a None from _invoke_once, or a
    credential error it could not recover from), LLM tagging is disabled for the rest
    of the run via _llm_shutoff. Remaining articles pass through with rules-based tags
    so the unit reaches synthesis.

    The call is ``--bare`` and the tier alias is resolved to an exact model id with its
    region pinned. Without ``--bare`` every per-article call cold-started a full Claude
    Code (plugins, hooks and the host's MCP servers), which made tagging most of a
    digest run's wall clock. Without the resolution, "sonnet" meant whatever the host's
    alias mapping happened to say, in whichever region the parent process carried.
    """
    global _reauth_attempted, _llm_consecutive_failures

    # Circuit breaker: skip LLM tagging entirely when too many consecutive failures
    # have occurred. Rules-based tags still apply; only the LLM pass is bypassed.
    if _llm_shutoff:
        return []

    prompt = _TAGGER_PROMPT + text[:max_chars]
    resolved_model, run_env = vertex_cli_model_and_env(model)
    if llm_backend.on_api():
        resolved_model = llm_backend.tagger_model(resolved_model)
    # --tools "": article text must not be able to drive Read or Bash.
    cmd = [
        "claude",
        "--bare",
        "--model",
        resolved_model,
        "--print",
        "--output-format",
        "json",
        "--tools",
        "",
    ]

    envelope = _invoke_once(cmd, prompt, timeout, run_env)

    if not _is_auth_error(envelope):
        if envelope is None:
            # CLI invocation failed (timeout, process error, non-zero exit, non-JSON).
            # Count this as a consecutive failure and engage the shutoff if the threshold
            # is reached. On the VPS an auth outage always surfaces as a timeout here
            # (the CLI takes ~200s to surface invalid_grant; the 30s limit fires first).
            return _count_llm_failure()
        # CLI responded normally; reset the consecutive-failure counter.
        _llm_consecutive_failures = 0
        return _tickers_from_envelope(envelope)

    # Auth failure path — mirrors check_gcloud_auth's Linux guard and refresh delegation.
    # Every give-up below counts toward the shutoff. A credential envelope that arrives
    # with a non-zero exit used to be a plain None failure, and reaching this branch
    # instead must not stop it tripping the breaker.
    if running_on_linux():
        # No remedy on the VPS: waiting for the Mac's 15-minute token push can exceed
        # TimeoutStartSec (600 s) and SIGKILL the service.
        logger.error(
            "tagger: credential error on Linux — no re-auth possible, article tagged empty"
        )
        return _count_llm_failure()

    if _reauth_attempted:
        logger.error("tagger: credential error; re-auth budget exhausted — article tagged empty")
        return _count_llm_failure()

    # The latch is burned BEFORE the call, so a SKIPPED re-auth spends it too. That
    # is deliberate, not an oversight: refresh_auth() in news/auth.py collapses SKIPPED
    # into False, and each of the three SKIPPED causes is fine with a spent
    # latch. Cooldown — every later attempt in this process hits the same cooldown, so
    # the latch correctly prevents futile calls. Credentials already valid, or another
    # process mid-auth — the next article's call simply succeeds and never reaches this
    # path, so the latch is irrelevant. Telling the cases apart would mean calling
    # llm_policy.reauth() directly and reading the enum, which breaks the refresh_auth()
    # abstraction that exists to hide exactly that. Do not "fix" this.
    _reauth_attempted = True
    if not refresh_auth():
        logger.error("tagger: re-auth failed — article tagged empty")
        return _count_llm_failure()

    envelope = _invoke_once(cmd, prompt, timeout, run_env)
    if _is_auth_error(envelope):
        logger.error("tagger: credential error persists after re-auth — article tagged empty")
        return _count_llm_failure()

    # Re-auth succeeded and the CLI worked — clear the consecutive-failure counter so
    # the next auth outage starts from zero rather than inheriting the pre-reauth count.
    _llm_consecutive_failures = 0
    return _tickers_from_envelope(envelope)


DEFAULT_LLM_FALLBACK_CATEGORIES = {"business", "banking", "trading", "market"}


def tag_article(
    article,
    llm_fallback_categories: set[str] | None = None,
) -> None:
    """Populate article.tickers in place.

    1. Run rules tagger over title + content.
    2. If empty AND article belongs to a market-adjacent category, try LLM.
    """
    text = (article.title or "") + " " + (article.content or "")
    rules_hits = extract_tickers_rules(text, load_ticker_dict())
    if rules_hits:
        article.tickers = rules_hits
        return

    fallback = llm_fallback_categories or DEFAULT_LLM_FALLBACK_CATEGORIES
    if any(c in fallback for c in (article.categories or [])):
        article.tickers = extract_tickers_llm(text)
    else:
        article.tickers = []
