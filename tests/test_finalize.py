from __future__ import annotations

import json
import shutil
import sys
import zipfile
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_package import PackageCase, run_script


class FinalizePackageTests(PackageCase):
    def test_manual_client_deletions_sync_verify_and_zip(self) -> None:
        self.add_source("公开/产品手册.txt", "Model X100 standard specs")
        self.add_source("公开/误分文件.txt", "Internal note client does not want to share")
        self.add_source("邮件/技术回复.txt", "X100 uses 304 stainless steel.")
        self.add_source("杂项/问候.txt", "Happy holidays")
        items = self.inventory()
        self.decisions(
            items,
            {
                "产品手册.txt": {
                    "decision": "A",
                    "resource_type": "product",
                    "summary": "产品手册",
                },
                "误分文件.txt": {
                    "decision": "A",
                    "resource_type": "product",
                    "summary": "被误分进 A 的内部说明",
                },
                "技术回复.txt": {
                    "decision": "C",
                    "resource_type": "product",
                    "reason_codes": ["customer_email_context"],
                    "summary": "含客户往来信息的技术回复",
                },
                "问候.txt": {
                    "decision": "E",
                    "resource_type": "noise",
                    "reason_codes": ["pure_greeting"],
                    "summary": "纯节日问候",
                },
            },
        )
        points = self.root / "points.jsonl"
        points.write_text(
            json.dumps(
                {
                    "knowledge_id": "knowledge-0001",
                    "knowledge_point": "X100 采用 304 不锈钢材质。",
                    "source_id": items["技术回复.txt"]["item_id"],
                    "locator": "第 1 段",
                    "derivation": "abstracted_from_company_r1",
                    "scope": "style",
                    "removed_detail_types": ["customer_identity"],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        built = self.build("--company", "示例公司", "--knowledge-points", str(points))
        self.assertEqual(built.returncode, 0, built.stderr + built.stdout)

        # Client manually deletes an A file, all C source originals, and the E file directly in Explorer/Finder.
        (self.package / "A-原文保留" / "产品资料" / "公开" / "误分文件.txt").unlink()
        shutil.rmtree(self.package / "C-知识点" / "来源文件")
        (self.package / "E-排除" / "无知识价值" / "杂项" / "问候.txt").unlink()

        finalized = run_script("finalize_package.py", str(self.package), "--zip")
        self.assertEqual(finalized.returncode, 0, finalized.stderr + finalized.stdout)
        payload = json.loads(finalized.stdout)
        self.assertTrue(payload["finalized"])
        self.assertTrue(payload["verification"]["verified"])
        self.assertEqual(payload["client_deleted_count"], 3)

        # Knowledge point is preserved while deleted originals are recorded as withheld_by_client.
        self.assertEqual(self.asset("产品手册.txt")["copy_status"], "copied")
        self.assertEqual(self.asset("误分文件.txt")["copy_status"], "withheld_by_client")
        self.assertEqual(self.asset("技术回复.txt")["copy_status"], "withheld_by_client")
        self.assertEqual(self.asset("问候.txt")["copy_status"], "withheld_by_client")
        self.assertIn("304 不锈钢", (self.package / "C-知识点" / "knowledge-points.jsonl").read_text(encoding="utf-8"))

        # ZIP is created and contains the remaining files without deleted originals.
        zip_path = Path(payload["verification"]["zip_path"])
        self.assertTrue(zip_path.is_file())
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            self.assertTrue(any("产品手册.txt" in n for n in names))
            self.assertFalse(any("误分文件.txt" in n for n in names))
            self.assertFalse(any("问候.txt" in n for n in names))


if __name__ == "__main__":
    unittest.main()
