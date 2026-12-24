#!/usr/bin/env python3
"""Audit every installed dependency and require proof for the Pillow backport."""

from __future__ import annotations

import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
BACKPORT = ROOT / "scripts/ops/pillow_backport.py"
LOCKS = tuple(ROOT / f"requirements{suffix}.txt" for suffix in ("-bootstrap", "", "-test", "-audit"))
CVE = "CVE-2026-137940"
ADVISORY = "GHSA-rr9w-vmjp-9cg9"


def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("PIP_AUDIT_", "PIPAPI_", "PYTHONPATH", "PYTHONHOME"))}
    return subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, text=True, timeout=900)


def installed_packages() -> dict[str, str]:
    # Only the installed audit environment needs packaging.
    from packaging.utils import canonicalize_name

    installed = {}
    for dist in metadata.distributions():
        name = canonicalize_name(dist.name, validate=True)
        if name in installed or not dist.version:
            raise ValueError("ambiguous distribution")
        installed[name] = dist.version
    # Check every pin even if a later install replaced an earlier requirement.
    for path in LOCKS:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith(("#", "--hash=")):
                continue
            name, version = line.split()[0].split("==")
            if installed.get(canonicalize_name(name, validate=True)) != version:
                raise ValueError("missing or changed dependency pin")
    return installed


def unique_keys(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate audit key")
    return result


def audit_installed() -> int:
    scan = run([sys.executable, "-m", "pip_audit", "--local", "--vulnerability-service",
                "pypi", "--strict", "--format", "json"])
    print(f"pip-audit (strict, PyPI) exit={scan.returncode}", file=sys.stderr)
    report = json.loads(scan.stdout, object_pairs_hook=unique_keys)
    if (set(report) != {"dependencies", "fixes"} or report["fixes"] != []
            or not isinstance(report["dependencies"], list) or not report["dependencies"]):
        raise ValueError("invalid scanner report")
    observed = {}
    findings = []
    for dep in report["dependencies"]:
        if set(dep) != {"name", "version", "vulns"} or not isinstance(dep["vulns"], list):
            raise ValueError("skipped or malformed dependency")
        name = dep["name"]
        if name in observed:
            raise ValueError("duplicate dependency")
        observed[name] = dep["version"]
        findings.extend((name, finding) for finding in dep["vulns"])

    # Keep all raw findings visible, including the one requiring a separate proof.
    print(json.dumps(report, ensure_ascii=True), flush=True)
    if scan.returncode != int(bool(findings)) or observed != installed_packages():
        raise ValueError("scanner exit status or coverage mismatch")
    if findings:
        name, finding = findings[0]
        if (len(findings) != 1 or name != "pillow" or observed[name] != "13.0.0"
                or set(finding) != {"id", "aliases", "fix_versions", "description"}
                or finding["id"] != CVE or finding["aliases"] != [ADVISORY]
                or finding["fix_versions"] != [] or not isinstance(finding["description"], str)):
            print("Unremediated advisory or upstream fix available.", file=sys.stderr)
            return 1
    if observed.get("pillow") == "13.0.0":
        if run([sys.executable, "-I", str(BACKPORT), "verify"]).returncode:
            print("Pillow backport verification failed.", file=sys.stderr)
            return 1
        print(f"{CVE} Pillow 13.0.0 backport verified in the audited environment.")
    print(f"Audited {len(observed)} distributions. Raw findings={len(findings)}, unremediated=0.")
    return 0


def audit_locks() -> int:
    with tempfile.TemporaryDirectory(prefix="sro-pip-audit-") as scratch:
        python = str(Path(scratch) / "venv/bin/python")
        if run([sys.executable, "-m", "venv", str(Path(scratch) / "venv")]).returncode:
            raise RuntimeError("venv creation failed")
        for path in LOCKS:
            print(f"{path.name} sha256={hashlib.sha256(path.read_bytes()).hexdigest()}", flush=True)
            if run([python, "-m", "pip", "install", "--require-hashes", "-r", str(path)]).returncode:
                print(f"Hash-locked installation failed for {path.name}.", file=sys.stderr)
                return 2
        if run([python, "-I", str(BACKPORT), "install"]).returncode:
            print("Pillow backport installation failed.", file=sys.stderr)
            return 2
        if run([python, "-m", "pip", "check"]).returncode:
            print("Installed dependency check failed.", file=sys.stderr)
            return 2
        audit = run([python, "-I", str(Path(__file__).resolve()), "installed"])
        print(audit.stdout, end="")
        if audit.returncode:
            print("Installed dependency audit failed.", file=sys.stderr)
        return audit.returncode


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        if not args:
            return audit_locks()
        if args == ["installed"]:
            return audit_installed()
        print("Usage: audit_python_dependencies.py [installed]", file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired, RuntimeError, TypeError, ValueError, KeyError) as exc:
        print(f"Dependency audit incomplete ({type(exc).__name__}).", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
