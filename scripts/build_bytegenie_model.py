#!/usr/bin/env python3
"""Build (or link an existing) ByteGenie semantic model for a benchmark database."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchmarks.registry import get_benchmark_spec
from smbench.bytegenie_client import ByteGenieClient
from smbench.config import MODELS_DIR, load_settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", default="dynamics-zoho-hrstop", help="Benchmark suite name (default: dynamics-zoho-hrstop).")
    parser.add_argument("--db-id", default=None, help="Specific database ID (defaults to suite's default DBs).")
    parser.add_argument(
        "--dataset-id",
        default=None,
        help="Target dataset_id on /v1/bi/datasets (default: <benchmark>-<db_id>).",
    )
    parser.add_argument("--dataset-version", type=int, default=None, help="Explicit dataset version (auto-increments by default).")
    parser.add_argument(
        "--existing-model-id",
        default=None,
        help="Link and verify an already-built ByteGenie semantic model ID instead of re-running discovery.",
    )
    parser.add_argument(
        "--skip-upload",
        action="store_true",
        help="Reuse an already-uploaded dataset_id and version.",
    )
    parser.add_argument(
        "--tier",
        choices=["nano", "small", "medium", "large"],
        default=None,
        help="Optional ByteGenie compute tier (nano, small, medium, large).",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    settings = load_settings()
    spec = get_benchmark_spec(args.benchmark)
    db_ids = [args.db_id] if args.db_id else list(spec.default_databases)

    client = ByteGenieClient(
        api_url=settings.bytegenie_api_url,
        api_key=settings.bytegenie_api_key,
    )

    for db_id in db_ids:
        out_dir = MODELS_DIR / spec.name / db_id
        out_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = out_dir / "bytegenie.json"

        existing_id = args.existing_model_id or settings.bytegenie_model_id
        if existing_id:
            started = time.perf_counter()
            model_meta = client.get_semantic_model(existing_id)
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            manifest = {
                "runner": "bytegenie",
                "benchmark": spec.name,
                "db_id": db_id,
                "model_id": model_meta.get("model_id") or existing_id,
                "reused_existing": True,
                "build_elapsed_ms": round(elapsed_ms, 2),
                "summary": {
                    "table_count": len(model_meta.get("tables") or (model_meta.get("semantic_entities") or {}).get("tables") or []),
                    "relationship_count": len(model_meta.get("relationships") or (model_meta.get("semantic_entities") or {}).get("relationships") or []),
                },
            }
            manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            logging.info("Linked existing ByteGenie semantic model %r -> %s", manifest["model_id"], manifest_path)
            print(json.dumps(manifest, indent=2))
            continue

        dataset_id = args.dataset_id or f"{spec.name}-{db_id}"
        exports_dir = spec.exports_dir(db_id)
        csv_paths = sorted(exports_dir.glob("*.csv"))
        if not args.skip_upload and not csv_paths:
            raise FileNotFoundError(
                f"No exported CSV tables found in {exports_dir}. Run `scripts/setup_benchmark.py --benchmark {spec.name}` first."
            )

        docs_dir = spec.docs_dir(db_id)
        policy_paths = sorted(docs_dir.glob("*.md")) if docs_dir.is_dir() else []
        rules_text = "\n\n".join(p.read_text(encoding="utf-8").strip() for p in policy_paths if p.is_file())

        started = time.perf_counter()
        resolved_version = args.dataset_version
        if not args.skip_upload:
            logging.info("Registering %d CSVs (+ %d policy docs) as dataset_id=%r ...", len(csv_paths), len(policy_paths), dataset_id)
            reg = client.register_dataset(
                dataset_id=dataset_id,
                csv_paths=csv_paths,
                policy_paths=policy_paths,
                version=args.dataset_version,
                context=f"{spec.title} ({db_id})",
            )
            resolved_version = int(reg.get("version", 0))
            logging.info("Uploaded dataset %s version=%d.", dataset_id, resolved_version)
        elif resolved_version is None:
            resolved_version = 0

        model_res = client.build_semantic_model(
            dataset_id=dataset_id,
            version=resolved_version,
            name=f"{spec.name}_{db_id}",
            model_id=f"{spec.name}-{db_id}-v{resolved_version}",
            rules_text=rules_text,
            tier=args.tier,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        usage_meta = model_res.get("usage") if isinstance(model_res.get("usage"), dict) else {}

        manifest = {
            "runner": "bytegenie",
            "benchmark": spec.name,
            "db_id": db_id,
            "dataset_id": dataset_id,
            "dataset_version": resolved_version,
            "model_id": model_res.get("model_id"),
            "tier": args.tier,
            "reused_existing": False,
            "build_elapsed_ms": round(elapsed_ms, 2),
            "compute_ms": usage_meta.get("compute_ms"),
            "build_cost_usd": usage_meta.get("cost_usd"),
            "summary": model_res.get("summary") or {
                "table_count": len(model_res.get("tables") or []),
                "relationship_count": len(model_res.get("relationships") or []),
            },
        }
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        logging.info("Built ByteGenie semantic model %r in %.1fs -> %s", manifest["model_id"], elapsed_ms / 1000.0, manifest_path)
        print(json.dumps(manifest, indent=2))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
