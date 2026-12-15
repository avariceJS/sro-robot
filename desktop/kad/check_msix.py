"""Verify the actual Windows package against the tested build and its update feed."""
from hashlib import file_digest
from pathlib import Path
import sys
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from publish import identity


def verify(build, package, descriptor):
    xml = descriptor.read_bytes()
    publisher, parts = identity(xml)
    root = ET.fromstring(xml)
    namespace = {"": "http://schemas.microsoft.com/appx/appinstaller/2018"}
    launch = root.find("UpdateSettings/OnLaunch", namespace)
    if (launch is None or launch.get("HoursBetweenUpdateChecks") != "0"
            or root.find("UpdateSettings/AutomaticBackgroundTask", namespace) is None):
        raise ValueError("Missing launch or background update checks")
    version = ".".join(map(str, parts))
    if package.name != f"SroKad-{version}.msix":
        raise ValueError("Descriptor points to a different file")
    with ZipFile(package) as archive:
        if archive.testzip() or not archive.getinfo("AppxSignature.p7x").file_size:
            raise ValueError("Corrupt or unsigned package")
        manifest = ET.fromstring(archive.read("AppxManifest.xml"))
        app = manifest.find("./{*}Applications/{*}Application")
        info = manifest.find("{*}Identity")
        if (info is None or info.get("Name") != "SROOffice.Kad"
                or info.get("Version") != version or info.get("Publisher") != publisher
                or info.get("ProcessorArchitecture") != "x64" or app is None
                or app.get("Executable") != "SroKad.exe"
                or [p.get("Name") for p in app.iterfind(".//{*}Protocol")] != ["srokad"]):
            raise ValueError("Windows application, protocol or installer identity mismatch")
        for name in ("SroKad.exe", "resources/app.asar"):
            with archive.open(name) as packed, (build / name).open("rb") as original:
                if file_digest(packed, "sha256").digest() != file_digest(original, "sha256").digest():
                    raise ValueError(f"Package changed {name}")
    print(f"Verified SROOffice.Kad {version}, srokad protocol, executable and application archive")


if __name__ == "__main__":
    verify(*map(Path, sys.argv[1:]))
