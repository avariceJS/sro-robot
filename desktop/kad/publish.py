"""Publish the Windows-verified, signed update on the pinned static host. No Office restart."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.request import urlopen
import xml.etree.ElementTree as ET

BASE = "https://sro-office.ru/kad-desktop/"
DESCRIPTOR = "SroKad.appinstaller"
DIRECTORY = Path("/var/www/sro-office/kad-desktop")
SETUP = r"SroKadSetup-((?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2})\.exe"
LATEST = "SroKadSetup.exe"
INDEX = "setup.json"


def identity(xml: bytes):
    root = ET.fromstring(xml)
    ns = "{http://schemas.microsoft.com/appx/appinstaller/2018}"
    package = root.find(ns + "MainPackage")
    version = root.get("Version", "")
    if (root.tag != ns + "AppInstaller" or root.get("Uri") != BASE + DESCRIPTOR or package is None
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", version)
            or package.get("Name") != "SROOffice.Kad" or not package.get("Publisher")
            or package.get("ProcessorArchitecture") != "x64" or package.get("Version") != version
            or package.get("Uri") != BASE + f"SroKad-{version}.msix"):
        raise ValueError("Invalid installer identity")
    if (set(root.attrib) != {"Uri", "Version"}
            or set(package.attrib) != {"Name", "Publisher", "ProcessorArchitecture", "Version", "Uri"}
            or len(package) or [c.tag for c in root] != [ns + "MainPackage", ns + "UpdateSettings"]
            or root[1].attrib or [c.tag for c in root[1]] != [ns + "OnLaunch", ns + "AutomaticBackgroundTask"]
            or root[1][0].attrib != {"HoursBetweenUpdateChecks": "0"} or root[1][1].attrib
            or any(len(c) for c in root[1])):
        raise ValueError("Unexpected installer update policy")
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
        elif target.exists() or not (re.fullmatch(r"SroKad-[0-9]+(?:\.[0-9]+){3}\.msix", name)
                                     or re.fullmatch(SETUP, name)):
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


def activate_setup(directory, filename, digest, signature):
    """Expose the HTTPS-verified immutable file and its signed update record."""
    import fcntl

    version = re.fullmatch(SETUP, filename)[1]
    record = {"version": version, "sha256": digest, "signature": signature}
    with (directory / ".publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        package = directory / filename
        if not package.is_file() or sha256(package.read_bytes()).hexdigest() != digest:
            raise ValueError("Missing or corrupt setup")
        index = directory / INDEX
        if index.exists():
            old = json.loads(index.read_bytes())
            if old != record and tuple(map(int, old["version"].split("."))) >= tuple(map(int, version.split("."))):
                raise ValueError("Setup downgrade or version conflict")
        # A retry repairs an interrupted alias switch without copying the executable.
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            stage = Path(tmp)
            os.link(package, stage / LATEST)
            (stage / INDEX).write_text(json.dumps(record), encoding="ascii")
            (stage / INDEX).chmod(0o644)
            os.replace(stage / INDEX, index)
            os.replace(stage / LATEST, directory / LATEST)


def receive(directory, command, stream):
    match = re.fullmatch(
        r"(publish|activate) (SroKad(?:\.appinstaller|-[0-9]{1,5}(?:\.[0-9]{1,5}){3}\.msix"
        r"|Setup-[0-9]{1,5}(?:\.[0-9]{1,5}){2}\.exe)) ([a-f0-9]{64}) ([a-f0-9]{768})",
        command,
    )
    if not match:
        raise ValueError("Invalid publication request")
    action, filename, expected, signature = match.groups()
    if action == "activate" and not re.fullmatch(SETUP, filename):
        raise ValueError("Invalid activation request")
    with tempfile.NamedTemporaryFile() as proof:
        proof.write(bytes.fromhex(signature))
        proof.flush()
        verified = subprocess.run(
            ["openssl", "dgst", "-sha256", "-verify", str(Path(__file__).with_name("signer.pem")),
             "-signature", proof.name],
            input=f"SRO-KAD-v1 {filename} {expected}".encode("ascii"), stdout=subprocess.DEVNULL,
        )
        if verified.returncode:
            raise ValueError("Invalid delivery signature")
    if action == "activate":
        if stream.read(1):
            raise ValueError("Activation does not accept a payload")
        return activate_setup(directory, filename, expected, signature)
    limit = 8192 if filename == DESCRIPTOR else 256 * 1024 * 1024
    payload = stream.read(limit + 1)
    if not payload or len(payload) > limit or sha256(payload).hexdigest() != expected:
        raise ValueError("Invalid delivery")
    if filename == DESCRIPTOR and identity(payload)[0] != "CN=SRO Office KAD":
        raise ValueError("Incorrect publisher")
    install(directory, filename, payload)


def publish(feed, key):
    hosts = Path(__file__).with_name("known_hosts").resolve()
    ssh = ["ssh", "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
           "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={hosts}",
           "-o", "ConnectTimeout=20", "srokad@45.15.160.76"]
    setups = list(feed.glob("*.exe"))
    if setups:
        if len(setups) != 1 or (feed / DESCRIPTOR).exists() or not re.fullmatch(SETUP, setups[0].name):
            raise ValueError("Expected one unambiguous setup artifact")
        name = setups[0].name
        filenames = (name,)
    else:
        _, version = identity((feed / DESCRIPTOR).read_bytes())
        name = "SroKad-" + ".".join(map(str, version)) + ".msix"
        filenames = (name, DESCRIPTOR)
    for filename in filenames:
        data = (feed / filename).read_bytes()
        digest = sha256(data).hexdigest()
        signature = (feed / (filename + ".sig")).read_bytes().hex()
        command = f"publish {filename} {digest} {signature}"
        receipt = subprocess.run([*ssh, command], input=data, timeout=900 if filename == name else 300)
        with urlopen(BASE + filename, timeout=90) as response:
            if response.geturl() != BASE + filename or sha256(response.read(len(data) + 1)).hexdigest() != digest:
                raise RuntimeError(f"Delivery not confirmed for {filename}, SSH status {receipt.returncode}")
        print(f"Verified {filename} sha256={digest}")
    if setups:
        subprocess.run([*ssh, f"activate {name} {digest} {signature}"], input=b"", timeout=60, check=True)
        with urlopen(BASE + INDEX, timeout=30) as response:
            expected = {"version": re.fullmatch(SETUP, name)[1], "sha256": digest, "signature": signature}
            if response.geturl() != BASE + INDEX or json.loads(response.read(4096)) != expected:
                raise RuntimeError("Signed setup index not confirmed")
        with urlopen(BASE + LATEST, timeout=90) as response:
            if response.geturl() != BASE + LATEST or sha256(response.read(len(data) + 1)).hexdigest() != digest:
                raise RuntimeError("Setup download link not confirmed")
        print(f"Verified {INDEX} and {LATEST}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receive", action="store_true")
    parser.add_argument("--key", type=Path)
    args = parser.parse_args()
    if args.receive:
        receive(DIRECTORY, os.environ.get("SSH_ORIGINAL_COMMAND", ""), sys.stdin.buffer)
    elif args.key:
        publish(Path("out/feed"), args.key)
    else:
        parser.error("Provide the dedicated deployment identity with --key")
