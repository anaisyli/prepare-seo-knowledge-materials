from __future__ import annotations

import json
import mailbox
import os
import tempfile
import unittest
import zipfile
from email.header import Header
from email.mime.application import MIMEApplication
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from pathlib import Path

from test_package import SCOPE, PackageCase, run_script, sha256


def _build_eml(
    subject: str,
    sender_name: str,
    sender_addr: str,
    body_plain: str = "",
    body_html: str = "",
    attachments: list[dict] | None = None,
    inlines: list[dict] | None = None,
    msgid: str | None = None,
    ts: int = 1760000000,
) -> bytes:
    msg = MIMEMultipart("related") if inlines else MIMEMultipart("mixed")
    if msgid:
        msg["Message-ID"] = f"<{msgid}>"
    msg["From"] = formataddr((str(Header(sender_name, "utf-8")), sender_addr))
    msg["To"] = "client@example.com"
    msg["Subject"] = Header(subject, "utf-8")
    msg["Date"] = formatdate(ts, localtime=False, usegmt=True)

    alt = MIMEMultipart("alternative")
    if body_plain:
        alt.attach(MIMEText(body_plain, "plain", "utf-8"))
    if body_html:
        alt.attach(MIMEText(body_html, "html", "utf-8"))
    msg.attach(alt)

    for att in attachments or []:
        part = MIMEApplication(att["data"], _subtype=att.get("subtype", "pdf"))
        part.add_header("Content-Disposition", "attachment", filename=("utf-8", "", att["filename"]))
        msg.attach(part)

    for inl in inlines or []:
        img = MIMEImage(inl["data"], _subtype="png")
        if inl.get("cid"):
            img.add_header("Content-ID", f"<{inl['cid']}>")
        img.add_header("Content-Disposition", "inline", filename=("utf-8", "", inl["filename"]))
        msg.attach(img)

    return msg.as_bytes()


class UnpackEmailsTests(PackageCase):
    def test_one_step_unpack_dedupes_links_and_verifies_package(self) -> None:
        self.add_source("brochure.txt", "Official product overview with key specs.")
        tiny_logo = b"L" * 512  # < 15KB -> skipped as inline_small (not a missing attachment)
        msg1 = _build_eml(
            "Product Spec Sheet",
            "Alice",
            "alice@example.com",
            body_plain="Our X100 series operates across 10MHz to 40GHz.",
            body_html='<p>Logo: <img src="cid:logo1"></p>',
            attachments=[{"filename": "X100 Spec.txt", "data": b"X100 detailed specifications\n", "subtype": "plain"}],
            inlines=[{"data": tiny_logo, "cid": "logo1", "filename": "logo.png"}],
            msgid="m1@example.com",
        )
        msg2 = _build_eml(
            "Datasheet Inquiry",
            "Bob",
            "bob@example.com",
            body_plain="Attached datasheet for model Y200.",
            attachments=[{"filename": "Y200_Datasheet.txt", "data": b"Y200 datasheet content\n", "subtype": "plain"}],
            msgid="m2@example.com",
        )
        msg3 = _build_eml(
            "Apple Mail Exported Item",
            "Carol",
            "carol@example.com",
            body_plain="Routine shipment notice.",
            msgid="m3@example.com",
        )

        eml1_path = self.add_source("emails/msg1.eml", msg1)
        eml1_hash = sha256(eml1_path)

        # ZIP archive containing duplicate msg1, new msg2, and macOS junk
        zip_path = self.sources / "messages_package.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("msg1_dup.eml", msg1)
            zf.writestr("nested/msg2.eml", msg2)
            zf.writestr("__MACOSX/._msg2.eml", b"appledouble")

        # Apple Mail .mbox directory bundle with Info.plist
        bundle = self.sources / "已发送.mbox"
        bundle.mkdir(parents=True, exist_ok=True)
        mb = mailbox.mbox(str(bundle / "mbox"))
        mb.add(msg3)
        mb.flush()
        mb.close()
        (bundle / "Info.plist").write_text("<plist/>", encoding="utf-8")

        unpacked_out = self.root / "_working" / "unpacked-emails"
        res_unpack = run_script("unpack_emails.py", str(self.sources), "--out", str(unpacked_out))
        self.assertEqual(res_unpack.returncode, 0, res_unpack.stderr)
        report = json.loads(res_unpack.stdout)
        self.assertEqual(report["email_count"], 3)
        self.assertEqual(report["duplicate_email_count"], 1)
        self.assertEqual(report["attachments_saved"], 2)
        self.assertEqual(report["inline_filtered"], 1)
        # Source file completely untouched
        self.assertEqual(sha256(eml1_path), eml1_hash)

        # Inventory both sources + unpacked dir with --mail-manifest & --unpacked-emails
        inv_path = self.root / "_working" / "inventory.json"
        res_inv = run_script(
            "inventory_materials.py",
            str(self.sources),
            report["unpacked_dir"],
            "--output",
            str(inv_path),
            "--mail-manifest",
            report["mail_manifest"],
            "--unpacked-emails",
            str(unpacked_out / "unpacked-sources.json"),
        )
        self.assertEqual(res_inv.returncode, 0, res_inv.stderr)
        inv = json.loads(inv_path.read_text(encoding="utf-8"))
        self.assertEqual(inv["missing_attachments"], [])
        self.assertEqual(inv["attachment_unverified"], [])
        names = {item["display_name"]: item for item in inv["items"]}
        self.assertIn("brochure.txt", names)
        self.assertIn("X100 Spec.txt", names)
        self.assertIn("Y200_Datasheet.txt", names)
        # Raw .eml, .mbox, Info.plist, and pure email .zip are excluded from inventory
        self.assertFalse(any(n.endswith((".eml", ".zip", ".plist")) or n == "mbox" for n in names))
        # Spec attachment is linked to its email body .md
        self.assertIsNotNone(names["X100 Spec.txt"].get("parent_id"))

        # Run extract_text -> mail_candidates -> build_package -> verify_package
        work_dir = self.root / "_working"
        res_ext = run_script("extract_text.py", str(inv_path), "--work", str(work_dir))
        self.assertEqual(res_ext.returncode, 0, res_ext.stderr)

        res_cand = run_script("mail_candidates.py", str(inv_path), "--work", str(work_dir))
        self.assertEqual(res_cand.returncode, 0, res_cand.stderr)

        triage_items = []
        for name, item in names.items():
            if name in ("brochure.txt", "X100 Spec.txt", "Y200_Datasheet.txt"):
                triage_items.append({
                    "item_id": item["item_id"],
                    "decision": "A",
                    "resource_type": "product",
                    "summary": "公司自有产品资料。",
                    "content_read": True,
                })
            else:
                triage_items.append({
                    "item_id": item["item_id"],
                    "decision": "E",
                    "resource_type": "transaction",
                    "reason_codes": ["transaction_only"],
                    "summary": "纯往来邮件，正文无额外可复用信息。",
                    "content_read": True,
                    "mail_review": "candidates",
                })
        triage_path = work_dir / "triage.json"
        triage_path.write_text(json.dumps({"scope_confirmation": SCOPE, "items": triage_items}, ensure_ascii=False, indent=2), encoding="utf-8")

        res_build = run_script(
            "build_package.py",
            "--inventory",
            str(inv_path),
            "--triage",
            str(triage_path),
            "--output",
            str(self.package),
            "--company",
            "TestCo",
        )
        self.assertEqual(res_build.returncode, 0, res_build.stderr)

        res_verify = run_script(
            "verify_package.py",
            str(self.package),
            "--extract-status",
            str(work_dir / "extract-status.json"),
            "--mail-candidates",
            str(work_dir / "mail-candidates.jsonl"),
        )
        self.assertEqual(res_verify.returncode, 0, res_verify.stdout + res_verify.stderr)
        verify_data = json.loads(res_verify.stdout)
        self.assertTrue(verify_data["verified"], verify_data)

    def test_mixed_zip_keeps_archive_while_unpacking_eml(self) -> None:
        mixed_zip = self.sources / "mixed.zip"
        with zipfile.ZipFile(mixed_zip, "w") as zf:
            zf.writestr("a.eml", _build_eml("One Email", "A", "a@x.com", body_plain="Hello"))
            zf.writestr("extra_spec.pdf", b"%PDF-1.4 extra")

        unpacked_out = self.root / "_working" / "unpacked"
        res = run_script("unpack_emails.py", str(self.sources), "--out", str(unpacked_out))
        self.assertEqual(res.returncode, 0, res.stderr)
        report = json.loads(res.stdout)
        self.assertEqual(report["email_count"], 1)
        self.assertEqual(len(report["mixed_zips"]), 1)

        inv_path = self.root / "_working" / "inventory.json"
        res_inv = run_script(
            "inventory_materials.py",
            str(self.sources),
            report["unpacked_dir"],
            "--output",
            str(inv_path),
            "--mail-manifest",
            report["mail_manifest"],
            "--unpacked-emails",
            str(unpacked_out / "unpacked-sources.json"),
        )
        self.assertEqual(res_inv.returncode, 0, res_inv.stderr)
        inv = json.loads(inv_path.read_text(encoding="utf-8"))
        names = {item["display_name"] for item in inv["items"]}
        # Mixed zip stays so extra_spec.pdf is never lost!
        self.assertIn("mixed.zip", names)
        self.assertTrue(any(n.endswith(".md") for n in names))


if __name__ == "__main__":
    unittest.main()
