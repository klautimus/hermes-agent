"""Tests for shared tool result classification helpers."""

import json

from agent.tool_result_classification import (
    file_mutation_result_landed,
)


def test_write_file_with_nested_lint_error_counts_as_landed():
    result = json.dumps({
        "bytes_written": 12,
        "lint": {"status": "error", "output": "SyntaxError: invalid syntax"},
    })

    assert file_mutation_result_landed("write_file", result) is True






def test_side_effect_classification_keeps_session_mutations():
    from agent.tool_result_classification import tool_may_have_side_effect

    assert tool_may_have_side_effect("todo") is True
    assert tool_may_have_side_effect("memory") is True
    assert tool_may_have_side_effect("write_file") is True
    assert tool_may_have_side_effect("mcp_unknown") is True
    assert tool_may_have_side_effect("read_file") is False
    assert tool_may_have_side_effect("web_search") is False


def test_injected_advisory_text_does_not_hide_a_landed_write():
    """A ``transform_tool_result`` suffix must not make a real write look unlanded.

    Regression (2026-11-23 audit): rule-injector appends ``---\\n[Rule: ...]`` to the
    JSON envelope, so ``json.loads`` raised "Extra data" and ``_turn_file_mutation_paths``
    stayed empty — which silently disabled the whole ``pre_verify`` hook family in live
    sessions (0 of 800 real write/patch results classified as landed since Oct 1).
    """
    decorated_write = (
        '{"bytes_written": 27653, "dirs_created": true, "verified": true}\n\n'
        "---\n[Rule: backup-before-modify] [HARD RULE: Backup Before Modify] ..."
    )
    decorated_patch = '{"success": true, "diff": "--- a/x\\n+++ b/x"}\n\n---\n[Rule: x] advisory'

    assert file_mutation_result_landed("write_file", decorated_write) is True
    assert file_mutation_result_landed("patch", decorated_patch) is True


def test_injected_advisory_text_does_not_hide_a_failed_write():
    """Tolerance must not turn a real failure into a success."""
    assert file_mutation_result_landed(
        "write_file", '{"error": "permission denied"}\n\n[Rule: y] advisory'
    ) is False
    assert file_mutation_result_landed(
        "patch", '{"success": false}\n\n[Rule: z] advisory'
    ) is False
