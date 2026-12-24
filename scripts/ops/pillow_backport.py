"""Apply the upstream ImageMath overflow fix to the locked Pillow wheel.

Keep the real PyPI version visible to the scanner. Remove this backport and
its proof requirement together when a fixed, audited wheel replaces 13.0.0.
"""
import argparse
import base64
import csv
import hashlib
import importlib.metadata
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import urllib.request

URL = ("https://files.pythonhosted.org/packages/ce/a4/"
       "9cc30690a394a8305e8be4c9036aa16d0dfddadd09079860b582f562496d/pillow-13.0.0.tar.gz")
SDIST = "cdcd1ba258178f7356d74170c9a81ba4eab6a5d55748bc402a5a2a6fe6be3510"
FIXED = "825a2df30f1c4957cdfa803269040bcbc7d3a2c9bb0ae6af6d997a75bf90078e"
# https://github.com/python-pillow/Pillow/commit/f1d7ae17507a9131ee5f7599dd045a6ef4d40e08
OPERATORS = rb"""/* Handle potential overflow of INT32_MIN / -1 */
#define DIV_I(type, v1, v2) \
    ((v2) == 0) ? 0 : ((v2) == -1 && (v1) == INT32_MIN) ? INT32_MIN : (v1) / (v2)
#define DIV_F(type, v1, v2) ((v2) == 0.0F) ? 0.0F : (v1) / (v2)

#define MOD_I(type, v1, v2) ((v2) == 0 || (v2) == -1) ? 0 : (v1) % (v2)
#define MOD_F(type, v1, v2) ((v2) == 0.0F) ? 0.0F : fmod((v1), (v2))

"""


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def build():
    cache = os.getenv("PILLOW_SDIST")
    if cache:
        data = Path(cache).read_bytes()
    else:
        with urllib.request.urlopen(URL, timeout=120) as response:
            data = response.read(50_000_000)
    require(sha(data) == SDIST, "Wrong Pillow source archive")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        headers = root / "libImaging"
        headers.mkdir()
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            def read(name):
                return archive.extractfile("pillow-13.0.0/src/" + name).read()
            for name in ("Imaging.h", "ImPlatform.h", "Mode.h", "Arrow.h", "ImagingUtils.h"):
                (headers / name).write_bytes(read("libImaging/" + name))
            source = read("_imagingmath.c")
        source = source.replace(b"#include <math.h>", b"#include <stdint.h>\n#include <math.h>")
        source = source[:source.index(b"#define DIV_I")] + OPERATORS + source[source.index(b"static int\npowi"):]
        require(sha(source) == FIXED, "Unexpected ImageMath patch result")
        (root / "_imagingmath.c").write_bytes(source)
        flags = ["-bundle", "-undefined", "dynamic_lookup"] if sys.platform == "darwin" else ["-shared"]
        subprocess.run(["cc", "-O2", "-fPIC", "-fwrapv", "-I" + sysconfig.get_path("include"),
                        *flags, "_imagingmath.c", "-o", "fixed.so", "-lm"], cwd=root, check=True, timeout=60)
        return (root / "fixed.so").read_bytes()


def record_hash(data):
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")


def replace(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(data)
    temporary = Path(out.name)
    try:
        temporary.chmod(mode)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def apply(action):
    prefix = Path(sys.prefix).resolve()
    dist = importlib.metadata.distribution("pillow")
    require(sys.prefix != sys.base_prefix and dist.version == "13.0.0", "Expected locked Pillow in a venv")
    extension = "PIL/_imagingmath" + sysconfig.get_config_var("EXT_SUFFIX")
    binary = Path(dist.locate_file(extension))
    record, = (Path(dist.locate_file(p)) for p in dist.files if p.name == "RECORD")
    for path in (binary, record):
        require(path.resolve().is_relative_to(prefix) and not path.is_symlink(), "Non-local wheel path")
    receipt = prefix / ".pillow-backport.json"
    original = binary.read_bytes()
    rows = list(csv.reader(record.read_text().splitlines()))
    row, = (r for r in rows if r[0] == extension)
    require(row[1:] == [record_hash(original), str(len(original))], "Pillow wheel RECORD mismatch")
    if action != "check":
        built = build()
        if action == "install" and not receipt.exists():
            require(original != built, "Expected an original locked wheel")
            replace(binary, built, 0o755)
            row[1:] = [record_hash(built), str(len(built))]
            output = io.StringIO()
            csv.writer(output).writerows(rows)
            replace(record, output.getvalue().encode(), 0o644)
            replace(receipt, json.dumps(dict(original=sha(original), patched=sha(built),
                                             source=SDIST, fixed=FIXED)).encode(), 0o644)
        require(binary.read_bytes() == built, "ImageMath does not match the independent build")
    proof = json.loads(receipt.read_text())
    digest = sha(binary.read_bytes())
    require(proof["patched"] == digest and proof["original"] != digest and
            proof["source"] == SDIST and proof["fixed"] == FIXED, "Unverified Pillow backport")
    # Exercise both upstream regression cases in this fresh isolated interpreter.
    from PIL import Image, ImageMath, _imagingmath
    require(Path(_imagingmath.__file__).resolve() == binary.resolve(), "Unexpected loaded ImageMath")
    m = Image.new("I", (1, 1), -(2**31))
    n = Image.new("I", (1, 1), -1)
    for operation, expected in ((lambda p: p["m"] / p["n"], -(2**31)), (lambda p: p["m"] % p["n"], 0)):
        result = ImageMath.lambda_eval(operation, m=m, n=n)
        require(result.mode == "I" and result.getpixel((0, 0)) == expected, "ImageMath regression")
    print(f"Pillow 13.0.0 CVE-2026-137940 backport {action} passed sha256={digest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("install", "verify", "check"))
    apply(parser.parse_args().action)
