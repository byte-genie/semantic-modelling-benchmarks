"""Offline unit tests verifying strict public `/v1/*` ByteGenie endpoint usage."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from smbench.bytegenie_client import ByteGenieApiError, ByteGenieClient


def test_only_v1_endpoints_allowed_and_multi_batch_upload(tmp_path: Path) -> None:
    # Create 97 CSV files to verify 50+47 chunking on /v1/bi/datasets
    csvs = []
    for i in range(97):
        p = tmp_path / f"tbl_{i:02d}.csv"
        p.write_text("id\n1\n", encoding="utf-8")
        csvs.append(p)

    batch_sizes: list[tuple[int, int | None]] = []

    def fake_transport(
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        assert url.startswith("https://api.byte-genie.com/v1/")
        assert url.startswith("https://api.byte-genie.com/v1/")
        assert headers["X-API-Key"] == "bg_test_key"

        if url.endswith("/v1/bi/datasets?async=true"):
            assert payload is not None
            batch_sizes.append((len(payload["files"]), payload.get("version")))
            tid = f"t_ds_{len(batch_sizes)}"
            return {"task_id": tid, "status": "accepted"}
        if url.endswith("/v1/tasks/t_ds_1"):
            return {"status": "completed", "result": {"dataset_id": "dzh-ops", "version": 3, "file_count": 50}}
        if url.endswith("/v1/tasks/t_ds_2"):
            return {"status": "completed", "result": {"dataset_id": "dzh-ops", "version": 3, "file_count": 47}}
        if url.endswith("/v1/semantic-models/discover?async=true"):
            assert payload is not None
            assert payload["dataset_id"] == "dzh-ops"
            assert payload["version"] == 3
            assert payload["tier"] == "medium"
            assert "Active contracts" in payload["rules"]
            return {"task_id": "t_mod", "status": "accepted"}
        if url.endswith("/v1/tasks/t_mod"):
            return {
                "status": "completed",
                "result": {"model_id": "m_dzh_ops", "tables": [{"name": "tbl_00"}], "relationships": []},
            }
        raise AssertionError(f"Unexpected call: {method} {url}")

    client = ByteGenieClient(
        api_url="https://api.byte-genie.com",
        api_key="bg_test_key",
        poll_interval_s=0.001,
        transport=fake_transport,
    )
    reg = client.register_dataset(dataset_id="dzh-ops", csv_paths=csvs)
    assert batch_sizes == [(50, None), (47, 3)]
    assert reg == {"dataset_id": "dzh-ops", "version": 3, "file_count": 97}

    built = client.build_semantic_model(
        dataset_id="dzh-ops",
        version=3,
        name="dzh_ops",
        rules_text="Active contracts exclude terminated records.",
        tier="medium",
    )
    assert built["model_id"] == "m_dzh_ops"


def test_non_v1_path_rejected() -> None:
    client = ByteGenieClient(api_key="bg_key")
    with pytest.raises(ValueError, match="Only public /v1/\\* endpoints"):
        client._request("GET", "/internal/datasets")


def test_missing_api_key_raises() -> None:
    client = ByteGenieClient(api_key="")
    with pytest.raises(ByteGenieApiError, match="BYTEGENIE_API_KEY"):
        client.get_semantic_model("m1")


def test_plan_bi_query_polling() -> None:
    polls = 0

    def fake_transport(
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        nonlocal polls
        if url.endswith("/v1/bi/plan?async=true"):
            assert payload is not None
            assert payload["sql_target"] == "superset"
            assert payload["tier"] == "small"
            return {"task_id": "abc123", "status": "accepted"}
        if url.endswith("/v1/tasks/abc123"):
            polls += 1
            if polls == 1:
                return {"task_id": "abc123", "status": "running"}
            return {
                "task_id": "abc123",
                "status": "completed",
                "result": {
                    "status": "ready",
                    "model_id": "dzh-v0",
                    "sql": "SELECT COUNT(*) AS cnt FROM dynamics_accounts",
                    "interpretation": "Count accounts",
                    "assumptions": [],
                },
            }
        raise AssertionError(f"Unexpected URL {url}")

    client = ByteGenieClient(api_key="bg_key", poll_interval_s=0.001, transport=fake_transport)
    plan = client.plan_bi_query(model_id="dzh-v0", question="How many accounts exist?", tier="small")
    assert plan.status == "ready"
    assert plan.sql == "SELECT COUNT(*) AS cnt FROM dynamics_accounts"
    assert len(plan.candidate_sql_plans) == 1
    assert plan.candidate_sql_plans[0]["sql"] == "SELECT COUNT(*) AS cnt FROM dynamics_accounts"


def test_plan_bi_query_parses_multiple_candidate_sql_plans() -> None:
    def fake_transport(
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        return {
            "status": "completed",
            "result": {
                "status": "ready",
                "model_id": "dzh-v0",
                "sql": "SELECT COUNT(*) AS cnt FROM invoices_history",
                "interpretation": "Count invoices",
                "assumptions": ["Primary history table."],
                "candidate_sql_plans": [
                    {"rank": 1, "sql": "SELECT COUNT(*) AS cnt FROM invoices_history", "basis": "primary", "assumptions": []},
                    {
                        "rank": 2,
                        "sql": "SELECT COUNT(*) AS cnt FROM invoices_summary",
                        "basis": "sibling_table:invoices_history->invoices_summary",
                        "assumptions": ["Alternative summary table."],
                    },
                ],
            },
        }

    client = ByteGenieClient(api_key="bg_key", poll_interval_s=0.001, transport=fake_transport)
    plan = client.plan_bi_query(model_id="dzh-v0", question="How many invoices?")
    assert len(plan.candidate_sql_plans) == 2
    assert plan.candidate_sql_plans[1]["basis"] == "sibling_table:invoices_history->invoices_summary"
