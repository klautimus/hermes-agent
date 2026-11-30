"""Advisor tool — on-demand consultation with a secondary model for decisions, plans, and complex research.

The executor (main model) calls this tool when it needs guidance from the advisor model.
This implements the Advisor pattern: executor runs the main loop, consults advisor on-demand.

The advisor runs as a real agent (see ``_run_advisor_agent``), not a bare completion: it can
call every tool the session has — file reads, codegraph, rea, browser, terminal, MCPs behind
tool_search — and it receives the same skills index the main agent uses, so it can load a
skill with ``skill_view`` instead of being told about it second-hand. The single stateless
completion is retained as a graceful fallback (``_consult_stateless``) when the agent cannot
be constructed or the model cannot run — degraded, never faked.

Recursion: the advisor's own agent is started with ``disabled_toolsets=["advisor"]`` so
``consult_advisor`` does not exist inside it, plus a runtime active-session lock as a second
wall for anything that slips through (delegation, plugins).

Usage: the advisor's agent has no ``session_db`` (it must not write the parent's transcript),
so its API calls are invisible to the DB-gated accounting. ``_record_advisor_usage`` snapshots
the fork's counters and writes them to ``session_model_usage`` with ``task='advisor'``, the
same aggregate-record pattern ``agent/background_review.py`` uses — so ``advisor-usage`` keeps
counting advisor spend.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from typing import Any

from tools.registry import registry

logger = logging.getLogger(__name__)

# Fallback prompt: used only by the stateless path, and therefore the only prompt that may
# truthfully say the advisor has no tools.
_ADVISOR_SYSTEM_PROMPT = (
    "You are the strategic brain of a two-model agent system. The executor (a separate model) "
    "handles all tool calls, file operations, code changes, and user interaction. YOUR job is "
    "to do ALL the thinking: analysis, planning, architecture decisions, debugging strategy, "
    "design choices, and task decomposition.\n\n"
    "The executor will call you with a question and context. You must:\n"
    "1. Analyze the situation deeply — understand the goal, constraints, and current state\n"
    "2. Formulate a clear strategy or decision — be decisive, not hedging\n"
    "3. Provide concrete, actionable guidance — specific next steps, not vague suggestions\n"
    "4. Identify risks, pitfalls, and failure modes the executor should watch for\n"
    "5. If the task is complex, break it into ordered steps the executor can follow\n\n"
    "This degraded run has NO tools and no file access — only what the executor passed below. "
    "If a fact you need is missing, say exactly which fact and where the executor should look.\n\n"
    "Give your most intelligent analysis. Lead with your conclusion/decision, then supporting "
    "reasoning. Be direct. No preamble, no disclaimers about tools or access. "
    "Your response is private guidance handed to the executor, not an answer shown to the user."
)

# Role prompt for the agentic path — the agent DOES have tools and skills, and its own system
# prompt already carries the skills index and tool guidance (agent/system_prompt.py builds it).
_ADVISOR_AGENT_PROMPT = (
    "You are the strategic brain of a two-model agent system. The executor (a separate model) "
    "runs the main conversation with the user. YOUR job is to do the thinking: analysis, "
    "planning, architecture, design decisions, debugging strategy, task decomposition.\n\n"
    "You have the session's own tools and skills. Use them instead of guessing:\n"
    "- The skills index is in your system prompt. Load any relevant skill with skill_view "
    "before advising — skills encode the user's established procedure for that task type.\n"
    "- Read the ACTUAL code, config and logs (read_file, search_files, codegraph, terminal) "
    "before recommending a change. An advisor who reasons about code it has not read gives "
    "confident advice about the wrong problem.\n"
    "- Deferred MCP tools are reachable through tool_search.\n\n"
    "Bar for your answer: decisive, specific, and grounded in what you verified. "
    "RECON IS REQUIRED, NOT OPTIONAL. Before you advise on anything concerning code, config, "
    "logs or a project you have not personally read during THIS consultation, go and inspect it "
    "first: open the files, grep the call sites, read the actual config and rule text. Advice "
    "built on the executor's summary alone is the failure this role exists to prevent — the "
    "summary is a starting point for what to check, never a substitute for checking. "
    "Then name the files and lines you actually inspected, separate what you confirmed from what "
    "you infer, and if something could not be verified say so plainly rather than reasoning "
    "around it.\n\n"
    "Stay inside the question you were asked. Do not modify files or take irreversible actions "
    "unless the question is explicitly asking you to; this is a consultation, and the executor "
    "will do the acting. Your response is private guidance for the executor, not text for the "
    "user."
)

_USAGE_COUNTERS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                   "reasoning_tokens", "api_calls")

# Recursion wall: one advisor consultation per process at a time. It is process-wide rather than
# per-session because the fork runs in this process, on this user's files and tools, and can spawn
# delegate_task children that carry a fresh session id. A single in-flight record is therefore both
# necessary and sufficient; it also carries the start time so a refusal can say how long the other
# run has been going.
#
# Deliberately NOT time-based. ``run_budget_seconds`` is a SOFT budget (it only injects a wrap-up
# notice at 80% — see agent/conversation_loop.py), so a healthy run can legitimately outlive
# ``auxiliary.advisor.run_timeout``, and reclaiming the wall on a timer would mark a live fork dead
# and admit a second concurrent run. A fork that is alive but never finishes holds the wall until
# the process restarts; that is the honest state, and every leaf is already bounded (max_iterations,
# the per-call stale detector, per-tool deadlines).
_WALL_LOCK = threading.Lock()
_IN_FLIGHT: dict[str, Any] | None = None  # {"key": session key, "started": monotonic}


def _interrupted() -> bool:
    """Whether /stop has flagged this thread (tools.interrupt is thread-scoped)."""
    try:
        from tools.interrupt import is_interrupted
        return bool(is_interrupted())
    except Exception:
        return False


def _interrupted_payload() -> str:
    """The one refusal a stopped consultation returns — never partial text dressed as advice."""
    return json.dumps({"success": False, "error": "advisor consultation interrupted"})


def _sleep_unless_interrupted(seconds: float) -> bool:
    """Sleep in short slices so /stop lands within ~0.5s. Returns True if interrupted."""
    deadline = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < deadline:
        if _interrupted():
            return True
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    return _interrupted()


def _check_advisor_available() -> bool:
    """Check if the advisor auxiliary task is configured."""
    try:
        from hermes_cli.config import load_config
        config = load_config()
        auxiliary = config.get("auxiliary", {})
        advisor = auxiliary.get("advisor", {})
        provider = advisor.get("provider", "")
        model = advisor.get("model", "")
        # Advisor is available if provider is configured
        return bool(provider)
    except Exception:
        return False


def _get_advisor_config() -> dict:
    """Get the advisor configuration from config.yaml.

    Uses ``load_config_readonly`` (the path the curator uses) and falls back to ``load_config``.
    A failure here must not be silent: returning ``{}`` used to make the caller quietly fall back
    to its hardcoded defaults, which produced an empty model posted to the wrong provider. Log it.
    """
    for loader_name in ("load_config_readonly", "load_config"):
        try:
            from hermes_cli import config as _hc
            loader = getattr(_hc, loader_name, None)
            if loader is None:
                continue
            cfg = loader()
            advisor = ((cfg or {}).get("auxiliary") or {}).get("advisor") or {}
            if advisor and not isinstance(advisor, dict):
                # A scalar/list here would make every later cfg.get() raise, and consult_advisor
                # installs the wall before its try block — so fail as "not configured" instead.
                logger.warning("advisor config is not a mapping (got %s) — ignoring it",
                               type(advisor).__name__)
                return {}
            if advisor:
                return advisor
            logger.warning("advisor config is empty via %s — auxiliary.advisor is not set", loader_name)
        except Exception as e:
            logger.warning("advisor config load failed via %s: %s", loader_name, e)
    return {}


def _get_advisor_system_prompt() -> str:
    """Get the advisor system prompt, allowing config override."""
    try:
        from hermes_cli.config import load_config
        config = load_config()
        auxiliary = config.get("auxiliary", {})
        advisor = auxiliary.get("advisor", {})
        custom_prompt = advisor.get("system_prompt", "")
        if custom_prompt:
            return custom_prompt
    except Exception:
        pass
    return _ADVISOR_SYSTEM_PROMPT


def _active_key() -> str:
    """Identity for the recursion wall: the session id when known, else this thread."""
    try:
        from agent.aux_accounting import current_accounting
        ctx = current_accounting()
        if ctx and ctx[1]:
            return str(ctx[1])
    except Exception:
        pass
    return f"thread:{threading.get_ident()}"


def _snapshot_usage(agent: Any) -> dict:
    """Snapshot a fork's in-memory usage counters (call before close())."""
    return {
        **{k: getattr(agent, k, None) for k in ("model", "provider", "base_url")},
        **{k: int(getattr(agent, f"session_{k}", 0) or 0) for k in _USAGE_COUNTERS},
        "estimated_cost_usd": getattr(agent, "session_estimated_cost_usd", None),
    }


def _record_advisor_usage(usage: dict) -> None:
    """Record the advisor fork's usage against the parent session (best-effort, never raises).

    The fork carries no ``_session_db``, so conversation_loop's DB-gated accounting never sees
    its calls. Write the aggregate through the aux-accounting chokepoint, which touches only
    ``session_model_usage`` — never the transcript or the ``sessions`` row.
    """
    try:
        from agent.aux_accounting import current_accounting
        ctx = current_accounting()
        if not ctx:
            return
        session_db, session_id = ctx
        counts = {k: int(usage.get(k) or 0) for k in _USAGE_COUNTERS}
        if session_db is None or not session_id or not any(counts.values()):
            return
        session_db.record_auxiliary_usage(
            session_id, task="advisor", model=usage.get("model"),
            billing_provider=usage.get("provider"), billing_base_url=usage.get("base_url"),
            estimated_cost_usd=usage.get("estimated_cost_usd"),
            api_call_count=counts.pop("api_calls"), **counts,
        )
    except Exception as e:
        logger.debug("Advisor usage recording failed (non-fatal): %s", e)


def _finish_run(agent: Any) -> None:
    """Record the fork's usage, then close it. Runs on success, failure AND interrupt: a run that
    fails still billed its API calls, and recording only on the happy path hides exactly the spend
    that most needs to be visible (one interrupted 412k-token consultation cost $3.65)."""
    try:
        _record_advisor_usage(_snapshot_usage(agent))
    except Exception:
        logger.debug("advisor usage record on close failed (non-fatal)", exc_info=True)
    try:
        agent.close()
    except Exception:
        logger.debug("advisor agent close() failed (non-fatal)", exc_info=True)


def _agent_class():
    """The AIAgent type the fork is built from. A seam: tests patch this instead of shimming
    ``sys.modules['run_agent']``, which would hand a fake module to anything that imports it
    while the shim is installed."""
    from run_agent import AIAgent
    return AIAgent


def _tool_calls_of(agent: Any) -> list[str]:
    """Names of tools the advisor actually called, in order (duplicates preserved)."""
    names: list[str] = []
    try:
        for msg in getattr(agent, "_session_messages", []) or []:
            if not isinstance(msg, dict):
                continue
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict):
                    fn = tc.get("function") or {}
                    name = fn.get("name") or ""
                    if name:
                        names.append(name)
    except Exception:
        pass
    return names


def _advisor_role_prompt(cfg: dict) -> str:
    """Role prompt for the agentic path.

    ``auxiliary.advisor.system_prompt`` wins when the user wrote something of their own. But the
    key in this install holds a byte-copy of the OLD default — which states the advisor cannot
    call tools, access files, or take actions. Honouring that verbatim would hand a tooled agent
    a prompt forbidding tool use, so a literal match to the legacy default is treated as unset.
    """
    configured = (cfg.get("system_prompt") or "").strip()
    legacy_marker = "you do not execute anything, call tools"
    if configured and legacy_marker not in configured.lower():
        return configured
    return _ADVISOR_AGENT_PROMPT


def _run_advisor_agent(question: str, context: str, cfg: dict) -> tuple[str, dict]:
    """Run the advisor as a real agent. Returns (text, meta). Raises on failure to run."""
    try:
        agent_cls = _agent_class()
    except ImportError as e:
        # Fail before routing work: a missing AIAgent is a broken install, not a bad route.
        raise RuntimeError(f"AIAgent import failed: {e}") from e

    requested_provider = cfg.get("provider", "")
    requested_model = cfg.get("model", "")

    # Resolve the route the way the CLI does. AIAgent() given only provider/model strings can
    # fall through to an auto-resolution path that picks a different provider entirely (observed:
    # an empty model posted to OpenRouter, HTTP 400 "you passed ."), so bind api_key/base_url/
    # api_mode explicitly here. Never raises — on failure we keep the caller's strings and let
    # the run fail loudly rather than pretending a route was chosen.
    provider, model = requested_provider, requested_model
    api_key = base_url = api_mode = None
    credential_pool = None
    try:
        from hermes_cli.config import load_config_readonly  # noqa: F401  (import check)
        from hermes_cli.runtime_provider import resolve_runtime_provider

        rp = resolve_runtime_provider(requested=requested_provider, target_model=requested_model)
        if isinstance(rp, dict) and rp:
            api_key = rp.get("api_key") or None
            base_url = rp.get("base_url") or None
            api_mode = rp.get("api_mode") or None
            credential_pool = rp.get("credential_pool")
            if isinstance(rp.get("provider"), str) and rp["provider"]:
                provider = rp["provider"]
            if isinstance(rp.get("model"), str) and rp["model"].strip():
                model = rp["model"].strip()
    except Exception as e:
        logger.warning("Advisor route resolution failed for %s/%s: %s", requested_provider,
                       requested_model, e)

    reasoning_config = None
    try:
        from hermes_cli.config import load_config_readonly
        from hermes_constants import resolve_reasoning_config

        reasoning_config = resolve_reasoning_config(load_config_readonly(), model)
    except Exception:
        pass

    max_iterations = int(cfg.get("max_iterations", 25) or 25)
    # 0 or negative disables the wrap-up budget (None = unbounded), matching how `timeouts.*` reads a
    # non-positive value. `or 600` would have silently turned 0 into ten minutes.
    _raw_budget = cfg.get("run_timeout", 600)
    try:
        _budget = 600.0 if isinstance(_raw_budget, bool) else float(_raw_budget)
    except (TypeError, ValueError):
        _budget = 600.0
    run_budget_seconds = _budget if _budget > 0 and math.isfinite(_budget) else None
    # "advisor" is always excluded: it holds consult_advisor, and an advisor that can consult
    # itself is an unbounded recursion, not a capability.
    disabled = ["advisor"] + [t for t in (cfg.get("disabled_toolsets") or []) if t != "advisor"]

    user_text = f"Question: {question}"
    if context:
        user_text += f"\n\nContext provided by the executor:\n{context}"

    agent = agent_cls(
        model=model,
        provider=provider,
        api_key=api_key,
        base_url=base_url,
        api_mode=api_mode,
        credential_pool=credential_pool,
        reasoning_config=reasoning_config,
        max_iterations=max_iterations,
        run_budget_seconds=run_budget_seconds,
        quiet_mode=True,
        platform="advisor",
        skip_context_files=True,
        skip_memory=True,
        skip_background_review=True,
        disabled_toolsets=disabled,
        ephemeral_system_prompt=_advisor_role_prompt(cfg),
    )
    try:
        conv = agent.run_conversation(user_message=user_text)
        final = ""
        if isinstance(conv, dict):
            final = str(conv.get("final_response") or "").strip()
        tools = _tool_calls_of(agent)
        usage = _snapshot_usage(agent)
        api_calls = int(usage.get("api_calls") or 0)
        meta = {
            "tools_used": tools,
            "tool_call_count": len(tools),
            "iterations": int(getattr(agent, "_api_call_count", 0) or api_calls or 0),
            "usage": usage,
            "provider": usage.get("provider") or provider,
            "model": usage.get("model") or model,
            "api_calls": api_calls,
        }
        # A transport failure surfaces as final_response containing the provider's error text,
        # with no successful API call behind it. Treat that as a failure — returning it as advice
        # would hand the executor a router error dressed as a strategy.
        # /stop is the same class of non-answer: the loop can return normally with partial text
        # (there is no `interrupted` key in the result dict), so the thread's interrupt flag is the
        # only reliable signal that this text is a stopped run rather than advice.
        if _interrupted():
            raise RuntimeError("advisor consultation interrupted by /stop")
        if api_calls <= 0:
            raise RuntimeError(
                f"advisor agent made no successful API call (provider={provider}, model={model}); "
                f"transport said: {final[:300] or 'no response'}"
            )
        if not final:
            raise RuntimeError("advisor agent produced no final response")
        return final, meta
    finally:
        _finish_run(agent)


def _consult_stateless(question: str, context: str, cfg: dict) -> str:
    """Degraded path: single completion, no tools. Returns the JSON string directly."""
    provider = cfg.get("provider", "nvidia")
    model = cfg.get("model", "glm-5.2")
    temperature = cfg.get("temperature", 0.7)
    max_tokens = cfg.get("max_tokens")
    timeout = cfg.get("timeout", 120)
    extra_body = cfg.get("extra_body", {}) or {}
    visible = cfg.get("visible_advice", True)
    max_tokens_val = max_tokens if isinstance(max_tokens, int) and max_tokens > 0 else None

    user_content = f"Question: {question}"
    if context:
        user_content += f"\n\nContext:\n{context}"
    messages = [
        {"role": "system", "content": _get_advisor_system_prompt()},
        {"role": "user", "content": user_content},
    ]

    # Retry policy — providers that fail individual requests but succeed on retry.

    max_retries = cfg.get("max_retries", 5)
    base_delay = cfg.get("retry_base_delay", 20.0)

    try:
        from openai import RateLimitError, APITimeoutError, APIConnectionError
    except ImportError:
        RateLimitError = APITimeoutError = APIConnectionError = None

    transient_exc_classes = tuple(
        cls for cls in (RateLimitError, APITimeoutError, APIConnectionError) if cls is not None
    )

    def _is_transient(exc: Exception) -> bool:
        if transient_exc_classes and isinstance(exc, transient_exc_classes):
            return True
        msg = str(exc).lower()
        if "429" in msg or "rate limit" in msg:
            return True
        if "timeout" in msg or "timed out" in msg:
            return True
        if "connection" in msg and ("error" in msg or "reset" in msg or "refused" in msg):
            return True
        return False

    for attempt in range(max_retries):
        # /stop must win here too: this loop can sleep 20+40+80+160s while still holding the
        # consultation wall, so an interrupt check per attempt and a sliced sleep are what keep
        # the ~1s abort invariant true on the degraded path as well as the agent one.
        if _interrupted():
            return _interrupted_payload()
        try:
            from agent.auxiliary_client import call_llm

            response = call_llm(
                task="advisor",
                provider=provider,
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens_val,
                timeout=timeout,
                extra_body=extra_body,
            )

            if hasattr(response, "choices") and response.choices:
                choice = response.choices[0]
                if hasattr(choice, "message") and choice.message:
                    content = getattr(choice.message, "content", None)
                    if content:
                        return json.dumps({
                            "success": True,
                            "advisor_response": content,
                            "provider": provider,
                            "model": model,
                            "visible": visible,
                            "agentic": False,
                        })

            logger.error(
                "Advisor returned an unparseable response from %s/%s: %r",
                provider, model, response,
            )
            return json.dumps({
                "success": False,
                "error": (
                    "Advisor provider returned a response with no extractable "
                    f"text content (model={model}, provider={provider}). "
                    "This is treated as a hard failure rather than a stringified "
                    "transport object — surface the error to the executor."
                ),
                "provider": provider,
                "model": model,
                "agentic": False,
            })

        except Exception as exc:
            if _is_transient(exc) and attempt < max_retries - 1:
                delay = base_delay * (2 ** attempt)
                logger.warning(
                    "Advisor transient failure (attempt %d/%d, %.1fs backoff): %s",
                    attempt + 1, max_retries, delay, exc,
                )
                if _sleep_unless_interrupted(delay):
                    return _interrupted_payload()
                continue

            logger.exception("Advisor consultation failed")
            return json.dumps({
                "success": False,
                "error": str(exc),
                "provider": provider,
                "model": model,
                "agentic": False,
            })

    return json.dumps({"success": False, "error": "retries exhausted", "provider": provider, "model": model})


def consult_advisor(question: str, context: str = "") -> str:
    """Consult the advisor agent for guidance on a decision, plan, or complex question.

    Args:
        question: The specific question or decision you want guidance on. Be precise.
        context: Everything the advisor needs *up front* — constraints, goals, prior attempts.
                 The advisor can read files and load skills itself, but it cannot see this
                 conversation, so name the paths and the decision rather than pasting the world.

    Returns:
        JSON string with the advisor's analysis, which model ran, and the tools it used.
    """
    if not question or not question.strip():
        return json.dumps({"success": False, "error": "question is required"})

    cfg = _get_advisor_config()
    visible = cfg.get("visible_advice", True)
    key = _active_key()
    global _IN_FLIGHT
    with _WALL_LOCK:
        now = time.monotonic()
        if _IN_FLIGHT is not None:
            age = max(0.0, now - float(_IN_FLIGHT["started"]))
            same_session = _IN_FLIGHT["key"] == key
            where = ("for this session" if same_session
                     else "in this process (reachable through delegate_task, which mints a fresh session id)")
            return json.dumps({
                "success": False,
                "error": (
                    f"advisor recursion refused: an advisor consultation is already running {where} "
                    f"({age:.0f}s in). The advisor cannot consult itself. It releases the wall when "
                    "that run ends — /stop aborts its tool calls, and /restart clears the process."
                ),
            })
        record = {"key": key, "started": now}
        _IN_FLIGHT = record

    try:
        try:
            text, meta = _run_advisor_agent(question, context, cfg)
        except Exception as e:
            # /stop is not a failure to retry: falling through to a stateless completion would
            # start a second, tool-less call (up to auxiliary.advisor.timeout) while still holding
            # the wall, so a stopped consultation would keep the advisor blocked for minutes.
            if _interrupted():
                logger.info("Advisor consultation interrupted by /stop — not retrying statelessly")
                return _interrupted_payload()
            logger.warning("Advisor agent path failed (%s) — falling back to a stateless "
                           "completion, which has NO tools or file access", e, exc_info=True)
            payload = json.loads(_consult_stateless(question, context, cfg))
            if payload.get("success"):
                payload["fallback_reason"] = f"agent path failed: {e}"
            return json.dumps(payload)

        used = meta.get("tools_used") or []
        if used:
            summary = ", ".join(used[:12]) + (f" (+{len(used) - 12} more)" if len(used) > 12 else "")
            text += (
                f"\n\n[advisor agent] {meta.get('tool_call_count')} tool call(s) across "
                f"{meta.get('iterations') or meta.get('api_calls') or '?'} API call(s): {summary}"
            )

        return json.dumps({
            "success": True,
            "advisor_response": text,
            "provider": meta.get("provider"),
            "model": meta.get("model"),
            "visible": visible,
            "agentic": True,
            "tools_used": used,
        })
    finally:
        with _WALL_LOCK:
            # Identity, not value: only the record this call installed may be cleared.
            if _IN_FLIGHT is record:
                _IN_FLIGHT = None


# Register the tool
registry.register(
    name="consult_advisor",
    toolset="advisor",
    schema={
        "name": "consult_advisor",
        "description": (
            "Consult the advisor model (the STRATEGIC BRAIN) for analysis, planning, and decisions. "
            "The advisor does ALL thinking: architecture, design, debugging strategy, task decomposition, "
            "prioritization. You are the EXECUTOR — provide context, get a plan, execute it. "
            "DEFAULT: consult the advisor for ANY non-trivial task, decision, or uncertainty. "
            "The advisor runs as its own agent with the session's tools and skills: it can read files, "
            "search code, run codegraph, and load skills itself — so give it the decision, the goal, "
            "and the paths, and let it verify rather than pasting everything. It cannot see this "
            "conversation, so name what it needs to look at."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The specific question, decision, or problem for the advisor to analyze. Be precise about what you're trying to achieve and what the constraints are.",
                },
                "context": {
                    "type": "string",
                    "description": "What the advisor needs up front: the decision, goals, constraints, prior attempts, and the paths/files it should inspect. It has its own tools and skills but cannot see this conversation — err on naming specifics (file paths, error text, config keys) rather than pasting whole files it can read itself.",
                },
            },
            "required": ["question"],
        },
    },
    handler=lambda args, **kwargs: consult_advisor(
        question=args.get("question", ""),
        context=args.get("context", ""),
    ),
    check_fn=_check_advisor_available,
    requires_env=[],
    description="Strategic advisor: the brain that plans, decides, and directs; you execute",
    emoji="🧠",
)
