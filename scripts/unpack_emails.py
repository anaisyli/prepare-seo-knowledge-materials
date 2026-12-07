#!/usr/bin/env python3
"""Read-only unpacker for local .eml, .mbox, Apple Mail .mbox/, and email .zip exports.

Extracts email bodies (.md) and attachments into an output directory outside the
source folder, writes mail-manifest.json and unpacked-sources.json, and leaves
source files completely untouched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mailbox
import os
import re
import shutil
import sys
import unicodedata
import zipfile
from datetime import datetime
from email import message_from_bytes
from email.header import decode_header
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path
from typing import Any, Iterable

from inventory_materials import EXCLUDED_DIRECTORY_NAMES, is_link_like
from package_common import is_system_file, long_path, plain_path, sanitize_component, sha256_file, write_json_file


VERSION = "1.0"
_CID_RE = re.compile(r"cid:([^\"'\s<>)]+)", re.I)
_EMAIL_SUFFIXES = (".eml", ".mbox")
_UTF8_FLAG = 0x800


def _decode_bytes(raw: bytes, charset: str | None) -> str:
    if not raw:
        return ""
    for enc in (charset, "utf-8", "gb18030", "big5", "latin-1"):
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "ignore")


def _decode_header_str(raw: Any) -> str:
    if raw is None:
        return ""
    text = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
    if "=?" not in text:
        return text
    parts: list[str] = []
    try:
        for chunk, enc in decode_header(text):
            parts.append(_decode_bytes(chunk, enc) if isinstance(chunk, bytes) else chunk)
        return "".join(parts)
    except Exception:
        return text


def _parse_date(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return raw


def _strip_html(html_text: str, *, keep_structure: bool) -> str:
    s = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", html_text)
    if not keep_structure:
        s = re.sub(r"(?s)<[^>]+>", " ", s)
        return re.sub(r"\s+", " ", unescape(s)).strip()
    s = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", s)
    s = re.sub(r"(?i)</\s*(td|th)\s*>", "\t", s)
    s = re.sub(r"(?i)<\s*(td|th)[^>]*>", "", s)
    s = re.sub(r"(?i)</\s*(tr|p|div|li|h[1-6]|table|section|blockquote|ul|ol)\s*>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", "", s)
    s = unescape(s).replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"[ \u00a0]+", " ", s)
    s = re.sub(r" *\t *", "\t", s)
    s = re.sub(r"\t+\n", "\n", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _safe_filename(name: str, fallback: str) -> str:
    cleaned = unicodedata.normalize("NFC", (name or "").replace("\\", "/"))
    return sanitize_component(cleaned, fallback=fallback)


def _dedupe_path(directory: Path, filename: str) -> Path:
    stem, ext = os.path.splitext(filename)
    candidate = directory / filename
    n = 1
    while os.path.exists(long_path(candidate)):
        candidate = directory / f"{stem}_{n}{ext}"
        n += 1
        if n > 9999:
            candidate = directory / f"{stem}_{datetime.now().strftime('%H%M%S%f')}{ext}"
            break
    return candidate


def _inside(directory: Path, target: Path) -> bool:
    d = os.path.realpath(long_path(directory))
    t = os.path.realpath(long_path(target))
    return t == d or t.startswith(d + os.sep)


def _zip_member_name(info: zipfile.ZipInfo) -> str:
    name = info.filename
    if not (info.flag_bits & _UTF8_FLAG):
        try:
            raw = name.encode("cp437")
            try:
                name = raw.decode("utf-8")
            except UnicodeDecodeError:
                name = raw.decode("gbk", errors="replace")
        except UnicodeEncodeError:
            pass
    return name.replace("\\", "/")


def _is_zip_junk(rel_posix: str) -> bool:
    parts = [p for p in rel_posix.split("/") if p]
    if not parts or "__MACOSX" in parts:
        return True
    return is_system_file(parts[-1])


def _iter_mbox(path: Path, label: str, prefix: str) -> Iterable[tuple[str, str, bytes]]:
    mbox = mailbox.mbox(long_path(path), create=False)
    try:
        for idx, key in enumerate(mbox.iterkeys(), 1):
            yield label, f"{prefix}{idx}", mbox.get_bytes(key)
    finally:
        mbox.close()


def _inspect_zip(
    path: Path, rel_label: str, seq_start: int
) -> tuple[list[tuple[str, str, bytes]], bool, bool, str | None]:
    """Return (messages, has_eml, pure_email_archive, warning)."""
    try:
        with zipfile.ZipFile(long_path(path), "r") as zf:
            infos = sorted(zf.infolist(), key=lambda i: i.filename)
            non_email = False
            eml_infos: list[tuple[zipfile.ZipInfo, str]] = []
            for info in infos:
                if info.is_dir():
                    continue
                name = _zip_member_name(info)
                if _is_zip_junk(name):
                    continue
                if name.lower().endswith(".eml"):
                    eml_infos.append((info, name))
                else:
                    non_email = True
            if not eml_infos:
                return [], False, False, None
            msgs: list[tuple[str, str, bytes]] = []
            for idx, (info, _) in enumerate(eml_infos, 1):
                msgs.append((rel_label, f"zip-{seq_start}-{idx}", zf.read(info)))
            return msgs, True, (not non_email), None
    except zipfile.BadZipFile:
        return [], False, False, f"无效或损坏的 ZIP，跳过邮件扫描：{path.name}"
    except OSError as exc:
        return [], False, False, f"无法读取 ZIP {path.name}: {exc.__class__.__name__}"


def _scan_sources(
    inputs: list[str],
    out_dir: Path,
) -> tuple[list[tuple[str, str, bytes]], set[str], list[str], list[str], list[str]]:
    """Collect messages read-only without mutating inputs."""
    messages: list[tuple[str, str, bytes]] = []
    unpacked_hashes: set[str] = set()
    bundle_dirs: list[str] = []
    mixed_zips: list[str] = []
    warnings: list[str] = []
    out_resolved = os.path.normcase(os.path.realpath(out_dir))
    seq = 0

    def handle_file(path: Path, rel_label: str) -> None:
        nonlocal seq
        low = path.name.lower()
        if low.endswith(".eml"):
            seq += 1
            with open(long_path(path), "rb") as f:
                messages.append((rel_label, f"eml-{seq}", f.read()))
            unpacked_hashes.add(sha256_file(path).casefold())
        elif low.endswith(".mbox") and os.path.isfile(long_path(path)):
            seq += 1
            messages.extend(_iter_mbox(path, f"{rel_label}/{path.name}" if rel_label != "local" else path.name, f"mbox-{seq}-"))
            unpacked_hashes.add(sha256_file(path).casefold())
        elif low.endswith(".zip") and os.path.isfile(long_path(path)):
            seq += 1
            label = f"{rel_label}/{path.name}" if rel_label != "local" else path.name
            zip_msgs, has_eml, pure_email, warn = _inspect_zip(path, label, seq)
            if warn:
                warnings.append(warn)
            if has_eml:
                messages.extend(zip_msgs)
                if pure_email:
                    unpacked_hashes.add(sha256_file(path).casefold())
                else:
                    mixed_zips.append(str(path))

    for raw in inputs:
        candidate = Path(raw).expanduser()
        if is_link_like(candidate):
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved.is_file():
            handle_file(resolved, "local")
            continue
        if not resolved.is_dir():
            continue
        if resolved.name.lower().endswith(".mbox") and os.path.isfile(long_path(resolved / "mbox")):
            seq += 1
            mbox_file = resolved / "mbox"
            messages.extend(_iter_mbox(mbox_file, resolved.name, f"mbox-{seq}-"))
            unpacked_hashes.add(sha256_file(mbox_file).casefold())
            bundle_dirs.append(os.path.normcase(os.path.realpath(resolved)))
            continue

        for current, dirs, files in os.walk(long_path(resolved, always=True), followlinks=False):
            cur_path = Path(plain_path(current))
            cur_real = os.path.normcase(os.path.realpath(cur_path))
            if cur_real == out_resolved or cur_real.startswith(out_resolved + os.sep):
                dirs[:] = []
                continue
            kept_dirs = []
            for d in sorted(dirs):
                if d.casefold() in EXCLUDED_DIRECTORY_NAMES or d == "__MACOSX":
                    continue
                sub = cur_path / d
                if is_link_like(sub):
                    continue
                if d.lower().endswith(".mbox") and os.path.isfile(long_path(sub / "mbox")):
                    seq += 1
                    rel_bundle = os.path.relpath(sub, resolved).replace("\\", "/")
                    mbox_file = sub / "mbox"
                    messages.extend(_iter_mbox(mbox_file, rel_bundle, f"mbox-{seq}-"))
                    unpacked_hashes.add(sha256_file(mbox_file).casefold())
                    bundle_dirs.append(os.path.normcase(os.path.realpath(sub)))
                    continue
                kept_dirs.append(d)
            dirs[:] = kept_dirs

            rel_dir = os.path.relpath(cur_path, resolved)
            folder_label = "local" if rel_dir == "." else rel_dir.replace("\\", "/")
            for name in sorted(files):
                if is_system_file(name):
                    continue
                cand = cur_path / name
                if is_link_like(cand):
                    continue
                handle_file(cand, folder_label)

    return messages, unpacked_hashes, bundle_dirs, mixed_zips, warnings


def _extract_email_parts(msg) -> tuple[str, str, list[dict[str, Any]]]:
    """Return (body_text, body_kind, parts)."""
    plain = ""
    html_parts: list[str] = []
    raw_items: list[dict[str, Any]] = []
    idx = 0

    parts_iter = msg.walk() if msg.is_multipart() else [msg]
    for part in parts_iter:
        if msg.is_multipart() and part.get_content_maintype() in ("multipart", "message"):
            continue
        ctype = part.get_content_type()
        maintype = part.get_content_maintype()
        disp = (part.get_content_disposition() or "").lower()
        fname = part.get_filename()
        cid = (part.get("Content-ID") or "").strip().strip("<>").lower()

        if disp != "attachment" and not fname and maintype == "text":
            text = _decode_bytes(part.get_payload(decode=True) or b"", part.get_content_charset())
            if ctype == "text/plain" and not plain:
                plain = text
            elif ctype == "text/html":
                html_parts.append(text)
            continue

        if disp == "attachment" or fname or maintype != "text":
            idx += 1
            payload = part.get_payload(decode=True) or b""
            raw_name = (
                f"unnamed-{idx}.{part.get_content_subtype() or 'bin'}"
                if fname is None
                else _decode_header_str(fname)
            )
            raw_items.append({
                "filename": _safe_filename(raw_name, f"attachment-{idx}.bin"),
                "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "payload": payload,
                "disp": disp,
                "has_fname": bool(fname),
                "cid": cid,
                "maintype": maintype,
            })

    full_html = "\n".join(html_parts)
    cids = {m.group(1).strip().strip("<>").lower() for m in _CID_RE.finditer(full_html)} if full_html else set()
    atts: list[dict[str, Any]] = []
    for item in raw_items:
        is_cid_ref = bool(item["cid"] and item["cid"] in cids)
        if item["disp"] == "attachment":
            kind = "attachment"
        elif item["disp"] == "inline" or is_cid_ref or (not item["has_fname"] and item["maintype"] == "image"):
            kind = "inline"
        else:
            kind = "attachment"
        atts.append({
            "filename": item["filename"],
            "kind": kind,
            "bytes": item["size"] if "size" in item else item["bytes"],
            "sha256": item["sha256"],
            "payload": item["payload"],
        })

    if plain.strip():
        return plain.replace("\r\n", "\n").replace("\r", "\n").strip(), "plain", atts
    if full_html.strip():
        return _strip_html(full_html, keep_structure=True), "html", atts
    return "", "empty", atts


def _save_body_md(bodies_dir: Path, row: dict[str, Any]) -> str:
    os.makedirs(long_path(bodies_dir), exist_ok=True)
    date_part = (row.get("date") or "无日期")[:10].replace("/", "-")
    subj = re.sub(r"\s+", " ", (row.get("subject") or "无主题")).strip()
    slug = _safe_filename(f"{date_part} {subj}", f"mail-{row.get('uid', '0')}")
    name = slug if slug.lower().endswith(".md") else f"{slug}.md"
    target = _dedupe_path(bodies_dir, name)
    if not _inside(bodies_dir, target):
        raise ValueError(f"正文目标路径越界：{target}")
    head = [
        "---",
        f"date: {row.get('date') or ''}",
        f"subject: {subj}",
        f"folder: {row.get('folder') or ''}",
        f"uid: {row.get('uid') or ''}",
        "---",
        "",
    ]
    text = "\n".join(head) + (row.get("body_text") or "") + "\n"
    with open(long_path(target), "w", encoding="utf-8") as f:
        f.write(text)
    return os.path.abspath(plain_path(str(target)))


def unpack_local_emails(
    inputs: list[str],
    out_dir: Path,
    *,
    max_mb: float = 50.0,
    min_inline_kb: float = 15.0,
) -> dict[str, Any]:
    resolved_out = out_dir.expanduser().resolve()
    for raw in inputs:
        src = Path(raw).expanduser().resolve()
        if src.is_dir() and (resolved_out == src or resolved_out.is_relative_to(src)):
            raise ValueError(f"--out 不能放在输入源目录内部：{resolved_out}")
    if resolved_out.exists() and any(resolved_out.iterdir()):
        if not (resolved_out / "unpacked-sources.json").is_file():
            raise ValueError(f"输出目录已存在且非空：{resolved_out}")
        shutil.rmtree(long_path(resolved_out / "邮件资料", always=True), ignore_errors=True)

    messages, unpacked_hashes, bundle_dirs, mixed_zips, warnings = _scan_sources(inputs, resolved_out)
    unpacked_root = resolved_out / "邮件资料"
    bodies_dir = unpacked_root / "正文"
    atts_dir = unpacked_root / "附件"
    max_bytes = int(max_mb * 1048576)
    min_inline_bytes = int(min_inline_kb * 1024)

    seen_hashes: dict[str, str] = {}
    seen_ids: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []
    dup_emails = 0
    stats = {"saved_count": 0, "filtered_count": 0, "deduped_count": 0, "saved_bytes_eliminated": 0}
    failed: list[dict[str, Any]] = []

    for folder_label, uid, raw_bytes in messages:
        try:
            msg = message_from_bytes(raw_bytes)
            mid = (msg.get("Message-ID") or "").strip().strip("<>").strip().lower()
            if mid and mid in seen_ids:
                seen_ids[mid].setdefault("also_in", []).append(folder_label)
                dup_emails += 1
                continue
            date_disp = _parse_date(_decode_header_str(msg.get("Date", "")))
            sender = _decode_header_str(msg.get("From", ""))
            subject = _decode_header_str(msg.get("Subject", "")) or "(无主题)"
            body_text, _, atts = _extract_email_parts(msg)

            for att in atts:
                att.update({"saved_to": None, "saved_name": None, "duplicate_of": None, "skipped": None, "warning": None})
                kind = att["kind"]
                size = att["bytes"]
                digest = att["sha256"]
                if kind == "inline" and size < min_inline_bytes:
                    att["skipped"] = "inline_small"
                    stats["filtered_count"] += 1
                    stats["saved_bytes_eliminated"] += size
                    continue
                if size > max_bytes:
                    att["skipped"] = f"too_large_{size / 1048576.0:.1f}MB"
                    stats["filtered_count"] += 1
                    continue
                if digest in seen_hashes:
                    first = seen_hashes[digest]
                    att["duplicate_of"] = first
                    att["saved_to"] = first
                    att["saved_name"] = os.path.basename(first)
                    stats["deduped_count"] += 1
                    stats["saved_bytes_eliminated"] += size
                    continue
                dest = (atts_dir / "内嵌图") if kind == "inline" else atts_dir
                os.makedirs(long_path(dest), exist_ok=True)
                target = _dedupe_path(dest, att["filename"])
                if not _inside(dest, target):
                    att["skipped"] = "path_check_failed"
                    continue
                with open(long_path(target), "wb") as f:
                    f.write(att["payload"])
                abs_target = os.path.abspath(plain_path(str(target)))
                att["saved_to"] = abs_target
                att["saved_name"] = os.path.basename(abs_target)
                seen_hashes[digest] = abs_target
                stats["saved_count"] += 1

            body_path = _save_body_md(
                bodies_dir, {"date": date_disp, "subject": subject, "folder": folder_label, "uid": uid, "body_text": body_text}
            )
            rec = {
                "account": "local-email-unpack",
                "folder": folder_label,
                "uid": uid,
                "date": date_disp,
                "sender": sender,
                "subject": subject,
                "message_id": mid or None,
                "also_in": [],
                "body_path": body_path,
                "attachments": [
                    {k: t[k] for k in ("filename", "kind", "bytes", "sha256", "saved_to", "saved_name", "duplicate_of", "skipped", "warning")}
                    for t in atts
                ],
            }
            if mid:
                seen_ids[mid] = rec
            results.append(rec)
        except Exception as exc:
            failed.append({"folder": folder_label, "uid": uid, "error": str(exc)})

    os.makedirs(long_path(resolved_out), exist_ok=True)
    manifest_path = resolved_out / "mail-manifest.json"
    write_json_file(
        manifest_path,
        {
            "tool_version": f"unpack_emails-{VERSION}",
            "account": "local-email-unpack",
            "run_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "query": {"mode": "unpack-local-emails", "inputs": [os.path.abspath(i) for i in inputs]},
            "count": len(results),
            "cross_folder_duplicates": dup_emails,
            "failed": failed,
            "truncated": [],
            "attachment_summary": stats,
            "results": results,
        },
    )

    sources_meta = {
        "version": VERSION,
        "unpacked_dir": os.path.abspath(plain_path(str(unpacked_root))),
        "mail_manifest": os.path.abspath(plain_path(str(manifest_path))),
        "email_count": len(results),
        "duplicate_email_count": dup_emails,
        "attachments_saved": stats["saved_count"],
        "attachments_deduped": stats["deduped_count"],
        "inline_filtered": stats["filtered_count"],
        "unpacked_source_hashes": sorted(unpacked_hashes),
        "unpacked_bundle_dirs": sorted(bundle_dirs),
        "mixed_zips": mixed_zips,
        "warnings": warnings,
        "failed": failed,
    }
    write_json_file(resolved_out / "unpacked-sources.json", sources_meta)
    return sources_meta


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inputs", nargs="+", help="Source files or directories containing .eml/.mbox/email .zip files")
    parser.add_argument("--out", required=True, help="Working directory outside sources for unpacked emails and manifests")
    parser.add_argument("--max-mb", type=float, default=50.0, help="Skip single attachments larger than this MB (default 50)")
    parser.add_argument("--min-inline-kb", type=float, default=15.0, help="Skip inline images smaller than this KB (default 15)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        report = unpack_local_emails(args.inputs, Path(args.out), max_mb=args.max_mb, min_inline_kb=args.min_inline_kb)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 3 if report.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
