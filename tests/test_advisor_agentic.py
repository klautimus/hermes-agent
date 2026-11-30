"""Tests for the agentic advisor path in tools/advisor.py.

Covers the guard rails and failure semantics around the AIAgent fork. No network and no
model calls: ``_run_advisor_agent`` and ``_consult_stateless`` are substituted, so what is
tested is the control flow the executor depends on.
"""

from __future__ import annotations

import json
import time

import pytest

from tools import advisor as adv


@pytest.fixture(autouse=True)
def clean_guards():
    """Each test starts with no in-flight advisor run and a known config."""
    adv._IN_FLIGHT = None
    yield
    adv._IN_FLIGHT = None


@pytest.fixture
def cfg(monkeypatch):
    monkeypatch.setattr(adv, "_get_advisor_config", lambda: {
        "provider": "gemini", "model": "gemini-4-neon", "visible_advice": True,
    })


def _ok_agent(monkeypatch, tools=("read_file", "search_files"), text="answer"):
    def fake(question, context, cfg):
        return text, {
            "tools_used": list(tools), "tool_call_count": len(tools), "iterations": 2,
            "usage": {"api_calls": 3, "input_tokens": 100, "output_tokens": 50,
                      "provider": "gemini", "model": "gemini-4-neon"},
            "provider": "gemini", "model": "gemini-4-neon", "api_calls": 3,
        }
    monkeypatch.setattr(adv, "_run_advisor_agent", fake)


def test_success_is_agentic_and_reports_tools(cfg, monkeypatch):
    _ok_agent(monkeypatch)

    payload = json.loads(adv.consult_advisor("decide X"))

    assert payload["success"] is True
    assert payload["agentic"] is True
    assert payload["tools_used"] == ["read_file", "search_files"]
    assert payload["provider"] == "gemini" and payload["model"] == "gemini-4-neon"
    assert "[advisor agent] 2 tool call(s) across 2 API call(s)" in payload["advisor_response"]


def test_transport_failure_is_a_failure_not_advice(cfg, monkeypatch):
    """A run with no successful API call must not be returned as strategy."""
    def boom(question, context, cfg):
        raise RuntimeError("advisor agent made no successful API call (provider=deepseek, model=)")

    monkeypatch.setattr(adv, "_run_advisor_agent", boom)
    attempted = []

    def stateless(q, c, cfg):
        attempted.append(q)
        return json.dumps({"success": False, "error": "no successful API call", "agentic": False})

    monkeypatch.setattr(adv, "_consult_stateless", stateless)

    payload = json.loads(adv.consult_advisor("decide X"))

    # the degraded path ran, and it did NOT dress the transport error up as advice
    assert attempted == ["decide X"]
    assert payload["success"] is False
    assert payload["agentic"] is False
    assert "advisor_response" not in payload or not payload.get("advisor_response")


def test_agent_failure_falls_back_and_says_why(cfg, monkeypatch):
    def boom(question, context, cfg):
        raise RuntimeError("AIAgent import failed")

    monkeypatch.setattr(adv, "_run_advisor_agent", boom)
    monkeypatch.setattr(adv, "_consult_stateless", lambda q, c, cfg: json.dumps(
        {"success": True, "advisor_response": "degraded answer", "agentic": False}
    ))

    payload = json.loads(adv.consult_advisor("decide X"))

    assert payload["success"] is True
    assert payload["agentic"] is False
    assert "AIAgent import failed" in payload["fallback_reason"]


def _hold_wall(key="some-other-session"):
    adv._IN_FLIGHT = {"key": key, "started": time.monotonic()}


def test_same_session_recursion_is_refused(cfg, monkeypatch):
    _ok_agent(monkeypatch)
    _hold_wall(adv._active_key())

    payload = json.loads(adv.consult_advisor("decide X"))

    assert payload["success"] is False
    assert "recursion refused" in payload["error"]
    assert "for this session" in payload["error"]


def test_delegate_child_recursion_is_refused_and_leaves_the_wall_alone(cfg, monkeypatch):
    """delegate_task children carry a different session id; the process-wide wall catches them,
    and the refusal must not clear the holder's wall."""
    _ok_agent(monkeypatch)
    _hold_wall("some-other-session")

    payload = json.loads(adv.consult_advisor("decide X"))

    assert payload["success"] is False
    assert "already running in this process" in payload["error"]
    assert (adv._IN_FLIGHT or {}).get("key") == "some-other-session"


def test_wall_is_released_after_a_raising_run(cfg, monkeypatch):
    def boom(question, context, cfg):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(adv, "_run_advisor_agent", boom)
    monkeypatch.setattr(adv, "_consult_stateless", lambda q, c, cfg: json.dumps({"success": False}))

    adv.consult_advisor("decide X")

    assert adv._IN_FLIGHT is None


def test_interrupted_run_does_not_retry_statelessly(cfg, monkeypatch):
    """/stop must release the wall, not start a second tool-less call that holds it for minutes."""
    def boom(question, context, cfg):
        raise RuntimeError("advisor agent produced no final response")

    monkeypatch.setattr(adv, "_run_advisor_agent", boom)
    monkeypatch.setattr(adv, "_interrupted", lambda: True)
    attempted = []
    monkeypatch.setattr(adv, "_consult_stateless", lambda q, c, cfg: attempted.append(q) or "{}")

    payload = json.loads(adv.consult_advisor("decide X"))

    assert attempted == []
    assert payload["success"] is False
    assert "interrupted" in payload["error"]
    assert adv._IN_FLIGHT is None


def test_usage_is_recorded_even_when_the_run_fails(monkeypatch):
    """A failed run still billed its API calls; recording only on success hides that spend."""
    class ForkRecord:
        model = "gemini-4-neon"
        provider = "gemini"
        base_url = "https://example.invalid"
        session_api_calls = 3
        session_input_tokens = 1000
        session_output_tokens = 20
        session_cache_read_tokens = 0
        session_cache_write_tokens = 0
        session_reasoning_tokens = 5
        session_estimated_cost_usd = 0.5
        closed = False

        def close(self):
            self.closed = True

    fork = ForkRecord()
    seen = {}
    monkeypatch.setattr(adv, "_record_advisor_usage", lambda usage: seen.update(usage))

    adv._finish_run(fork)

    assert seen["input_tokens"] == 1000
    assert seen["api_calls"] == 3
    assert fork.closed is True


def test_empty_question_is_rejected(cfg, monkeypatch):
    _ok_agent(monkeypatch)
    payload = json.loads(adv.consult_advisor("   "))
    assert payload["success"] is False
    assert "question is required" in payload["error"]


def test_legacy_system_prompt_does_not_disable_tools():
    """The config key holds a copy of the old default telling the advisor it has no tools."""
    legacy = ("You are the strategic brain... You do NOT execute anything, call tools, "
              "access files, browse, or take actions.")
    assert adv._advisor_role_prompt({"system_prompt": legacy}) == adv._ADVISOR_AGENT_PROMPT


def test_custom_system_prompt_is_honoured():
    custom = "You are a terse advisor who answers in one line."
    assert adv._advisor_role_prompt({"system_prompt": custom}) == custom


def test_toolset_exclusion_is_only_advisor(monkeypatch):
    """The advisor gets every toolset except its own — recursion is the ONLY narrowing."""
    captured = {}

    class FakeAgent:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self._session_messages = []
            self.session_api_calls = 1
            self.session_input_tokens = 10
            self.session_output_tokens = 5
            self.model = kwargs.get("model")
            self.provider = kwargs.get("provider")

        def run_conversation(self, user_message=None):
            return {"final_response": "ok"}

        def close(self):
            pass

    # Inject a stand-in run_agent module: importing the real one reads $HERMES_HOME/manifest.json
    # at import time, which the repo's home_io_guard blocks inside tests.
    import sys
    import types

    shim = types.ModuleType("run_agent")
    shim.AIAgent = FakeAgent
    monkeypatch.setitem(sys.modules, "run_agent", shim)
    # Keep the test off the real Hermes home: the route/reasoning resolution reads config from
    # disk, and the repo's home_io_guard (rightly) fails a test that touches it.
    import hermes_cli.runtime_provider as rp_mod
    import hermes_cli.config as cfg_mod
    import hermes_constants as hc_mod

    monkeypatch.setattr(rp_mod, "resolve_runtime_provider", lambda **kw: {
        "provider": "gemini", "model": "gemini-4-neon",
        "base_url": "https://example.invalid/v1beta", "api_mode": "chat_completions",
        "api_key": "test-key",
    }, raising=False)
    monkeypatch.setattr(cfg_mod, "load_config_readonly", lambda *a, **k: {}, raising=False)
    monkeypatch.setattr(hc_mod, "resolve_reasoning_config", lambda *a, **k: None, raising=False)

    class FakeStore:
        def __init__(self):
            self.calls = []

        def record_auxiliary_usage(self, *a, **k):
            self.calls.append(k)

    text, meta = adv._run_advisor_agent("q", "c", {
        "provider": "gemini", "model": "gemini-4-neon", "disabled_toolsets": ["aster"],
    })

    assert captured["disabled_toolsets"] == ["advisor", "aster"]
    assert captured["skip_memory"] is True
    assert captured["skip_background_review"] is True
    assert captured["quiet_mode"] is True
    assert captured["max_iterations"] == 25
    assert captured["run_budget_seconds"] == 600
    assert meta["model"] == "gemini-4-neon"


# --- /stop semantics and config-shape guards (pass 2 of the review, 2026-11-30) ---


@pytest.fixture
def fork_env(monkeypatch):
    """Stand-in fork class + config layer: _run_advisor_agent runs with no network and no disk.

    Patches the ``_agent_class`` seam rather than shimming ``sys.modules['run_agent']``: a shim
    hands a fake module to anything that imports run_agent while it is installed, which makes
    unrelated thread/timing tests elsewhere in the suite flaky.
    """
    import hermes_cli.runtime_provider as rp_mod
    import hermes_cli.config as cfg_mod
    import hermes_constants as hc_mod

    captured = {}

    class FakeFork:
        model = "gemini-4-neon"
        provider = "gemini"
        base_url = "https://example.invalid"
        session_api_calls = 1
        session_input_tokens = 10
        session_output_tokens = 5
        session_cache_read_tokens = 0
        session_cache_write_tokens = 0
        session_reasoning_tokens = 0
        session_estimated_cost_usd = 0.0
        _api_call_count = 1

        def __init__(self, **kwargs):
            captured.update(kwargs)

        def run_conversation(self, user_message=None):
            return {"final_response": "partial answer"}

        def close(self):
            pass

    monkeypatch.setattr(adv, "_agent_class", lambda: FakeFork)
    monkeypatch.setattr(rp_mod, "resolve_runtime_provider", lambda **kw: {
        "provider": "gemini", "model": "gemini-4-neon",
        "base_url": "https://example.invalid/v1beta", "api_mode": "chat_completions",
        "api_key": "test-key",
    }, raising=False)
    monkeypatch.setattr(cfg_mod, "load_config_readonly", lambda *a, **k: {}, raising=False)
    monkeypatch.setattr(hc_mod, "resolve_reasoning_config", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(adv, "_record_advisor_usage", lambda usage: None)
    return captured


def test_stopped_run_is_not_returned_as_advice(fork_env, monkeypatch):
    """run_conversation returns normally on /stop; that partial text must not become advice."""
    monkeypatch.setattr(adv, "_interrupted", lambda: True)

    with pytest.raises(RuntimeError, match="interrupted"):
        adv._run_advisor_agent("q", "", {"provider": "gemini", "model": "gemini-4-neon"})


def test_run_timeout_is_coerced_without_resurrecting_a_budget(fork_env):
    cfg = {"provider": "gemini", "model": "gemini-4-neon"}
    for raw, expected in ((1200, 1200.0), (0, None), (-5, None), (True, 600.0), ("1800", 1800.0)):
        fork_env.clear()
        adv._run_advisor_agent("q", "", {**cfg, "run_timeout": raw})
        assert fork_env["run_budget_seconds"] == expected, raw
    fork_env.clear()
    adv._run_advisor_agent("q", "", cfg)                 # unset -> documented default
    assert fork_env["run_budget_seconds"] == 600.0


def test_non_mapping_advisor_config_is_ignored(monkeypatch):
    import hermes_cli.config as cfg_mod

    broken = {"auxiliary": {"advisor": "not-a-mapping"}}
    monkeypatch.setattr(cfg_mod, "load_config_readonly", lambda *a, **k: broken, raising=False)
    monkeypatch.setattr(cfg_mod, "load_config", lambda *a, **k: broken, raising=False)

    assert adv._get_advisor_config() == {}


def test_stateless_path_stops_before_calling_anything(monkeypatch):
    monkeypatch.setattr(adv, "_interrupted", lambda: True)
    monkeypatch.setattr(adv, "_get_advisor_system_prompt", lambda: "sys")
    import agent.auxiliary_client as aux

    calls = []
    monkeypatch.setattr(aux, "call_llm", lambda **kw: calls.append(kw), raising=False)

    payload = json.loads(adv._consult_stateless("q", "", {"provider": "gemini", "model": "gemini-4-neon"}))

    assert payload["success"] is False
    assert "interrupted" in payload["error"]
    assert calls == []


def test_backoff_sleep_is_interruptible(monkeypatch):
    monkeypatch.setattr(adv, "_interrupted", lambda: True)
    started = time.monotonic()

    assert adv._sleep_unless_interrupted(20) is True
    assert time.monotonic() - started < 1.0
