"""Publish the Windows-verified, signed update on the pinned static host. No Office restart."""
import argparse
from hashlib import sha256
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from urllib.request import urlopen
import xml.etree.ElementTree as ET

BASE = "https://sro-office.ru/kad-desktop/"
DESCRIPTOR = "SroKad.appinstaller"
DIRECTORY = Path("/var/www/sro-office/kad-desktop")


def identity(xml: bytes):
    root = ET.fromstring(xml)
    package = root.find("{http://schemas.microsoft.com/appx/appinstaller/2018}MainPackage")
    version = root.get("Version", "")
    if (root.get("Uri") != BASE + DESCRIPTOR or package is None
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", version)
            or package.get("Name") != "SROOffice.Kad" or not package.get("Publisher")
            or package.get("ProcessorArchitecture") != "x64" or package.get("Version") != version
            or package.get("Uri") != BASE + f"SroKad-{version}.msix"):
        raise ValueError("Invalid installer identity")
    return package.get("Publisher"), tuple(map(int, version.split(".")))


def install(directory, name, data):
    # The server serializes both reads and replacements. Never overwrite another
    # publisher, downgrade a client or reuse a version for different bytes.
    import fcntl

    with (directory / ".publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target = directory / name
        if target.exists() and target.read_bytes() == data:
            return
        if name == DESCRIPTOR:
            publisher, version = identity(data)
            if target.exists():
                previous, current = identity(target.read_bytes())
                if publisher != previous or version <= current:
                    raise ValueError("Publisher changed or update is not newer")
            package = directory / ("SroKad-" + ".".join(map(str, version)) + ".msix")
            if not package.is_file():
                raise ValueError("Package missing")
        elif not re.fullmatch(r"SroKad-[0-9]+(?:\.[0-9]+){3}\.msix", name) or target.exists():
            raise ValueError("Invalid or conflicting package")
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stage:
            try:
                stage.write(data)
                stage.flush()
                os.fsync(stage.fileno())
                os.fchmod(stage.fileno(), 0o644)
                os.replace(stage.name, target)
            finally:
                Path(stage.name).unlink(missing_ok=True)


def publish(feed, key):
    hosts = Path(__file__).resolve().parents[2] / "deploy/cloud/sro-office_known_hosts"
    ssh = ["ssh", "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
           "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={hosts}",
           "-o", "ConnectTimeout=20", "srokad@82.148.241.37"]
    xml = (feed / DESCRIPTOR).read_bytes()
    _, version = identity(xml)
    name = "SroKad-" + ".".join(map(str, version)) + ".msix"
    script = Path(__file__).read_text(encoding="utf-8")
    for filename in (name, DESCRIPTOR):
        data = (feed / filename).read_bytes()
        digest = sha256(data).hexdigest()
        command = shlex.join(["python3", "-c", script, "--receive", filename, digest])
        receipt = subprocess.run([*ssh, command], input=data, timeout=300)
        with urlopen(BASE + filename, timeout=90) as response:
            if response.geturl() != BASE + filename or sha256(response.read(len(data) + 1)).hexdigest() != digest:
                raise RuntimeError(f"Delivery not confirmed for {filename}, SSH status {receipt.returncode}")
        print(f"Verified {filename} sha256={digest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receive", nargs=2)
    parser.add_argument("--key", type=Path)
    args = parser.parse_args()
    if args.receive:
        filename, expected = args.receive
        payload = sys.stdin.buffer.read()
        if sha256(payload).hexdigest() != expected:
            raise ValueError("Incomplete transfer")
        install(DIRECTORY, filename, payload)
    elif args.key:
        publish(Path("out/feed"), args.key)
    else:
        parser.error("Provide the dedicated deployment identity with --key")
