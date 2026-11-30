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
    adv._ACTIVE.clear()
    adv._AGENT_RUNS.clear()
    yield
    adv._ACTIVE.clear()
    adv._AGENT_RUNS.clear()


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
    seen = {}
    monkeypatch.setattr(adv, "_record_advisor_usage", lambda usage: seen.update(usage))

    payload = json.loads(adv.consult_advisor("decide X"))

    assert payload["success"] is True
    assert payload["agentic"] is True
    assert payload["tools_used"] == ["read_file", "search_files"]
    assert "[advisor agent] 2 tool call(s) across 2 API call(s)" in payload["advisor_response"]
    # usage is attributed (task='advisor') — without this the token meter stops counting
    assert seen.get("input_tokens") == 100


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


def test_session_recursion_is_refused(cfg, monkeypatch):
    _ok_agent(monkeypatch)
    adv._ACTIVE[adv._active_key()] = time.monotonic()

    payload = json.loads(adv.consult_advisor("decide X"))

    assert payload["success"] is False
    assert "recursion refused" in payload["error"]


def test_abandoned_run_is_reclaimed_not_refused_forever(cfg, monkeypatch):
    """A worker abandoned by a caller deadline cannot be killed here, so its wall entry must
    expire once the run budget plus grace has passed — otherwise every later consultation in
    the session is refused for the life of the process."""
    _ok_agent(monkeypatch)
    key = adv._active_key()
    budget = adv._orphan_deadline({})            # 600s default + 120s grace
    adv._ACTIVE[key] = time.monotonic() - budget - 1
    adv._AGENT_RUNS[1] = time.monotonic() - budget - 1

    payload = json.loads(adv.consult_advisor("decide X"))

    assert payload["success"] is True


def test_finishing_run_does_not_clear_a_newer_wall_entry(cfg, monkeypatch):
    """If a run was reclaimed as an orphan and a newer consultation took the session key, the
    older run's cleanup must not delete the newer run's wall."""
    newer = []

    def fake(question, context, cfg):
        key = adv._active_key()
        newer.append(time.monotonic() + 1)
        adv._ACTIVE[key] = newer[0]   # a newer run took the key while this one was finishing
        return "answer", {
            "tools_used": [], "tool_call_count": 0, "iterations": 1, "api_calls": 1,
            "usage": {"api_calls": 1}, "provider": "gemini", "model": "gemini-4-neon",
        }

    monkeypatch.setattr(adv, "_run_advisor_agent", fake)
    monkeypatch.setattr(adv, "_record_advisor_usage", lambda usage: None)

    payload = json.loads(adv.consult_advisor("decide X"))

    assert payload["success"] is True
    assert adv._ACTIVE[adv._active_key()] == newer[0]


def test_runs_wall_refusal_does_not_clear_a_newer_key(cfg, monkeypatch):
    """The process-wide wall's refusal path releases the session key too; it must only clear
    the entry this call wrote, never one another thread claimed in between."""
    _ok_agent(monkeypatch)
    key = adv._active_key()
    newer = [time.monotonic() + 1]

    def claim_the_key(deadline):
        adv._ACTIVE[key] = newer[0]

    monkeypatch.setattr(adv, "_reclaim_runs_locked", claim_the_key)
    adv._AGENT_RUNS[1] = time.monotonic()

    payload = json.loads(adv.consult_advisor("decide X"))

    assert payload["success"] is False
    assert "already in flight" in payload["error"]
    assert adv._ACTIVE[key] == newer[0]


def test_process_wide_recursion_is_refused_and_does_not_leak(cfg, monkeypatch):
    """Covers delegate_task children, which carry a different session id."""
    _ok_agent(monkeypatch)
    adv._AGENT_RUNS[1] = time.monotonic()

    payload = json.loads(adv.consult_advisor("decide X"))

    assert payload["success"] is False
    assert "already in flight" in payload["error"]
    # the refused call must not leave its session lock behind
    assert adv._active_key() not in adv._ACTIVE


def test_counters_released_after_a_raising_run(cfg, monkeypatch):
    def boom(question, context, cfg):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(adv, "_run_advisor_agent", boom)
    monkeypatch.setattr(adv, "_consult_stateless", lambda q, c, cfg: json.dumps({"success": False}))

    adv.consult_advisor("decide X")

    assert not adv._AGENT_RUNS
    assert adv._active_key() not in adv._ACTIVE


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
