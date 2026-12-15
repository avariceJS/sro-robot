from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from desktop.kad.publish import BASE, DESCRIPTOR, install


def descriptor(version, publisher="SRO"):
    return f"""<AppInstaller xmlns="http://schemas.microsoft.com/appx/appinstaller/2018"
        Version="{version}" Uri="{BASE}{DESCRIPTOR}">
        <MainPackage Name="SROOffice.Kad" Publisher="{publisher}" ProcessorArchitecture="x64"
         Version="{version}" Uri="{BASE}SroKad-{version}.msix"/>
        </AppInstaller>""".encode()


class DesktopFeedTests(unittest.TestCase):
    def test_release_is_monotonic_and_retries_cannot_change_existing_bytes(self):
        with TemporaryDirectory() as root:
            directory = Path(root)
            old = descriptor("0.3.10.0")
            new = descriptor("0.3.11.0")
            with self.assertRaises(ValueError):
                install(directory, DESCRIPTOR, old)
            for _ in range(2):
                install(directory, "SroKad-0.3.10.0.msix", b"first")
                install(directory, DESCRIPTOR, old)
            with self.assertRaises(ValueError):
                install(directory, "SroKad-0.3.10.0.msix", b"replacement")
            install(directory, "SroKad-0.3.11.0.msix", b"second")
            for invalid in [descriptor("0.3.11.0", "Other"), new.replace(BASE.encode(), b"http://invalid/")]:
                with self.assertRaises(ValueError):
                    install(directory, DESCRIPTOR, invalid)
            self.assertEqual((directory / DESCRIPTOR).read_bytes(), old)
            install(directory, DESCRIPTOR, new)
            with self.assertRaises(ValueError):
                install(directory, DESCRIPTOR, old)
            self.assertEqual((directory / DESCRIPTOR).read_bytes(), new)
            self.assertEqual((directory / "SroKad-0.3.10.0.msix").read_bytes(), b"first")
