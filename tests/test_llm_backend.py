"""NEWS_LLM_BACKEND chooses which service answers the model calls.

Unset, or anything but "api", every call goes to Vertex exactly as before. Set to
"api", the same ``claude --bare`` calls go to the Anthropic API on a key read from a
file. The Vertex variables a host exports must then not reach the child process at
all: with CLAUDE_CODE_USE_VERTEX set the CLI talks to Vertex whatever key it holds.
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from main import _preflight_auth_ok
from news.config import vertex_cli_model_and_env
from news.llm_backend import api_env, api_key, backend
from news.synthesizer import invoke_claude

KEY = "test-key-not-a-real-one"

HOST_VERTEX_ENV = {
    "CLAUDE_CODE_USE_VERTEX": "1",
    "ANTHROPIC_VERTEX_PROJECT_ID": "some-project",
    "CLOUD_ML_REGION": "eu",
    "VERTEX_REGION_CLAUDE_4_6_SONNET": "europe-west1",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-sonnet-5-5",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-sonnet-5-5",
    "CLAUDE_CODE_SUBAGENT_MODEL": "claude-sonnet-5-5",
    "ANTHROPIC_BASE_URL": "https://example.invalid",
    "ANTHROPIC_AUTH_TOKEN": "a-token",
    "CLAUDE_CODE_OAUTH_TOKEN": "another-token",
    "VERTEX_MODEL_HEAVY": "claude-sonnet-5-5",
    "VERTEX_REGION_HEAVY": "eu",
    "VERTEX_MODEL_LIGHT": "claude-sonnet-5-5",
    "VERTEX_REGION_LIGHT": "eu",
}

MUST_NOT_REACH_THE_CHILD = (
    "CLAUDE_CODE_USE_VERTEX",
    "ANTHROPIC_VERTEX_PROJECT_ID",
    "CLOUD_ML_REGION",
    "VERTEX_REGION_CLAUDE_4_6_SONNET",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
)


def _envelope() -> str:
    return '{"type":"result","is_error":false,"result":"ok","stop_reason":"end_turn"}'


@pytest.fixture
def host(monkeypatch, tmp_path):
    """A host that exports the Vertex variables, with a key file and no key in env."""
    for name, value in HOST_VERTEX_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("NEWS_LLM_BACKEND", raising=False)
    key_file = tmp_path / "api-key"
    key_file.write_text(KEY + "\n")
    monkeypatch.setenv("NEWS_API_KEY_FILE", str(key_file))
    return SimpleNamespace(key_file=key_file)


# ---- which backend -----------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "vertex", "Vertex", "anthropic", "1", "nonsense"])
def test_everything_but_api_is_vertex(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("NEWS_LLM_BACKEND", raising=False)
    else:
        monkeypatch.setenv("NEWS_LLM_BACKEND", value)
    assert backend() == "vertex"


@pytest.mark.parametrize("value", ["api", "API", " Api "])
def test_api_is_read_whatever_its_case_or_spacing(monkeypatch, value):
    monkeypatch.setenv("NEWS_LLM_BACKEND", value)
    assert backend() == "api"


# ---- the key -----------------------------------------------------------------------


def test_the_key_comes_from_the_file(host):
    assert api_key() == KEY


def test_a_key_in_the_environment_wins_over_the_file(host, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
    assert api_key() == "from-env"


@pytest.mark.parametrize("content", ["", "\n", "   \n"])
def test_an_empty_key_file_is_no_key(host, content):
    host.key_file.write_text(content)
    assert api_key() is None


def test_a_missing_key_file_is_no_key(host):
    host.key_file.unlink()
    assert api_key() is None


def test_a_blank_key_in_the_environment_does_not_hide_the_file(host, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "  ")
    assert api_key() == KEY


# ---- the child environment ---------------------------------------------------------


def test_the_api_environment_carries_the_key_and_no_vertex_routing(host):
    env = api_env()

    assert env["ANTHROPIC_API_KEY"] == KEY
    for name in MUST_NOT_REACH_THE_CHILD:
        assert name not in env, name


def test_the_api_environment_keeps_everything_else(host, monkeypatch):
    monkeypatch.setenv("PATH", "/somewhere/bin")
    monkeypatch.setenv("PTS_LLM_DEADLINE", "1700000000")

    env = api_env()

    assert env["PATH"] == "/somewhere/bin"
    assert env["PTS_LLM_DEADLINE"] == "1700000000"


def test_the_api_environment_never_changes_this_process(host):
    api_env()

    import os

    assert os.environ["CLAUDE_CODE_USE_VERTEX"] == "1"
    assert "ANTHROPIC_API_KEY" not in os.environ


def test_without_a_key_the_api_environment_holds_none(host):
    host.key_file.unlink()

    env = api_env()

    assert "ANTHROPIC_API_KEY" not in env
    assert "CLAUDE_CODE_USE_VERTEX" not in env


# ---- the standalone callers (tagger, changelog digest, video harvest) --------------


def test_vertex_stays_as_it_was_when_the_switch_is_unset(host):
    model, env = vertex_cli_model_and_env("sonnet")

    assert model == "claude-sonnet-5-5"
    assert env["CLOUD_ML_REGION"] == "eu"
    assert env["CLAUDE_CODE_USE_VERTEX"] == "1"
    assert "ANTHROPIC_API_KEY" not in env


@pytest.mark.parametrize("tier", ["sonnet", "opus"])
def test_on_api_a_tier_keeps_its_model_and_loses_vertex(host, monkeypatch, tier):
    monkeypatch.setenv("NEWS_LLM_BACKEND", "api")

    model, env = vertex_cli_model_and_env(tier)

    assert model == "claude-sonnet-5-5"
    assert env["ANTHROPIC_API_KEY"] == KEY
    for name in MUST_NOT_REACH_THE_CHILD:
        assert name not in env, name


def test_on_api_the_light_tier_keeps_its_pinned_effort(host, monkeypatch):
    monkeypatch.setenv("NEWS_LLM_BACKEND", "api")

    _, env = vertex_cli_model_and_env("sonnet")

    assert env["CLAUDE_CODE_EFFORT_LEVEL"] == "medium"


@pytest.mark.parametrize(
    ("tier", "name"), [("sonnet", "NEWS_API_MODEL_LIGHT"), ("opus", "NEWS_API_MODEL_HEAVY")]
)
def test_on_api_a_tier_can_name_its_own_model(host, monkeypatch, tier, name):
    monkeypatch.setenv("NEWS_LLM_BACKEND", "api")
    monkeypatch.setenv(name, "claude-haiku-5-5")

    model, _ = vertex_cli_model_and_env(tier)

    assert model == "claude-haiku-5-5"


def test_the_api_model_names_are_ignored_on_vertex(host, monkeypatch):
    monkeypatch.setenv("NEWS_API_MODEL_LIGHT", "claude-haiku-5-5")

    model, _ = vertex_cli_model_and_env("sonnet")

    assert model == "claude-sonnet-5-5"


def test_on_api_an_unknown_tier_still_loses_vertex(host, monkeypatch):
    monkeypatch.setenv("NEWS_LLM_BACKEND", "api")

    model, env = vertex_cli_model_and_env("something-new")

    assert model == "something-new"
    assert env["ANTHROPIC_API_KEY"] == KEY
    assert "CLAUDE_CODE_USE_VERTEX" not in env


# ---- synthesis ---------------------------------------------------------------------


@patch("news.synthesizer.subprocess.run")
def test_synthesis_on_api_runs_the_same_model_without_vertex(mock_run, host, monkeypatch):
    monkeypatch.setenv("NEWS_LLM_BACKEND", "api")
    mock_run.return_value = Mock(stdout=_envelope(), returncode=0)

    assert invoke_claude("p", claude_args=["--model", "opus"]) == "ok"

    cmd = mock_run.call_args[0][0]
    run_env = mock_run.call_args[1]["env"]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5-5"
    assert "--bare" in cmd
    assert cmd[cmd.index("--tools") + 1] == ""
    assert run_env["ANTHROPIC_API_KEY"] == KEY
    for name in MUST_NOT_REACH_THE_CHILD:
        assert name not in run_env, name


@patch("news.synthesizer.subprocess.run")
def test_synthesis_on_api_honours_the_api_model_name(mock_run, host, monkeypatch):
    monkeypatch.setenv("NEWS_LLM_BACKEND", "api")
    monkeypatch.setenv("NEWS_API_MODEL_HEAVY", "claude-opus-5-5")
    mock_run.return_value = Mock(stdout=_envelope(), returncode=0)

    invoke_claude("p", claude_args=["--model", "opus"])

    cmd = mock_run.call_args[0][0]
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5-5"


@patch("news.synthesizer.subprocess.run")
def test_synthesis_on_vertex_is_untouched_by_a_key_file(mock_run, host):
    mock_run.return_value = Mock(stdout=_envelope(), returncode=0)

    invoke_claude("p", claude_args=["--model", "opus"])

    run_env = mock_run.call_args[1]["env"]
    assert run_env["CLAUDE_CODE_USE_VERTEX"] == "1"
    assert run_env["CLOUD_ML_REGION"] == "eu"
    assert "ANTHROPIC_API_KEY" not in run_env


@patch("news.synthesizer.time.sleep")
@patch("news.synthesizer.subprocess.run")
def test_synthesis_on_api_never_moves_to_the_vertex_fallback_tier(
    mock_run, _sleep, host, monkeypatch
):
    """The fallback tier is a Vertex model and region. On the API it means nothing."""
    monkeypatch.setenv("NEWS_LLM_BACKEND", "api")
    monkeypatch.setenv("VERTEX_MODEL_FALLBACK", "claude-opus-4-6[1m]")
    monkeypatch.setenv("VERTEX_REGION_FALLBACK", "europe-west1")
    error = '{"type":"result","is_error":true,"result":"API Error: 500","stop_reason":null}'
    mock_run.return_value = Mock(stdout=error, returncode=1)

    assert invoke_claude("p", claude_args=["--model", "opus"]) is None

    assert mock_run.call_count >= 2
    for call in mock_run.call_args_list:
        cmd = call[0][0]
        assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5-5"
        assert "CLOUD_ML_REGION" not in call[1]["env"]


@patch("news.synthesizer.trace")
@patch("news.synthesizer.subprocess.run")
def test_the_trace_names_the_backend(mock_run, mock_trace, host, monkeypatch):
    monkeypatch.setenv("NEWS_LLM_BACKEND", "api")
    mock_run.return_value = Mock(stdout=_envelope(), returncode=0)

    invoke_claude("p", claude_args=["--model", "opus"], job="stack")

    assert mock_trace.call_args[1]["region"] == "anthropic-api"
    assert mock_trace.call_args[1]["model"] == "claude-sonnet-5-5"


# ---- the pre-flight ----------------------------------------------------------------


def test_on_api_the_pre_flight_never_asks_gcloud(host, monkeypatch):
    monkeypatch.setenv("NEWS_LLM_BACKEND", "api")
    asked = []
    monkeypatch.setattr("main.check_gcloud_auth", lambda **kwargs: asked.append(kwargs) or False)

    assert _preflight_auth_ok({"timeout": 300}) is True
    assert asked == []


def test_on_api_the_pre_flight_fails_without_a_key(host, monkeypatch):
    monkeypatch.setenv("NEWS_LLM_BACKEND", "api")
    host.key_file.unlink()
    monkeypatch.setattr("main.check_gcloud_auth", lambda **kwargs: True)

    assert _preflight_auth_ok({"timeout": 300}) is False


def test_on_vertex_the_pre_flight_still_asks_gcloud(host, monkeypatch):
    asked = []
    monkeypatch.setattr("main.check_gcloud_auth", lambda **kwargs: asked.append(kwargs) or True)

    assert _preflight_auth_ok({"timeout": 300}) is True
    assert len(asked) == 1


# ---- cheaper calls on a metered key ------------------------------------------------


def test_the_api_environment_turns_prompt_caching_off(host):
    """Every call here is one prompt, asked once. Measured on the tagger, the CLI wrote
    the whole prompt to the cache and read none of it back, and a cache write is billed
    above plain input."""
    assert api_env()["DISABLE_PROMPT_CACHING"] == "1"


def test_a_caller_can_keep_prompt_caching(host, monkeypatch):
    monkeypatch.setenv("DISABLE_PROMPT_CACHING", "0")
    assert api_env()["DISABLE_PROMPT_CACHING"] == "0"


def test_vertex_calls_keep_their_caching(host):
    _, env = vertex_cli_model_and_env("sonnet")
    assert "DISABLE_PROMPT_CACHING" not in env


@patch("news.tagger.subprocess.run")
def test_on_api_the_tagger_can_run_its_own_model(mock_run, host, monkeypatch):
    """The tagger is most of the calls and the smallest job, so it can name a smaller
    model without moving the summaries that share its tier."""
    from news import tagger

    monkeypatch.setenv("NEWS_LLM_BACKEND", "api")
    monkeypatch.setenv("NEWS_API_MODEL_TAGGER", "claude-haiku-5-5")
    monkeypatch.setattr(tagger, "_llm_shutoff", False)
    mock_run.return_value = Mock(stdout=_envelope(), returncode=0)

    tagger.extract_tickers_llm("some text")

    cmd = mock_run.call_args[0][0]
    assert cmd[cmd.index("--model") + 1] == "claude-haiku-5-5"
    assert vertex_cli_model_and_env("sonnet")[0] == "claude-sonnet-5-5"


@patch("news.tagger.subprocess.run")
def test_the_tagger_model_name_is_ignored_on_vertex(mock_run, host, monkeypatch):
    from news import tagger

    monkeypatch.setenv("NEWS_API_MODEL_TAGGER", "claude-haiku-5-5")
    monkeypatch.setattr(tagger, "_llm_shutoff", False)
    mock_run.return_value = Mock(stdout=_envelope(), returncode=0)

    tagger.extract_tickers_llm("some text")

    cmd = mock_run.call_args[0][0]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5-5"
