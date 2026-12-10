#!/usr/bin/env python3
"""Sync manual client deletions in a preparation package, regenerate lists, verify, and optionally zip."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from build_package import (
    AUDIT_DIRECTORY,
    MANIFEST_NAME,
    normalized_item,
    normalized_knowledge_points,
    write_client_review,
    write_decision_lists,
    write_knowledge_points,
    write_summary,
    write_tree_map,
)
from package_common import expand_triage, load_json_object, load_jsonl, load_triage, long_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Detect files manually removed from a preparation package by the client, "
            "record them as withheld_by_client, regenerate lists/workbook/manifest, "
            "and run verify_package.py (optionally creating a clean UTF-8 ZIP)."
        )
    )
    parser.add_argument("package", help="Existing preparation package directory (e.g. 02_初筛包)")
    parser.add_argument("--company", default=None, help="Client name shown on 客户确认表.xlsx (optional)")
    parser.add_argument("--extract-status", help="Optional extract-status.json forwarded to verify_package.py")
    parser.add_argument("--mail-candidates", help="Optional mail-candidates.jsonl forwarded to verify_package.py")
    parser.add_argument("--accept-attachment-gaps", help="Optional reason forwarded to verify_package.py")
    parser.add_argument(
        "--zip",
        nargs="?",
        const="",
        default=None,
        help="After verification passes, create a clean UTF-8 ZIP (default: <package>.zip)",
    )
    return parser.parse_args()


def sync_deletions(package: Path, company: str | None = None) -> dict[str, Any]:
    package = package.expanduser().resolve()
    manifest_path = package / MANIFEST_NAME
    inventory_path = package / AUDIT_DIRECTORY / "inventory.json"
    triage_path = package / AUDIT_DIRECTORY / "triage-results.json"
    points_path = package / "C-知识点" / "knowledge-points.jsonl"

    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest: {manifest_path}")
    if not inventory_path.is_file() or not triage_path.is_file():
        raise FileNotFoundError("Missing audit inventory.json or triage-results.json")

    manifest = load_json_object(manifest_path)
    inventory = load_json_object(inventory_path)
    inventory_items = {item["item_id"]: item for item in inventory.get("items", [])}
    header, raw_items = load_triage(triage_path)
    raw_items, problems = expand_triage(header, raw_items, list(inventory_items.values()))
    if problems:
        raise ValueError(problems[0])

    warnings: list[str] = list(manifest.get("warnings") or [])
    triage_items: dict[str, dict[str, Any]] = {}
    for raw in raw_items:
        item = normalized_item(raw, warnings)
        triage_items[item["item_id"]] = item

    points = normalized_knowledge_points(load_jsonl(points_path)) if points_path.is_file() else []
    records: list[dict[str, Any]] = list(manifest.get("assets") or [])

    removed_files: list[str] = []
    removed_ids: set[str] = set()
    for record in records:
        if record.get("copy_status") != "copied":
            continue
        rel = record.get("path")
        if not rel or not Path(long_path(package / str(rel))).is_file():
            record["copy_status"] = "withheld_by_client"
            record["path"] = None
            record["output_hash"] = None
            record["verification_status"] = None
            record["importable"] = False
            record["usable_as_fact"] = False
            removed_ids.add(str(record.get("item_id")))
            removed_files.append(str(record.get("source_relpath") or record.get("display_name") or record.get("item_id")))

    # If a duplicate's primary copy was removed by the client, mark the duplicate withheld too.
    for record in records:
        if record.get("copy_status") == "duplicate" and str(record.get("duplicate_of")) in removed_ids:
            record["copy_status"] = "withheld_by_client"
            record["importable"] = False
            record["usable_as_fact"] = False

    # Re-write all generated lists and the client workbook in place.
    for directory in ("A-原文保留", "B-待清理", "C-知识点", "D-待定", "E-排除"):
        (package / directory).mkdir(parents=True, exist_ok=True)

    generated: list[str] = []
    write_decision_lists(package, records, triage_items, generated)
    write_knowledge_points(package, points, generated)
    effective_company = company if company is not None else str(manifest.get("company") or "")
    review_count = write_client_review(package, records, triage_items, points, effective_company, generated)
    write_summary(package, records, points, inventory, review_count, generated)
    write_tree_map(package, records, generated)

    manifest["assets"] = records
    manifest["generated_files"] = generated
    manifest["client_review_count"] = review_count
    manifest["company"] = effective_company
    manifest["finalized_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    manifest["client_deleted_count"] = len(removed_files)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    statuses = Counter(str(r.get("copy_status")) for r in records)
    return {
        "package": str(package),
        "client_deleted_count": len(removed_files),
        "client_deleted_files": removed_files,
        "copy_status": dict(statuses),
        "client_review_count": review_count,
    }


def main() -> int:
    args = parse_args()
    package = Path(args.package).expanduser().resolve()
    try:
        summary = sync_deletions(package, company=args.company)
    except Exception as exc:
        print(json.dumps({"finalized": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    verify_script = Path(__file__).resolve().with_name("verify_package.py")
    cmd = [sys.executable, "-B", str(verify_script), str(package)]
    if args.extract_status:
        cmd += ["--extract-status", args.extract_status]
    if args.mail_candidates:
        cmd += ["--mail-candidates", args.mail_candidates]
    if args.accept_attachment_gaps:
        cmd += ["--accept-attachment-gaps", args.accept_attachment_gaps]
    if args.zip is not None:
        cmd.append("--zip")
        if args.zip:
            cmd.append(args.zip)

    completed = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    verify_out: dict[str, Any] = {}
    try:
        verify_out = json.loads(completed.stdout) if completed.stdout.strip() else {}
    except json.JSONDecodeError:
        verify_out = {"raw_stdout": completed.stdout, "raw_stderr": completed.stderr}

    result = {
        "finalized": completed.returncode == 0 and verify_out.get("verified") is True,
        **summary,
        "verification": verify_out,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
