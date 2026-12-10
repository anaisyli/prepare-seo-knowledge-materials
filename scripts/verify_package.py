#!/usr/bin/env python3
"""Refuse to call a package finished unless its files and records agree."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import zipfile
from xml.etree import ElementTree as ET
from pathlib import Path
from typing import Any

from client_review import WORKBOOK_NAME, read_review_rows
from archive_build_artifacts import REASON, is_build_artifact
from package_common import (
    AUDIT_DIRECTORY,
    MANIFEST_NAME,
    SCOPES,
    expand_triage,
    is_restricted,
    is_system_file,
    load_jsonl,
    load_json_object,
    load_triage,
    long_path,
    plain_path,
    sha256_file,
    usable_as_fact,
)


FINANCE_NAME = re.compile(r"(?i)收汇|发票|invoice|合同|contract|工资|银行|外汇|对账|账户")
EXACT_LOCATOR = re.compile(r"(?i)\b[A-Z]{1,3}\d*:[A-Z]{1,3}\d*\b|\b[A-Z]{1,3}\d+\b|第\s*\d|page\s*\d|slide\s*\d|para\s*\d|paragraph\s*\d")
PRICE_VALUE = re.compile(r"(?i)[$￥¥€]\s?\d|\d\s?(美元|美金|元)|\d\s?(usd|rmb|cny|eur)\b|\b(usd|rmb|cny)\s?\d")
CASE_ENTRY = re.compile(r"(?i)案例|case|客户|testimonial")
NON_BLOCKING_C_REASON = re.compile(
    r"(?i)^(personal_editor_metadata|editor_metadata|author_metadata|document_properties|"
    r"price_language_omitted|qualitative_price_language|inconsistent_specs_omitted|"
    r"document_identifiers_and_contact_details_omitted|document_identifiers|"
    r"certification_scope_pending|pending_client_review)$"
)
LOCAL_PATH_PATTERN = re.compile(r"file:///|(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
UNREADABLE_STATES = {"failed", "needs_ocr", "needs_pdf_reader", "unsupported"}
COPIED_STATES = {"copied"}
RECORD_ONLY_STATES = {
    "not_copied_restricted",
    "not_copied_omitted",
    "withheld_by_client",
    "not_persisted",
    "duplicate",
    "redundant_archive",
}


WHOLE_ITEM = {"整份文件", "整张图", "全文", "whole file", "整个文件夹"}


def package_files(package: Path) -> set[str]:
    root = long_path(package, always=True)
    found = set()
    for current, dirnames, names in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != "__MACOSX" and not is_system_file(d)]
        folder = os.path.relpath(current, root)
        for name in names:
            if is_system_file(name):
                continue
            relative = Path(folder, name).as_posix() if folder != "." else name
            if relative.split("/")[0] != AUDIT_DIRECTORY:
                found.add(relative)
    return found


def check_coverage(
    inventory_ids: set[str], triage_ids: set[str], errors: list[str]
) -> None:
    for item_id in sorted(inventory_ids - triage_ids):
        errors.append(f"No decision for inventory item: {item_id}")
    for item_id in sorted(triage_ids - inventory_ids):
        errors.append(f"Decision for unknown item: {item_id}")


def check_assets(package: Path, assets: list[dict[str, Any]], errors: list[str]) -> set[str]:
    listed: set[str] = set()
    for asset in assets:
        item_id = asset.get("item_id")
        status = asset.get("copy_status")
        path = asset.get("path")
        if status in COPIED_STATES:
            target = package / str(path)
            if not path or not Path(long_path(target)).is_file():
                errors.append(f"Listed file is not in the package: {item_id}")
                continue
            listed.add(str(path))
            expected = asset.get("source_hash")
            if expected and sha256_file(target).casefold() != str(expected).casefold():
                errors.append(f"Copied file differs from its source: {item_id}")
        elif status not in RECORD_ONLY_STATES:
            errors.append(f"Item was not placed ({status}): {item_id}")
    # A ZIP left out because its files are already here needs every one of them kept.
    hashes = {str(asset.get("source_hash")).casefold() for asset in assets
              if asset.get("copy_status") == "copied" and asset.get("path") in listed}
    for asset in assets:
        if asset.get("copy_status") != "redundant_archive":
            continue
        members = asset.get("archive_member_hashes")
        if asset.get("asset_kind") != "archive" or asset.get("path") or not isinstance(members, list) or not members:
            errors.append(f"Invalid redundant archive record: {asset.get('item_id')}")
        elif any(str(member).casefold() not in hashes for member in members):
            errors.append(f"Archive has a member without a retained copy: {asset.get('item_id')}")
    return listed


def check_archive_expansion(package: Path, manifest: dict[str, Any], errors: list[str]) -> set[str]:
    """Check archive members unpacked into an earlier package, without making them facts.

    New runs screen unpacked archives as a supplementary package instead; this keeps
    packages built the earlier way verifiable.
    """
    listed: set[str] = set()
    assets = {str(asset.get("item_id")): asset for asset in manifest.get("assets", [])}
    for expansion in manifest.get("archive_expansions", []):
        parent = assets.get(str(expansion.get("parent_id")))
        if not parent or parent.get("asset_kind") != "archive" or parent.get("source_hash") != expansion.get("archive_hash"):
            errors.append(f"Archive expansion has an invalid source: {expansion.get('parent_id')}")
            continue
        for member in expansion.get("files", []):
            relative = str(member.get("path") or "")
            parts = relative.split("/")
            decision = member.get("decision", "D")
            expected_folder = {"D": "D-待定", "E": "E-排除"}.get(decision)
            if len(parts) < 3 or not expected_folder or parts[:2] != [expected_folder, "压缩包解压资料"] or any(part in {"", ".", ".."} or "\\" in part for part in parts):
                errors.append(f"Invalid archive member path: {relative}")
                continue
            if relative in listed:
                errors.append(f"Duplicate archive member path: {relative}")
                continue
            target = package / relative
            if not Path(long_path(target)).is_file():
                errors.append(f"Archive member missing: {relative}")
            elif not member.get("sha256") or sha256_file(target) != member["sha256"]:
                errors.append(f"Archive member differs: {relative}")
            elif decision == "E":
                # Thumbs.db and the like are noise by name; build outputs are checked by header.
                valid = bool(member.get("reason")) and (
                    is_system_file(Path(relative).name)
                    or (member.get("reason") == REASON and is_build_artifact(target, relative))
                )
                if not valid:
                    errors.append(f"Archive member exclusion lacks binary-format evidence: {relative}")
            listed.add(relative)
    return listed


def check_rules(
    assets: list[dict[str, Any]],
    triage_items: dict[str, dict[str, Any]],
    extraction: dict[str, Any],
    include_restricted: bool,
    mail_ids: set[str],
    errors: list[str],
    supplied_for_publication: bool = False,
) -> None:
    for asset in assets:
        item_id = str(asset.get("item_id"))
        item = triage_items.get(item_id)
        if item is None:
            continue
        decision = item.get("decision")
        restricted = is_restricted(item)

        if asset.get("usable_as_fact") and not usable_as_fact(item):
            errors.append(f"Marked usable as a company fact wrongly: {item_id}")
        if asset.get("importable") and decision != "A":
            errors.append(f"Only A items may be importable: {item_id}")
        if restricted and asset.get("path") and not include_restricted:
            errors.append(f"Restricted item was copied: {item_id}")
        if asset.get("copy_status") == "not_copied_omitted" and decision not in {"C", "E"}:
            errors.append(f"Only C and E items may omit original files: {item_id}")
        if item.get("restricted") is True and item.get("resource_type") != "finance":
            errors.append(f"Only finance items may be restricted: {item_id}")
        status = extraction.get(item_id) or {}
        if (
            item.get("resource_type") == "finance"
            and status.get("product_signal")
            and status.get("embedded_media")
            and item.get("no_product_rows") is not True
        ):
            errors.append(f"Workbook with product images marked as finance: {item_id}")
        name = str(asset.get("display_name") or "")
        if decision in {"A", "B"} and FINANCE_NAME.search(name):
            errors.append(f"Finance-named file kept as {decision}: {item_id}")
        if decision == "B":
            locators = [
                str(locator)
                for action in item.get("actions", [])
                for locator in action.get("locators", [])
            ]
            if not any(EXACT_LOCATOR.search(locator) for locator in locators):
                errors.append(f"B item has no exact removal location: {item_id}")
        if (
            decision in {"A", "B"}
            and status.get("case_signal")
            and not (supplied_for_publication or item.get("supplied_for_publication") is True)
        ):
            entries = item.get("client_review_items", [])
            if not item.get("pending_client_review") or not any(
                CASE_ENTRY.search(str(entry.get("summary"))) for entry in entries
            ):
                errors.append(f"Customer cases not sent for client review: {item_id}")
        if (
            item.get("pending_client_review") is True
            and item.get("pending_scope") != "part"
            and item.get("client_review_items")
            and all(
                entry.get("location") and entry.get("location") not in WHOLE_ITEM
                for entry in item["client_review_items"]
            )
        ):
            errors.append(f"Only part of the file awaits the client, use pending_scope: {item_id}")
        if (
            decision == "E"
            and item.get("resource_type") == "pricing"
            and (status.get("product_signal") or status.get("embedded_media"))
        ):
            errors.append(f"Quotation with product content excluded as pricing: {item_id}")
        if (
            decision == "E"
            and item_id in mail_ids
            and item.get("mail_review") not in {"full", "candidates"}
        ):
            errors.append(f"Email excluded without reviewing its content: {item_id}")
        if decision == "E" and not [c for c in item.get("reason_codes", []) if c not in {"E", ""}]:
            errors.append(f"E item has no real reason code: {item_id}")
        if decision == "C":
            reasons = [str(c).strip() for c in item.get("reason_codes", []) if str(c).strip()]
            if reasons and all(NON_BLOCKING_C_REASON.match(code) for code in reasons):
                errors.append(
                    f"Downgraded to C without a real retention blocker (keep as A, with pending_client_review if needed): {item_id}"
                )
        if (
            decision == "A"
            and asset.get("asset_kind") in {"video", "audio"}
            and asset.get("parent_id")
            and item.get("transcript_read") is not True
        ):
            errors.append(f"Video or audio from an email kept as A before anyone heard it: {item_id}")
        if decision in {"A", "B", "C", "E"} and item.get("content_read") is not True:
            errors.append(f"Decided {decision} without reading the content: {item_id}")
        state = (extraction.get(item_id) or {}).get("status")
        # A system file such as Thumbs.db has no content to read; excluding it needs no reader.
        system_noise = decision == "E" and is_system_file(str(asset.get("display_name") or ""))
        if decision in {"A", "B", "C", "E"} and state in UNREADABLE_STATES and not system_noise:
            errors.append(f"Decided {decision} but extraction status is {state}: {item_id}")


def check_points(
    points: list[dict[str, Any]],
    triage_items: dict[str, dict[str, Any]],
    mail_ids: set[str],
    candidates: dict[str, set[str]] | None,
    errors: list[str],
) -> None:
    for point in points:
        knowledge_id = point.get("knowledge_id")
        if PRICE_VALUE.search(str(point.get("knowledge_point"))):
            errors.append(f"Knowledge point contains a price: {knowledge_id}")
        source = point.get("source_id")
        if candidates is not None and source in mail_ids:
            if str(point.get("locator")) not in candidates.get(source, set()):
                errors.append(f"Knowledge point location is not a company message: {knowledge_id}")
        if point.get("source_id") not in triage_items:
            errors.append(f"Knowledge point has an unknown source: {knowledge_id}")
        if not point.get("locator"):
            errors.append(f"Knowledge point has no locator: {knowledge_id}")
        if point.get("scope") not in SCOPES:
            errors.append(f"Knowledge point has no valid scope: {knowledge_id}")
        if point.get("scope") == "general" and point.get("source_id") in mail_ids:
            errors.append(f"Point from one email cannot be general: {knowledge_id}")
        if point.get("usable_as_fact") and point.get("pending_client_review"):
            errors.append(f"Knowledge point awaiting the client marked as fact: {knowledge_id}")
        source = triage_items.get(point.get("source_id")) or {}
        if source.get("resource_type") == "competitor":
            errors.append(f"Knowledge point taken from competitor material: {knowledge_id}")


def check_local_paths(package: Path, generated_files: list[str], errors: list[str]) -> None:
    """Check generated lists only; source copies are allowed to mention paths."""
    for relative in [*sorted(generated_files), MANIFEST_NAME]:
        if not (package / relative).is_file():
            continue
        path = package / relative
        if path.suffix.casefold() == ".xlsx":
            with zipfile.ZipFile(long_path(path)) as workbook:
                parts = []
                for name in workbook.namelist():
                    if not name.endswith((".xml", ".rels")):
                        continue
                    xml = workbook.read(name).decode("utf-8", errors="replace")
                    if name == "xl/workbook.xml":
                        root = ET.fromstring(xml)
                        # Excel adds its last-save directory after the client answers.
                        # Preserve that returned workbook; inspect visible text and links.
                        for parent in root.iter():
                            for child in list(parent):
                                if child.tag == "{http://schemas.microsoft.com/office/spreadsheetml/2010/11/ac}absPath":
                                    parent.remove(child)
                        xml = ET.tostring(root, encoding="unicode")
                    parts.append(xml)
                text = "\n".join(parts)
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
        if LOCAL_PATH_PATTERN.search(text):
            errors.append(f"Local machine path in {relative}")


def check_client_review(
    package: Path,
    assets: list[dict[str, Any]],
    points: list[dict[str, Any]],
    errors: list[str],
) -> None:
    """Everything awaiting the client must appear in the workbook, with a real sentence."""
    path = package / WORKBOOK_NAME
    if not path.is_file():
        errors.append("Client review workbook is missing")
        return
    rows = read_review_rows(path)
    listed = {str(row["id"]).split("#")[0] for row in rows}
    # The same file in two folders is asked once, under either copy.
    content = {str(a["item_id"]): str(a.get("source_hash") or a["item_id"]) for a in assets}
    listed_content = {content.get(item_id, item_id) for item_id in listed}
    for asset in assets:
        group = asset.get("review_group")
        if asset.get("pending_client_review") and group:
            if f"folder:{group}" not in listed:
                errors.append(f"Folder awaiting the client but not in the workbook: {group}")
        elif asset.get("pending_client_review") and asset.get("copy_status") != "duplicate":
            if content[str(asset["item_id"])] not in listed_content:
                errors.append(f"Awaiting the client but not in the workbook: {asset['item_id']}")
    for point in points:
        if point.get("pending_client_review") and str(point.get("knowledge_id")) not in listed:
            errors.append(f"Awaiting the client but not in the workbook: {point.get('knowledge_id')}")
    for row in rows:
        if not row["summary"].strip() or not row["question"].strip():
            errors.append(f"Workbook row has no summary or question: {row['id']}")


def verify(
    package: Path,
    extract_status: Path | None,
    gap_reason: str | None,
    mail_candidates: Path | None = None,
) -> dict[str, Any]:
    errors: list[str] = []
    manifest = load_json_object(package / MANIFEST_NAME)
    assets = manifest.get("assets", [])
    inventory = load_json_object(package / AUDIT_DIRECTORY / "inventory.json")
    header, raw_items = load_triage(package / AUDIT_DIRECTORY / "triage-results.json")
    raw_items, problems = expand_triage(header, raw_items, inventory.get("items", []))
    errors.extend(problems)
    triage_items = {item["item_id"]: item for item in raw_items}
    inventory_ids = {item["item_id"] for item in inventory.get("items", [])}

    if (header.get("scope_confirmation") or {}).get("confirmed") is not True:
        errors.append("Scope confirmation is missing")
    check_coverage(inventory_ids, set(triage_items), errors)

    listed = check_assets(package, assets, errors)
    listed.update(check_archive_expansion(package, manifest, errors))
    files = package_files(package)
    expected = listed | set(manifest.get("generated_files", [])) | {MANIFEST_NAME}
    for relative in sorted(files - expected):
        errors.append(f"File in package but not in manifest: {relative}")

    extraction: dict[str, Any] = {}
    if extract_status:
        extraction = load_json_object(extract_status).get("items", {})
    mail_ids = {item["item_id"] for item in inventory.get("items", []) if item.get("is_mail")}
    check_rules(
        assets,
        triage_items,
        extraction,
        manifest.get("include_restricted") is True,
        mail_ids,
        errors,
        supplied_for_publication=header.get("supplied_for_publication") is True,
    )

    points_path = package / "C-知识点" / "knowledge-points.jsonl"
    points = load_jsonl(points_path) if points_path.exists() else []
    candidates = None
    if mail_candidates:
        candidates = {}
        for row in load_jsonl(mail_candidates):
            candidates.setdefault(row["item_id"], set()).add(row["locator"])
        # Short messages hold no candidate sentence but can still hold a fact.
        messages = mail_candidates.with_name("mail-messages.json")
        if messages.exists():
            for item_id, headings in load_json_object(messages).items():
                candidates.setdefault(item_id, set()).update(headings)
    check_points(points, triage_items, mail_ids, candidates, errors)
    check_local_paths(package, manifest.get("generated_files", []), errors)
    check_client_review(package, assets, points, errors)

    missing = manifest.get("missing_attachments", [])
    gaps = manifest.get("attachment_export_gaps", [])
    unverified = manifest.get("attachment_unverified", [])
    if (missing or gaps) and not gap_reason:
        errors.append(
            f"Attachments incomplete: {len(missing)} not saved, "
            f"{len(gaps)} emails exported without attachments"
        )
    if unverified and not gap_reason:
        errors.append(
            f"Cannot confirm attachments: {len(unverified)} emails have no mail manifest"
        )

    result = {
        "verified": not errors,
        "item_count": len(assets),
        "files_in_package": len(listed),
        "knowledge_point_count": len(points),
        "attachment_gap_accepted": gap_reason if (missing or gaps or unverified) else None,
        "error_count": len(errors),
        "errors": errors[:200],
    }
    (package / AUDIT_DIRECTORY / "校验结果.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result


def write_utf8_zip(package: Path, zip_path: Path) -> int:
    """Create a cross-platform ZIP with explicit UTF-8 filename flags (0x800) and no macOS junk."""
    resolved_pkg = package.resolve()
    resolved_zip = zip_path.resolve()
    if resolved_zip == resolved_pkg or resolved_zip.is_relative_to(resolved_pkg):
        raise ValueError("ZIP output must stay outside the package directory")

    os.makedirs(long_path(resolved_zip.parent), exist_ok=True)
    tmp_path = resolved_zip.with_name(resolved_zip.name + ".tmp")
    count = 0
    root_walk = long_path(resolved_pkg, always=True)
    try:
        with zipfile.ZipFile(long_path(tmp_path), "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for current, dirnames, filenames in os.walk(root_walk):
                dirnames[:] = sorted(
                    d for d in dirnames if d != "__MACOSX" and not is_system_file(d)
                )
                current_plain = Path(plain_path(current))
                rel_dir = current_plain.relative_to(resolved_pkg)
                for name in sorted(filenames):
                    if is_system_file(name):
                        continue
                    src = current_plain / name
                    rel_file = (rel_dir / name) if str(rel_dir) != "." else Path(name)
                    arcname = f"{resolved_pkg.name}/{rel_file.as_posix()}"
                    st = os.stat(long_path(src))
                    info = zipfile.ZipInfo.from_file(long_path(src), arcname=arcname)
                    info.flag_bits |= 0x800
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.file_size = st.st_size
                    with open(long_path(src), "rb") as reader, archive.open(info, "w") as writer:
                        shutil.copyfileobj(reader, writer, length=1024 * 1024)
                    count += 1
        os.replace(long_path(tmp_path), long_path(resolved_zip))
    except Exception:
        if os.path.exists(long_path(tmp_path)):
            os.remove(long_path(tmp_path))
        raise
    return count


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check that a preparation package is complete before reporting it done."
    )
    parser.add_argument("package", help="Package directory")
    parser.add_argument("--extract-status", help="extract-status.json from extract_text.py")
    parser.add_argument("--mail-candidates", help="mail-candidates.jsonl from mail_candidates.py")
    parser.add_argument(
        "--accept-attachment-gaps",
        metavar="REASON",
        help="Record why missing attachments are acceptable for this run",
    )
    parser.add_argument(
        "--zip",
        nargs="?",
        const="__AUTO__",
        default=None,
        metavar="FILE",
        help="Package the verified folder into a cross-platform UTF-8 ZIP (default: <package>.zip)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        package = Path(args.package).resolve()
        zip_target: Path | None = None
        if args.zip is not None:
            zip_target = (
                package.parent / f"{package.name}.zip"
                if args.zip == "__AUTO__"
                else Path(args.zip).expanduser().resolve()
            )
            if zip_target == package or zip_target.is_relative_to(package):
                raise ValueError("ZIP output must stay outside the package directory")

        result = verify(
            package,
            Path(args.extract_status).resolve() if args.extract_status else None,
            args.accept_attachment_gaps,
            Path(args.mail_candidates).resolve() if args.mail_candidates else None,
        )
        if zip_target is not None and result["verified"]:
            result["zip_file_count"] = write_utf8_zip(package, zip_target)
            result["zip_path"] = str(zip_target)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(json.dumps({"verified": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["verified"] else 2


if __name__ == "__main__":
    sys.exit(main())
