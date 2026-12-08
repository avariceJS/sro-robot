#!/usr/bin/env python3
"""Build the optional local macOS Vision executable from the checked-out source."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sro_robot.core.photo_rescan import _VISION_SWIFT, vision_binary_path, vision_build_directory_owned


def main() -> None:
    if sys.platform != "darwin":
        raise SystemExit("The local Vision executable requires macOS.")
    snapshot = _VISION_SWIFT.read_bytes()
    target = vision_binary_path(snapshot)
    local = target.parent.parent
    local.mkdir(mode=0o700, exist_ok=True)
    if not vision_build_directory_owned(local, 0o022):
        raise SystemExit("The local runtime directory must be owned and writable only by the current user.")
    target.parent.mkdir(mode=0o700, exist_ok=True)
    if not vision_build_directory_owned(target.parent, 0o077):
        raise SystemExit("The local Vision build directory must be private and owned by the current user.")
    with TemporaryDirectory(dir=target.parent) as tmp:
        source = Path(tmp) / _VISION_SWIFT.name
        source.write_bytes(snapshot)
        binary = Path(tmp) / "vision"
        subprocess.run(["/usr/bin/swiftc", "-O", str(source), "-o", str(binary)], check=True, timeout=60)
        if target != vision_binary_path():
            raise SystemExit("Vision source changed during compilation. Run the build again.")
        binary.chmod(0o700)
        binary.replace(target)
    print("Built the local Vision executable for the current macOS version and source.")


if __name__ == "__main__":
    main()
