from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from desktop.kad.publish import BASE, DESCRIPTOR, install, receive


def descriptor(version, publisher="SRO"):
    return f"""<AppInstaller xmlns="http://schemas.microsoft.com/appx/appinstaller/2018"
        Version="{version}" Uri="{BASE}{DESCRIPTOR}">
        <MainPackage Name="SROOffice.Kad" Publisher="{publisher}" ProcessorArchitecture="x64"
         Version="{version}" Uri="{BASE}SroKad-{version}.msix"/>
        <UpdateSettings><OnLaunch HoursBetweenUpdateChecks="0"/><AutomaticBackgroundTask/></UpdateSettings>
        </AppInstaller>""".encode()


class DesktopFeedTests(unittest.TestCase):
    def test_forced_command_only_accepts_named_files_and_the_office_publisher(self):
        with TemporaryDirectory() as root:
            directory = Path(root)
            name = "SroKad-0.3.11.0.msix"
            body = b"synthetic"
            key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
            (directory / "signer.pem").write_bytes(key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
            self.enterContext(patch("desktop.kad.publish.__file__", str(directory / "publish.py")))

            def signed(filename, data):
                record = f"{filename} {sha256(data).hexdigest()}"
                sig = key.sign(f"SRO-KAD-v1 {record}".encode(), padding.PKCS1v15(), hashes.SHA256())
                return f"publish {record} {sig.hex()}"

            command = signed(name, body)
            for invalid in ["", "sh", command.replace(name, "../" + name), command + ";id",
                            command.replace("0.3.11", "0.3.12")]:
                with self.assertRaises(ValueError):
                    receive(directory, invalid, BytesIO(body))
            with self.assertRaises(ValueError):
                receive(directory, command, BytesIO(b"changed"))
            self.assertFalse((directory / name).exists())
            receive(directory, command, BytesIO(body))
            xml = descriptor("0.3.11.0", "CN=SRO Office KAD")
            for invalid in [descriptor("0.3.11.0", "CN=SRO KAD CI Only"),
                            xml.replace(b"</AppInstaller>", b"<UpdateUris/></AppInstaller>")]:
                with self.assertRaises(ValueError):
                    receive(directory, signed(DESCRIPTOR, invalid), BytesIO(invalid))
            receive(directory, signed(DESCRIPTOR, xml), BytesIO(xml))
            self.assertTrue((directory / DESCRIPTOR).is_file())
            setup = "SroKadSetup-0.3.12.exe"
            command = signed(setup, body)
            activate = command.replace("publish ", "activate ")
            with self.assertRaises(ValueError):
                receive(directory, activate, BytesIO())
            receive(directory, command, BytesIO(body))
            latest = directory / "SroKadSetup.exe"
            self.assertFalse(latest.exists())
            for bad in [activate.replace("12.exe", "13.exe"),
                        signed(setup, b"wrong").replace("publish ", "activate ")]:
                with self.assertRaises(ValueError):
                    receive(directory, bad, BytesIO())
            for _ in range(2):
                receive(directory, activate, BytesIO())
            self.assertEqual(latest.read_bytes(), body)
            self.assertEqual(json.loads((directory / "setup.json").read_bytes()), {
                "version": "0.3.12", "sha256": sha256(body).hexdigest(),
                "signature": command.split()[-1],
            })
            newer = signed("SroKadSetup-0.4.0.exe", b"new")
            receive(directory, newer, BytesIO(b"new"))
            receive(directory, newer.replace("publish ", "activate "), BytesIO())
            with self.assertRaises(ValueError):
                receive(directory, activate, BytesIO())
            self.assertEqual(latest.read_bytes(), b"new")
            self.assertEqual((directory / DESCRIPTOR).read_bytes(), xml)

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
