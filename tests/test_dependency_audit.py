from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

from scripts.dev import audit_python_dependencies as audit


class DependencyAuditTests(unittest.TestCase):
    def setUp(self):
        self.finding = {"id": "CVE-2026-137940", "aliases": ["GHSA-rr9w-vmjp-9cg9"],
                        "fix_versions": [], "description": "Pillow ImageMath"}
        self.pillow = {"name": "pillow", "version": "13.0.0", "vulns": [self.finding]}
        self.other = {"name": "other", "version": "1", "vulns": []}
        self.packages = {"pillow": "13.0.0", "other": "1"}
        self.report = {"dependencies": [self.pillow, self.other], "fixes": []}
        self.out, self.err = StringIO(), StringIO()
        self.enterContext(redirect_stdout(self.out))
        self.enterContext(redirect_stderr(self.err))

    def installed(self, status=1, *, proof=0, raw=None):
        scan = subprocess.CompletedProcess([], status, raw if raw is not None else json.dumps(self.report),
                                           "private scanner error")
        verified = subprocess.CompletedProcess([], proof, "", "private verifier error")
        with patch.object(audit, "installed_packages", return_value=self.packages), patch.object(
            audit, "run", side_effect=[scan, verified]
        ) as run:
            result = audit.main(["installed"])
        self.assertNotIn("private", self.err.getvalue() + self.out.getvalue())
        return result, run

    def test_exact_advisory_requires_proof_from_audited_interpreter(self):
        result, run = self.installed()
        self.assertEqual(result, 0)
        self.assertEqual(run.call_args_list, [
            call([sys.executable, "-m", "pip_audit", "--local", "--vulnerability-service",
                  "pypi", "--strict", "--format", "json"]),
            call([sys.executable, "-I", str(audit.BACKPORT), "verify"]),
        ])
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[0]), self.report)
        self.assertNotEqual(self.installed(proof=1)[0], 0)
        self.pillow["vulns"] = []
        self.assertNotEqual(self.installed(0, proof=1)[0], 0)
        self.assertEqual(self.installed(0)[0], 0)

    def test_other_findings_aliases_or_upstream_fix_block_release(self):
        for change in ({"id": "CVE-OTHER", "aliases": [audit.CVE]}, {"aliases": []},
                       {"aliases": [audit.ADVISORY, "OTHER"]}, {"fix_versions": ["13.1.0"]}):
            with self.subTest(change=change):
                self.pillow["vulns"] = [self.finding | change]
                self.assertNotEqual(self.installed()[0], 0)
        self.pillow["vulns"] = [self.finding, self.finding]
        self.assertNotEqual(self.installed()[0], 0)
        self.other["vulns"] = [self.finding]
        self.pillow["vulns"] = [self.finding]
        self.assertNotEqual(self.installed()[0], 0)
        self.pillow["vulns"] = []
        self.assertNotEqual(self.installed()[0], 0)
        self.other["vulns"] = []
        self.pillow["vulns"] = [self.finding]
        self.pillow["version"] = self.packages["pillow"] = "12.3.0"
        self.assertNotEqual(self.installed()[0], 0)

    def test_skips_missing_extra_duplicate_or_mismatched_inventory_fail(self):
        for entries in ([], [self.pillow], [self.pillow, self.other, self.other],
                        [self.pillow, self.other | {"version": "2"}],
                        [self.pillow, self.other | {"skip_reason": "private"}],
                        [self.pillow, {"name": "other", "skip_reason": "private"}],
                        [self.pillow, self.other, self.other | {"name": "unexpected"}]):
            with self.subTest(entries=entries):
                self.report["dependencies"] = entries
                self.assertNotEqual(self.installed()[0], 0)

    def test_incomplete_or_inconsistent_results_never_pass(self):
        for raw in ("", "private", "{}", '{"dependencies": [], "dependencies": [], "fixes": []}'):
            self.assertNotEqual(self.installed(raw=raw)[0], 0)
        for status in (0, 2, -9):
            self.assertNotEqual(self.installed(status)[0], 0)
        self.pillow["vulns"] = []
        self.assertNotEqual(self.installed(1)[0], 0)
        self.report["fixes"] = [{}]
        self.assertNotEqual(self.installed(0)[0], 0)

    def test_installed_inventory_checks_normalized_names_and_all_pins(self):
        lock = SimpleNamespace(read_text=lambda **_: "  example_pkg==1\nsecond==2\n")
        packages = [SimpleNamespace(name="Example.Pkg", version="1"),
                    SimpleNamespace(name="second", version="2")]
        with patch.object(audit, "LOCKS", (lock,)), patch.object(
            audit.metadata, "distributions", return_value=packages
        ):
            self.assertEqual(len(audit.installed_packages()), 2)
            packages.append(packages[0])
            with self.assertRaises(ValueError):
                audit.installed_packages()
            packages.pop()
            packages[0].version = "0"
            with self.assertRaises(ValueError):
                audit.installed_packages()

    def test_weekly_failure_stops_before_unverified_scan(self):
        ok = subprocess.CompletedProcess([], 0, "", "")
        failed = subprocess.CompletedProcess([], 1, "", "private")
        for failed_step in (0, 2, 5, 6, 7):
            with self.subTest(step=failed_step), patch.object(
                audit, "run", side_effect=[ok] * failed_step + [failed]
            ):
                self.assertNotEqual(audit.main([]), 0)
        self.assertNotIn("private", self.err.getvalue())

    def test_weekly_installs_every_lock_and_reuses_the_installed_gate(self):
        with patch.object(audit, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            self.assertEqual(audit.main([]), 0)
        venv = Path(run.call_args_list[0].args[0][-1])
        python = str(venv / "bin/python")
        self.assertEqual(run.call_args_list[1:], [
            *(call([python, "-m", "pip", "install", "--require-hashes", "-r", str(audit.ROOT / name)])
              for name in ("requirements-bootstrap.txt", "requirements.txt",
                           "requirements-test.txt", "requirements-audit.txt")),
            call([python, "-I", str(audit.BACKPORT), "install"]),
            call([python, "-m", "pip", "check"]),
            call([python, "-I", str(Path(audit.__file__).resolve()), "installed"]),
        ])
        self.assertFalse(venv.parent.exists())
