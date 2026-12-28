"""Client for ByteGenie public `/v1` REST API (`BYTEGENIE_API_URL` + `BYTEGENIE_API_KEY`).

Strictly uses public `/v1/*` endpoints:
- `GET  /v1/bi/datasets`
- `POST /v1/bi/datasets?async=true` (automatically batched in chunks of <=50 CSVs on the same `version` when a database has >50 tables)
- `POST /v1/semantic-models/discover?async=true`
- `GET  /v1/semantic-models/{model_id}`
- `POST /v1/bi/plan?async=true`
- `POST /v1/bi/ask?async=true`
- `GET  /v1/tasks/{task_id}`
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)

TransportFn = Callable[[str, str, dict[str, Any] | None, dict[str, str], float], dict[str, Any]]

PENDING_TASK_STATUSES = frozenset({"accepted", "queued", "pending", "running", "started"})
V1_DATASET_UPLOAD_MAX_FILES = 50
V1_DATASET_UPLOAD_MAX_B64_BYTES = 18 * 1024 * 1024  # Keep each POST safely under Cloud Run / proxy 32MB limit


class ByteGenieApiError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class PlannedQueryResult:
    status: str  # "ready" | "solved" | "conditional" | "needs_clarification" | "failed"
    sql: str | None
    interpretation: str | None
    assumptions: list[str]
    questions: list[str]
    elapsed_ms: float
    error: str | None = None
    candidate_sql_plans: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    fragment_sqls: list[str] = field(default_factory=list)
    answer_rows: list[tuple[Any, ...]] | None = None


class ByteGenieClient:
    """Public `/v1` ByteGenie REST client."""

    def __init__(
        self,
        *,
        api_url: str = "https://api.byte-genie.com",
        api_key: str = "",
        timeout_s: float = 120.0,
        poll_interval_s: float = 1.0,
        poll_timeout_s: float = 3600.0,
        transport: TransportFn | None = None,
    ) -> None:
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key.strip()
        self.timeout_s = timeout_s
        self.poll_interval_s = poll_interval_s
        self.poll_timeout_s = poll_timeout_s
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise ByteGenieApiError("BYTEGENIE_API_KEY is required in .env")
        return {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "X-API-Key": self.api_key,
        }

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        if not path.startswith("/v1/"):
            raise ValueError(f"Only public /v1/* endpoints are allowed, got {path!r}")
        full_url = f"{self.api_url}{path}"
        headers = self._headers()
        if payload is not None:
            headers["Content-Type"] = "application/json"
        effective_timeout = self.timeout_s if timeout_s is None else timeout_s
        if self._transport is not None:
            return self._transport(method, full_url, payload, headers, effective_timeout)

        body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
        last_conn_err: Exception | None = None
        raw_text = ""
        for attempt in range(2):
            req = Request(full_url, data=body_bytes, headers=headers, method=method)
            try:
                with urlopen(req, timeout=effective_timeout) as resp:
                    raw_text = resp.read().decode("utf-8", errors="replace")
                last_conn_err = None
                break
            except HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:1000]
                raise ByteGenieApiError(
                    f"HTTP {exc.code} from {full_url}: {detail}",
                    status_code=exc.code,
                ) from exc
            except (http.client.RemoteDisconnected, ConnectionResetError) as exc:
                last_conn_err = exc
                if attempt == 0:
                    time.sleep(0.5)
                    continue
            except (URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
                reason = getattr(exc, "reason", exc)
                raise ByteGenieApiError(f"HTTP request to {full_url} failed: {reason}") from exc
        if last_conn_err is not None:
            raise ByteGenieApiError(f"HTTP request to {full_url} failed: {last_conn_err}") from last_conn_err

        try:
            data = json.loads(raw_text) if raw_text else {}
        except ValueError as exc:
            raise ByteGenieApiError(f"Non-JSON response from {full_url}: {raw_text[:300]}") from exc
        if not isinstance(data, dict):
            raise ByteGenieApiError(f"Expected JSON object from {full_url}, got {type(data).__name__}")
        return data

    def _poll_v1_task(self, initial: dict[str, Any], *, label: str) -> dict[str, Any]:
        task_id = str(initial.get("task_id") or "").strip()
        status = str(initial.get("status") or "").lower()
        if status == "completed" and isinstance(initial.get("result"), dict):
            return initial["result"]
        if not task_id or (status == "completed" and "result" not in initial):
            return initial

        deadline = time.monotonic() + self.poll_timeout_s
        delay = self.poll_interval_s
        current = initial
        while str(current.get("status") or "").lower() in PENDING_TASK_STATUSES:
            if time.monotonic() >= deadline:
                raise ByteGenieApiError(f"{label} (task_id={task_id}) timed out after {self.poll_timeout_s:.0f}s")
            time.sleep(delay)
            delay = min(delay * 1.35, 5.0)
            try:
                current = self._request("GET", f"/v1/tasks/{quote(task_id, safe='')}")
            except ByteGenieApiError as exc:
                if exc.status_code in {401, 403, 404}:
                    raise
                logger.warning("Transient poll error for %s (%s); retrying ...", task_id, exc)

        final_status = str(current.get("status") or "").lower()
        if final_status in {"failed", "error", "cancelled"}:
            err = current.get("error") or current.get("detail") or current.get("message") or current
            raise ByteGenieApiError(f"{label} failed: {err}")
        if isinstance(current.get("result"), dict):
            return current["result"]
        return current

    @staticmethod
    def _encode_csv_files(csv_paths: list[Path]) -> list[dict[str, Any]]:
        encoded = []
        for path in sorted(csv_paths):
            raw = path.read_bytes()
            if not raw:
                continue
            encoded.append(
                {
                    "name": path.name,
                    "content_base64": base64.b64encode(raw).decode("ascii"),
                    "content_type": "text/csv",
                }
            )
        if not encoded:
            raise ValueError("No non-empty CSV files found to upload.")
        return encoded

    def list_datasets(self) -> dict[str, Any]:
        return self._request("GET", "/v1/bi/datasets")

    def register_dataset(
        self,
        *,
        dataset_id: str,
        csv_paths: list[Path],
        policy_paths: list[Path] | None = None,
        version: int | None = None,
        context: str = "",
    ) -> dict[str, Any]:
        """Upload CSV tables via `POST /v1/bi/datasets?async=true` (chunking <=50 files onto the same version)."""
        del policy_paths  # Business rules are passed directly via `rules` in `/v1/semantic-models/discover`
        files_payload = self._encode_csv_files(csv_paths)
        total_uploaded = 0
        resolved_version = version

        batches: list[list[dict[str, Any]]] = []
        cur_batch: list[dict[str, Any]] = []
        cur_bytes = 0
        for item in files_payload:
            item_bytes = len(item["content_base64"])
            if cur_batch and (
                len(cur_batch) >= V1_DATASET_UPLOAD_MAX_FILES
                or cur_bytes + item_bytes > V1_DATASET_UPLOAD_MAX_B64_BYTES
            ):
                batches.append(cur_batch)
                cur_batch = []
                cur_bytes = 0
            cur_batch.append(item)
            cur_bytes += item_bytes
        if cur_batch:
            batches.append(cur_batch)

        seen = 0
        for batch_idx, batch in enumerate(batches):
            v1_payload: dict[str, Any] = {
                "dataset_id": dataset_id,
                "context": context[:4000] if batch_idx == 0 else "",
                "files": batch,
            }
            if resolved_version is not None:
                v1_payload["version"] = resolved_version

            logger.info(
                "Uploading dataset batch %d/%d (%d files, %d..%d / %d) to /v1/bi/datasets (dataset_id=%s, version=%s) ...",
                batch_idx + 1,
                len(batches),
                len(batch),
                seen + 1,
                seen + len(batch),
                len(files_payload),
                dataset_id,
                resolved_version if resolved_version is not None else "auto",
            )
            seen += len(batch)
            initial = self._request("POST", "/v1/bi/datasets?async=true", v1_payload, timeout_s=300.0)
            res = self._poll_v1_task(initial, label="ByteGenie dataset upload")
            if resolved_version is None:
                resolved_version = int(res.get("version", 0))
            total_uploaded += int(res.get("file_count", len(batch)))

        return {
            "dataset_id": dataset_id,
            "version": resolved_version if resolved_version is not None else 0,
            "file_count": total_uploaded,
        }

    def build_semantic_model(
        self,
        *,
        dataset_id: str,
        version: int,
        name: str,
        model_id: str | None = None,
        rules_text: str = "",
        tier: str | None = None,
    ) -> dict[str, Any]:
        """Discover and publish a ByteGenie semantic model via `POST /v1/semantic-models/discover?async=true`."""
        del model_id  # Public `/v1/semantic-models/discover` assigns and returns `model_id`
        discover_payload: dict[str, Any] = {
            "name": name,
            "dataset_id": dataset_id,
            "version": version,
            "rules": rules_text[:16384],
        }
        if tier:
            discover_payload["tier"] = tier

        initial = self._request(
            "POST",
            "/v1/semantic-models/discover?async=true",
            discover_payload,
            timeout_s=300.0,
        )
        return self._poll_v1_task(initial, label="ByteGenie semantic model discovery")

    def get_semantic_model(self, model_id: str) -> dict[str, Any]:
        clean = model_id.strip()
        return self._request("GET", f"/v1/semantic-models/{quote(clean, safe='')}")

    def plan_bi_query(
        self,
        *,
        model_id: str,
        question: str,
        allow_assumptions: bool = True,
        sql_target: str = "superset",
        tier: str | None = None,
        execution_mode: str | None = None,
    ) -> PlannedQueryResult:
        """Compile a natural-language BI question into a verified SQL plan via `POST /v1/bi/plan?async=true`."""
        started = time.perf_counter()
        payload: dict[str, Any] = {
            "model_id": model_id.strip(),
            "question": question.strip(),
            "allow_assumptions": allow_assumptions,
            "sql_target": sql_target,
        }
        if tier:
            payload["tier"] = tier
        if execution_mode:
            payload["execution_mode"] = execution_mode

        res: dict[str, Any] = {}
        for poll_attempt in range(3):
            attempt_started = time.perf_counter()
            try:
                initial = self._request("POST", "/v1/bi/plan?async=true", payload)
                res = self._poll_v1_task(initial, label="ByteGenie BI plan")
                break
            except ByteGenieApiError as exc:
                attempt_s = time.perf_counter() - attempt_started
                err_low = str(exc).lower()
                if poll_attempt < 2 and (
                    (exc.status_code == 404 and "task not found" in err_low)
                    or ("analysis could not be completed" in err_low and attempt_s < 35.0)
                ):
                    logger.warning("Transient BI plan error (%.1fs: %s); backing off and retrying ...", attempt_s, exc)
                    time.sleep(5.0 * (poll_attempt + 1))
                    continue
                elapsed = (time.perf_counter() - started) * 1000.0
                return PlannedQueryResult(
                    status="failed",
                    sql=None,
                    interpretation=None,
                    assumptions=[],
                    questions=[],
                    elapsed_ms=elapsed,
                    error=str(exc),
                )

        elapsed = (time.perf_counter() - started) * 1000.0
        status = str(res.get("status") or "failed")
        sql = res.get("sql")
        clean_sql = str(sql).strip() if isinstance(sql, str) and sql.strip() else None
        raw_cands = res.get("candidate_sql_plans")
        parsed_cands: list[dict[str, Any]] = []
        if isinstance(raw_cands, list):
            for idx, item in enumerate(raw_cands, 1):
                if isinstance(item, dict) and isinstance(item.get("sql"), str) and item["sql"].strip():
                    parsed_cands.append(
                        {
                            "rank": int(item.get("rank") or idx),
                            "sql": item["sql"].strip(),
                            "basis": str(item.get("basis") or "alternative"),
                            "assumptions": [str(a) for a in (item.get("assumptions") or ())],
                        }
                    )
        if not parsed_cands and clean_sql:
            parsed_cands = [
                {
                    "rank": 1,
                    "sql": clean_sql,
                    "basis": "primary",
                    "assumptions": [str(a) for a in (res.get("assumptions") or [])],
                }
            ]
        raw_usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
        return PlannedQueryResult(
            status=status,
            sql=clean_sql,
            interpretation=res.get("interpretation"),
            assumptions=[str(a) for a in (res.get("assumptions") or [])],
            questions=[str(q) for q in (res.get("questions") or [])],
            elapsed_ms=elapsed,
            error=res.get("error"),
            candidate_sql_plans=parsed_cands,
            usage=dict(raw_usage),
        )

    def ask_bi_query(
        self,
        *,
        model_id: str,
        question: str,
        allow_assumptions: bool = True,
        sql_target: str = "superset",
        tier: str | None = None,
        execution_mode: str | None = None,
    ) -> PlannedQueryResult:
        """Execute a natural-language BI question via `POST /v1/bi/ask?async=true`."""
        started = time.perf_counter()
        payload: dict[str, Any] = {
            "model_id": model_id.strip(),
            "question": question.strip(),
            "allow_assumptions": allow_assumptions,
            "include_sql": True,
            "include_details": False,
            "sql_target": sql_target,
            "dashboard_mode": False,
        }
        if tier:
            payload["tier"] = tier
        if execution_mode:
            payload["execution_mode"] = execution_mode

        try:
            initial = self._request("POST", "/v1/bi/ask?async=true", payload)
            res = self._poll_v1_task(initial, label="ByteGenie BI ask")
        except ByteGenieApiError as exc:
            elapsed = (time.perf_counter() - started) * 1000.0
            return PlannedQueryResult(
                status="failed",
                sql=None,
                interpretation=None,
                assumptions=[],
                questions=[],
                elapsed_ms=elapsed,
                error=str(exc),
            )

        elapsed = (time.perf_counter() - started) * 1000.0
        status = str(res.get("status") or "failed")
        raw_usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}

        sql_info = res.get("sql")
        single_sql: str | None = None
        frag_sqls: list[str] = []
        if isinstance(sql_info, dict):
            stmt = sql_info.get("statement")
            if isinstance(stmt, dict) and isinstance(stmt.get("query"), str) and stmt["query"].strip():
                single_sql = stmt["query"].strip()
            for item in sql_info.get("fragment_statements") or ():
                if isinstance(item, dict) and isinstance(item.get("query"), str) and item["query"].strip():
                    frag_sqls.append(item["query"].strip())
        elif isinstance(sql_info, str) and sql_info.strip():
            single_sql = sql_info.strip()

        extracted_rows: list[tuple[Any, ...]] | None = None
        raw_answers = res.get("answers")
        if isinstance(raw_answers, list) and raw_answers:
            first = raw_answers[0]
            if isinstance(first, dict) and first.get("kind") == "table" and isinstance(first.get("rows"), list):
                extracted_rows = [
                    tuple(row_dict.values())
                    for row_dict in first["rows"]
                    if isinstance(row_dict, dict)
                ]
            elif all(isinstance(a, dict) and a.get("kind") == "value" for a in raw_answers):
                extracted_rows = [tuple(a.get("value") for a in raw_answers)]

        cands = (
            [{"rank": 1, "sql": single_sql, "basis": "primary", "assumptions": [str(a) for a in (res.get("assumptions") or [])]}]
            if single_sql
            else []
        )
        return PlannedQueryResult(
            status="ready" if status in {"ready", "solved", "conditional"} else status,
            sql=single_sql,
            interpretation=res.get("interpretation"),
            assumptions=[str(a) for a in (res.get("assumptions") or [])],
            questions=[str(q) for q in (res.get("questions") or [])],
            elapsed_ms=elapsed,
            error=res.get("error"),
            candidate_sql_plans=cands,
            usage=dict(raw_usage),
            fragment_sqls=frag_sqls,
            answer_rows=extracted_rows,
        )
