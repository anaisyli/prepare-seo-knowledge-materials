from __future__ import annotations

import json
import zipfile
from pathlib import Path

import test_package as tp


class ZipDeliveryTests(tp.PackageCase):
    def _build_minimal_verified_package(self) -> None:
        self.add_source("产品资料/测试手册.md", "# 产品参数\n电压 220V\n")
        items = self.inventory()
        self.decisions(
            items,
            {
                "测试手册.md": {
                    "decision": "A",
                    "resource_type": "product",
                    "summary": "官方产品参数手册。",
                    "reason_codes": [],
                }
            },
        )
        built = tp.run_script(
            "build_package.py",
            "--inventory",
            str(self.inventory_path),
            "--triage",
            str(self.triage_path),
            "--output",
            str(self.package),
            "--company",
            "示例公司",
        )
        self.assertEqual(built.returncode, 0, built.stderr)

    def test_verify_with_zip_sets_utf8_flag_and_skips_macos_junk(self) -> None:
        self._build_minimal_verified_package()
        # Simulate macOS Finder junk accidentally sitting in package folder
        (self.package / ".DS_Store").write_bytes(b"junk")
        (self.package / "._hidden").write_bytes(b"junk")

        completed = tp.run_script("verify_package.py", str(self.package), "--zip")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["verified"])
        zip_path = Path(payload["zip_path"])
        self.assertTrue(zip_path.exists())
        self.assertEqual(zip_path, self.package.parent / "package.zip")

        with zipfile.ZipFile(zip_path) as archive:
            infos = archive.infolist()
            names = [i.filename for i in infos]
            self.assertTrue(all(i.flag_bits & 0x800 for i in infos))
            self.assertTrue(any("A-原文保留" in n and "测试手册.md" in n for n in names))
            self.assertTrue(any(n.endswith("审计记录/校验结果.json") for n in names))
            self.assertFalse(any(".DS_Store" in n or "._hidden" in n or "__MACOSX" in n for n in names))

    def test_failed_verify_does_not_create_zip(self) -> None:
        self._build_minimal_verified_package()
        # Tamper a copied file so verify fails
        copied = next((self.package / "A-原文保留").rglob("测试手册.md"))
        copied.write_text("tampered", encoding="utf-8")

        out_zip = self.root / "should_not_exist.zip"
        completed = tp.run_script("verify_package.py", str(self.package), "--zip", str(out_zip))
        self.assertEqual(completed.returncode, 2)
        self.assertFalse(out_zip.exists())

    def test_zip_inside_package_is_rejected(self) -> None:
        self._build_minimal_verified_package()
        bad_zip = self.package / "nested.zip"
        completed = tp.run_script("verify_package.py", str(self.package), "--zip", str(bad_zip))
        self.assertEqual(completed.returncode, 2)
        self.assertFalse(bad_zip.exists())
