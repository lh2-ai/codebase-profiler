#!/usr/bin/env python3
"""test_source_loc_pct is test code as a share of program code (scc code lines, data/doc/config languages left out), so
it is 0-100, and scc.json carries the exact test_loc and source_loc behind it.

It used to be test lines / non-test lines (no ceiling: a Cucumber suite read 4400), counted raw lines on its own walk that
skipped packages/, bin/ and build/, and called Latest.java a test. Each case below is one of those.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import extract_org_raw_data as ex

HERE = Path(__file__).resolve().parent
_TOOLS = HERE.parent / ".tools" / "bin"


def _have_scc() -> bool:
    if shutil.which("scc"):
        return True
    if (_TOOLS / "scc").exists():
        os.environ["PATH"] = f"{_TOOLS}{os.pathsep}{os.environ.get('PATH', '')}"
        return True
    return False


def _code(n: int, ext: str) -> str:
    comment = "#" if ext in {".py", ".rb", ".sh"} else "//"
    # One blank and one comment line per file: scc must not count them, the old raw-line walk did.
    return f"\n{comment} note\n" + "".join(f"x{i} = {i}\n" if ext == ".py" else f"int x{i} = {i};\n" for i in range(n))


def _write(root: Path, files: dict[str, int]) -> None:
    for rel, n in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_code(n, path.suffix))


class ClassifierTest(unittest.TestCase):
    def test_test_paths(self):
        for rel in [
            "src/test/java/AppTest.java", "tests/test_api.py", "pkg/foo_test.go", "spec/models/user_spec.rb",
            "web/app.spec.ts", "web/app.test.jsx", "web/app.e2e-spec.ts", "src/FooTests.cs", "src/FooIT.java",
            "src/TestFoo.java", "lib/widget_test.dart", "e2e/login.ts", "cypress/support/commands.js",
            "app/src/androidTest/java/Ui.kt", "integration_test/app_test.dart", "pkg/testdata/golden.go",
            "features/login.feature", "conftest.py", "src/__mocks__/api.ts", "ios/AppTests/AppTests.swift",
        ]:
            self.assertTrue(ex._is_test_loc_path(rel), rel)

    def test_source_paths(self):
        for rel in [
            "src/Latest.java", "src/Contest.java", "src/Greatest.cs", "src/Manifest.java", "src/attestation.py",
            "src/contest_entry.go", "packages/core/index.ts", "bin/cli.py", "build/gen.py", "src/protest.ts",
            "src/Testimonial.java", "src/main/java/App.java",
        ]:
            self.assertFalse(ex._is_test_loc_path(rel), rel)


@unittest.skipUnless(_have_scc(), "scc not on PATH")
class SccMetricTest(unittest.TestCase):
    def _measure(self, files: dict[str, int]) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _write(root, files)
            return ex.run_scc(root)

    def test_bounded_share_of_loc(self):
        scc = self._measure({"src/main/App.java": 100, "src/test/AppTest.java": 250})
        self.assertEqual((scc["loc"], scc["test_loc"], scc["source_loc"]), (350, 250, 100))
        self.assertEqual(ex.test_source_loc_pct(scc), 71.4)  # was 250.0

    def test_test_only_suite_stays_under_100(self):
        scc = self._measure({"src/test/java/steps/Steps.java": 900, "src/main/java/Config.java": 20,
                             "src/test/resources/login.feature": 30})
        pct = ex.test_source_loc_pct(scc)
        self.assertLessEqual(pct, 100.0)
        self.assertEqual(pct, round(100 * scc["test_loc"] / (scc["test_loc"] + scc["source_loc"]), 1))
        self.assertGreater(pct, 95.0)  # was 4500.0

    def test_packages_bin_build_count_as_source(self):
        scc = self._measure({"packages/core/index.ts": 1000, "tests/core.test.ts": 200, "main.ts": 50,
                             "bin/cli.py": 300, "build/gen.py": 300})
        self.assertEqual(scc["source_loc"], 1650)
        self.assertEqual(ex.test_source_loc_pct(scc), 10.8)  # was 400.0 / 1000.0

    def test_name_false_positives_are_source(self):
        scc = self._measure({"src/Latest.java": 100, "src/Contest.java": 100, "src/Main.java": 100})
        self.assertEqual(ex.test_source_loc_pct(scc), 0.0)  # was 200.0

    def test_split_is_loc_minus_data_languages(self):
        scc = self._measure({"a.py": 40, "tests/test_a.py": 60, "web/x.spec.ts": 10})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _write(root, {"a.py": 40, "tests/test_a.py": 60, "web/x.spec.ts": 10})
            (root / "README.md").write_text("# hi\n\nsome docs\n")
            (root / "tests" / "fixture.json").write_text("{\n" + ",\n".join(f'"k{i}": {i}' for i in range(500)) + "\n}\n")
            with_data = ex.run_scc(root)
        self.assertEqual(scc["test_loc"] + scc["source_loc"], scc["loc"])  # code-only repo: split == loc
        self.assertGreater(with_data["loc"], scc["loc"])  # loc still counts the JSON and Markdown ...
        self.assertEqual((with_data["test_loc"], with_data["source_loc"]), (scc["test_loc"], scc["source_loc"]))  # ... the split does not
        self.assertEqual(with_data["loc"], sum(with_data["by_language"].values()))

    def test_json_fixtures_in_test_folder_do_not_count(self):
        # curefit/Health read 85% test because of 154k lines of JSON fixtures under a test/ folder.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _write(root, {"lib/health.dart": 300, "test/health_test.dart": 30})
            (root / "test" / "data.json").write_text("[\n" + ",\n".join(str(i) for i in range(5000)) + "\n]\n")
            self.assertEqual(ex.test_source_loc_pct(ex.run_scc(root)), 9.1)

    def test_scc_json_carries_no_file_paths(self):
        scc = self._measure({"secret_project/a.py": 5, "tests/test_a.py": 5})
        blob = json.dumps(scc)
        self.assertNotIn("secret_project", blob)
        self.assertNotIn("test_a.py", blob)

    def test_empty_repo_is_blank(self):
        self.assertEqual(ex.test_source_loc_pct({"loc": 5, "test_loc": 0, "source_loc": 0}), "")


if __name__ == "__main__":
    unittest.main()
