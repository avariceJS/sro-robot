"""Assemble the sandbox preloads from the exact store helper, without local preview code."""
import argparse
from io import BytesIO
import json
from pathlib import Path
import shutil
import sys
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from app.kad_helper_package import STORE_ORIGIN, store_archive  # noqa: E402


def build(local: bool) -> None:
    origin = "http://127.0.0.1:8000" if local else STORE_ORIGIN
    output = HERE / "out" / "app"
    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True)
    for name in ("main.cjs", "windows.cjs", "adapter.cjs", "updates.cjs"):
        shutil.copyfile(HERE / name, output / name)

    shutil.copyfile(HERE.parents[1] / "app/web/static/SroKad.cer", output / "SroKad.cer")

    with ZipFile(BytesIO(store_archive("chrome"))) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        package = {
            "name": "sro-kad-local" if local else "sro-kad",
            "version": json.loads((HERE / "package.json").read_text())["version"],
            "helperVersion": manifest["version"],
            "main": "main.cjs",
            "office": origin,
        }
        (output / "package.json").write_text(json.dumps(package), encoding="utf-8")
        (output / "icon.png").write_bytes(archive.read("icons/icon-128.png"))

        def script(name):
            text = archive.read(name).decode()
            if local and name in ("service.js", "bridge.js"):
                if text.count(STORE_ORIGIN) != 1:
                    raise ValueError(f"Unexpected office binding in {name}")
                text = text.replace(STORE_ORIGIN, origin)
            return text

        worker = ["protocol.js", "native-pdf.js", "bridge.js", "background.js"]
        (output / "worker.cjs").write_text("\n".join(map(script, worker)), encoding="utf-8")
        preload = (HERE / "preload.cjs").read_text(encoding="utf-8")
        for role, host, entry in [
            ("office", origin, "service.js"),
            ("kad", "https://kad.arbitr.ru", "content.js"),
        ]:
            files = next(row["js"] for row in manifest["content_scripts"] if entry in row["js"])
            parts = [f"if (process.isMainFrame && location.origin === {json.dumps(host)}) {{",
                     f"const version = {json.dumps(package['helperVersion'])};", preload]
            if role == "kad":
                parts.extend(["contextBridge.executeInMainWorld({func: () => {", script("kad-runtime.js"), "}});"])
            parts.append("window.addEventListener('DOMContentLoaded', () => {")
            parts.extend(map(script, files))
            parts.append("}, {once: true});\n}")
            (output / f"{role}.cjs").write_text("\n".join(parts), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local", action="store_true", help="Separate loopback development app")
    build(parser.parse_args().local)
