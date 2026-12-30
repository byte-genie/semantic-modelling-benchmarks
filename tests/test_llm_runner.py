"""Unit tests for isolated CLI-agent Docker sandbox invocation, JSON parsing, and scorecard generation."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.compare_results import main as compare_main
from smbench.llm_runner import (
    UNCOACHED_MODEL_BUILD_PROMPT,
    build_docker_run_args,
    parse_agent_cli_stdout,
)


def test_uncoached_prompt_has_no_schema_leakage() -> None:
    lower = UNCOACHED_MODEL_BUILD_PROMPT.lower()
    # Must never prescribe ByteGenie's internal semantic-model schema or ontology keys
    for forbidden in ("semantic_entities", "primary_key", "foreign_key", "json schema", "cardinality"):
        assert forbidden not in lower


def test_docker_sandbox_isolation_flags(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "gem_secret")
    monkeypatch.setenv("BYTEGENIE_API_KEY", "bg_must_not_leak")
    model_dir = tmp_path / "model"
    model_dir.mkdir()

    # Compiler-only query mode: model dir mounted :ro, NO database URL, NO compose network, NO ByteGenie key
    args_compiler = build_docker_run_args(
        agent="gemini",
        prompt="Select count",
        model_dir=model_dir,
        model_dir_readonly=True,
        readonly_dsn=None,
        docker_network=None,
        agent_model="gemini-2.5-pro",
    )
    joined = " ".join(args_compiler)
    assert f"{model_dir.resolve()}:/workspace/model:ro" in args_compiler
    assert "READONLY_DATABASE_URL" not in joined
    assert "--network" not in args_compiler
    assert "bg_must_not_leak" not in joined
    assert "-m" in args_compiler and "gemini-2.5-pro" in args_compiler


def test_parse_gemini_claude_codex_json_outputs() -> None:
    gemini_stdout = json.dumps(
        {
            "response": "```sql\nSELECT 1\n```",
            "stats": {
                "models": {
                    "gemini-2.5-pro": {
                        "tokens": {"prompt": 1200, "candidates": 80, "cached": 400, "thoughts": 150}
                    }
                }
            },
        }
    )
    g_txt, g_m = parse_agent_cli_stdout("gemini", gemini_stdout, elapsed_ms=500.0)
    assert "SELECT 1" in g_txt
    assert g_m.input_tokens == 1200
    assert g_m.output_tokens == 80
    assert g_m.thought_tokens == 150

    claude_stdout = json.dumps(
        {
            "result": "```sql\nSELECT 2\n```",
            "total_cost_usd": 0.0425,
            "usage": {"input_tokens": 900, "output_tokens": 60, "cache_read_input_tokens": 300},
        }
    )
    c_txt, c_m = parse_agent_cli_stdout("claude", claude_stdout, elapsed_ms=700.0)
    assert "SELECT 2" in c_txt
    assert c_m.cost_usd == 0.0425
    assert c_m.input_tokens == 900

    codex_stdout = "\n".join(
        [
            json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "psql $READONLY_DATABASE_URL -c 'SELECT 1'"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": "```sql\nSELECT 999\n```"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "```sql\nSELECT 3\n```"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10000, "cached_input_tokens": 8000, "cache_write_input_tokens": 0, "output_tokens": 100, "reasoning_output_tokens": 40}}),
        ]
    )
    x_txt, x_m = parse_agent_cli_stdout("codex", codex_stdout, requested_model="gpt-6.3-astra", elapsed_ms=600.0)
    assert "SELECT 3" in x_txt and "SELECT 999" not in x_txt
    assert x_m.input_tokens == 10000
    assert x_m.cached_tokens == 8000
    assert x_m.output_tokens == 60
    assert x_m.thought_tokens == 40
    assert x_m.sql_probes == 1
    assert x_m.cost_usd == 0.0232


def test_compare_results_generates_scorecard_with_head_to_head_flips(tmp_path: Path) -> None:
    bg_rollout = tmp_path / "bytegenie_medium.jsonl"
    ao_rollout = tmp_path / "auto_ontology_rules.jsonl"

    bg_rows = [
        {
            "task_id": "dynamics-zoho-hrstop-dzh_01",
            "question_id": "dzh_01",
            "difficulty": "medium",
            "question": "Total recognized net invoice revenue?",
            "matched": True,
            "numeric_matched": True,
            "column_permuted_match": True,
            "gold_result_tag": "nonempty_gold",
            "failure_code": "none",
            "silent_wrong": False,
            "total_elapsed_ms": 18000.0,
            "executed_sql": "SELECT SUM(net) FROM invoices",
            "tier": "medium",
            "compute_ms": 18000,
            "cost_usd": 0.12,
        },
        {
            "task_id": "dynamics-zoho-hrstop-dzh_02",
            "question_id": "dzh_02",
            "difficulty": "hard",
            "question": "Count of shared customer accounts?",
            "matched": False,
            "numeric_matched": False,
            "column_permuted_match": False,
            "gold_result_tag": "nonempty_gold",
            "failure_code": "wrong_result",
            "silent_wrong": True,
            "total_elapsed_ms": 21000.0,
            "executed_sql": "SELECT COUNT(*) FROM accounts",
            "tier": "medium",
            "compute_ms": 21000,
            "cost_usd": 0.14,
        },
    ]
    ao_rows = [
        {
            "task_id": "dynamics-zoho-hrstop-dzh_01",
            "question_id": "dzh_01",
            "difficulty": "medium",
            "question": "Total recognized net invoice revenue?",
            "matched": False,
            "numeric_matched": False,
            "column_permuted_match": False,
            "gold_result_tag": "nonempty_gold",
            "failure_code": "wrong_result",
            "silent_wrong": True,
            "total_elapsed_ms": 94500.0,
            "executed_sql": "SELECT SUM(total) FROM bad_join",
            "input_tokens": 80000,
            "output_tokens": 4000,
            "cost_usd": 0.30,
            "model": "gemini-4-neon",
        },
        {
            "task_id": "dynamics-zoho-hrstop-dzh_02",
            "question_id": "dzh_02",
            "difficulty": "hard",
            "question": "Count of shared customer accounts?",
            "matched": False,
            "numeric_matched": False,
            "column_permuted_match": False,
            "gold_result_tag": "nonempty_gold",
            "failure_code": "abstained",
            "silent_wrong": False,
            "total_elapsed_ms": 119200.0,
            "executed_sql": None,
            "input_tokens": 90000,
            "output_tokens": 5000,
            "cost_usd": 0.40,
            "model": "gemini-4-neon",
        },
    ]

    bg_rollout.write_text("\n".join(json.dumps(r) for r in bg_rows) + "\n", encoding="utf-8")
    ao_rollout.write_text("\n".join(json.dumps(r) for r in ao_rows) + "\n", encoding="utf-8")

    out_md = tmp_path / "scorecard.md"
    out_json = tmp_path / "summary.json"
    rc = compare_main(
        [
            "--benchmark",
            "dynamics-zoho-hrstop",
            "--runs",
            str(bg_rollout),
            str(ao_rollout),
            "--output-md",
            str(out_md),
            "--output-json",
            str(out_json),
        ]
    )
    assert rc == 0
    md = out_md.read_text(encoding="utf-8")
    assert "bytegenie (Medium)" in md
    assert "auto_ontology_rules (Gemini 4 Neon)" in md
    assert "50.0%" in md
    assert "WIN" in md and "dynamics-zoho-hrstop-dzh_01" in md


def test_codex_reasoning_effort_is_explicit_and_optional() -> None:
    from scripts.compare_results import format_arm_label
    from smbench.llm_runner import build_agent_cli_command

    model = "gpt-6.3-astra"
    cmd = build_agent_cli_command("codex", "task", model=model, codex_effort="medium")
    assert cmd[:4] == ["codex", "exec", "-c", 'model_reasoning_effort="medium"']
    assert "-c" not in build_agent_cli_command("codex", "task", model=model)
    rows = {"q": {"model": model, "reasoning_effort": "medium"}}
    assert format_arm_label("codex_agentic", rows) == "codex_agentic (GPT-6.3 Astra, medium reasoning)"
