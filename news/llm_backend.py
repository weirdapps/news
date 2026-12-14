"""Which service answers the model calls: Vertex (the default) or the Anthropic API.

``NEWS_LLM_BACKEND=api`` moves every ``claude --bare`` call onto an API key. Unset, or
any other value, leaves the calls on Vertex exactly as they were.

The switch has to rebuild the child's environment, not add to it. A host set up for
Vertex exports CLAUDE_CODE_USE_VERTEX, and while that variable is present the CLI
talks to Vertex whatever key it also holds. So on the API backend the Vertex routing
is taken out and the key is put in, for the child process only.

The key is read from a file at call time (``NEWS_API_KEY_FILE``, default
``~/.config/anthropic/api-key``), so it never has to sit in a unit file, a shell
profile or a log. A key already in ANTHROPIC_API_KEY wins over the file.
"""

import os
from collections.abc import Mapping
from pathlib import Path

BACKEND_ENV = "NEWS_LLM_BACKEND"
KEY_FILE_ENV = "NEWS_API_KEY_FILE"
DEFAULT_KEY_FILE = "~/.config/anthropic/api-key"
TAGGER_MODEL_ENV = "NEWS_API_MODEL_TAGGER"

# What the trace records as the region of an API call, so one usage file can be split
# by backend.
API_REGION_LABEL = "anthropic-api"

# Variables that send the CLI somewhere other than the Anthropic API with the key
# below, or that pin a model alias to an id chosen for another service.
_ROUTING_VARS = frozenset(
    {
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_FOUNDRY",
        "ANTHROPIC_VERTEX_PROJECT_ID",
        "ANTHROPIC_VERTEX_BASE_URL",
        "CLOUD_ML_REGION",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_SMALL_FAST_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "CLAUDE_CODE_SUBAGENT_MODEL",
    }
)
_ROUTING_PREFIXES = ("VERTEX_REGION_CLAUDE_",)

# Per tier: the variable that names its model on the API. Unset, the tier keeps the
# model id it resolves to on Vertex, so the switch changes the service and nothing else.
_API_MODEL_VARS = {"opus": "NEWS_API_MODEL_HEAVY", "sonnet": "NEWS_API_MODEL_LIGHT"}


def backend(env: Mapping[str, str] | None = None) -> str:
    """Return "api" when the switch says so, and "vertex" for everything else."""
    env = os.environ if env is None else env
    return "api" if env.get(BACKEND_ENV, "").strip().lower() == "api" else "vertex"


def on_api(env: Mapping[str, str] | None = None) -> bool:
    return backend(env) == "api"


def api_key(env: Mapping[str, str] | None = None) -> str | None:
    """The API key, from the environment or the key file. None when there is none."""
    env = os.environ if env is None else env
    from_env = env.get("ANTHROPIC_API_KEY", "").strip()
    if from_env:
        return from_env
    path = Path(env.get(KEY_FILE_ENV, "").strip() or DEFAULT_KEY_FILE).expanduser()
    try:
        from_file = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return from_file or None


def api_model(tier: str, vertex_model: str, env: Mapping[str, str] | None = None) -> str:
    """The model a tier runs on the API: its own override, else its Vertex model id."""
    env = os.environ if env is None else env
    name = _API_MODEL_VARS.get(tier.lower())
    override = env.get(name, "").strip() if name else ""
    return override or vertex_model


def tagger_model(resolved: str, env: Mapping[str, str] | None = None) -> str:
    """The tagger's model on the API: NEWS_API_MODEL_TAGGER, else what its tier gave.

    The tagger is most of the calls and the smallest job, so it can run a smaller
    model without moving the summaries that share its tier.
    """
    env = os.environ if env is None else env
    return env.get(TAGGER_MODEL_ENV, "").strip() or resolved


def api_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """A child environment for the API: the base without its routing, plus the key.

    Returns a new mapping and never touches ``os.environ``. With no key to be found the
    result simply holds none, and the call fails as an authentication error; the
    pre-flight is where a missing key is reported.
    """
    base = os.environ if base is None else base
    env = {
        name: value
        for name, value in base.items()
        if name not in _ROUTING_VARS and not name.startswith(_ROUTING_PREFIXES)
    }
    key = api_key(base)
    if key:
        env["ANTHROPIC_API_KEY"] = key
    else:
        env.pop("ANTHROPIC_API_KEY", None)
    # Every call here is one prompt asked once. Measured on the tagger, the CLI wrote
    # the whole prompt to the cache and read none of it back, and a cache write is
    # billed above plain input. A caller that wants caching sets the variable itself.
    env.setdefault("DISABLE_PROMPT_CACHING", "1")
    return env
