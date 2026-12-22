"""The temporary audit exception for GHSA-rr9w-vmjp-9cg9 / CVE-2026-137940 (owner 2026-12-22; docs/backend-security-audit.md,
"DEP-PILLOW"): dividing in pillow's ImageMath can crash the process, and no fixed release exists yet. The exception holds
only while all of this is true: it covers this one advisory and ends by itself; nothing the application loads uses ImageMath;
and a TIFF, which an attack needs, reaches no decoder.

When pillow is upgraded: remove the exception from ci.yml and delete the first section here. The rest stays."""

import ast
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from app.core.errors import ApiError
from app.onboarding.images import ALLOWED_TYPES, SPECS, check_declared, process
from app.soundboard import rules
from app.uploads.media import sniff_image
from tests.onboarding.tiff import TIFF

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"
ADVISORY = "GHSA-rr9w-vmjp-9cg9"
VULNERABLE = re.compile(r"ImageMath|_imagingmath")

# ── the exception ───────────────────────────────────────────────────────────────────────────────────────────────

STEPS = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["dependency-audit"]["steps"]
AUDIT = next(s for s in STEPS if "pip-audit" in s.get("run", ""))


def test_only_this_advisory_is_exempt_and_the_javascript_audit_still_runs():
    text = "\n".join(p.read_text(encoding="utf-8") for p in (REPO / ".github").rglob("*") if p.is_file())
    ids = re.findall(r"--ignore-vuln[\s=]+([^\s\"']+)", text)
    assert [i for i in ids if i != "<id>"] == [ADVISORY]  # "<id>": the job's own comment
    node = next(s for s in STEPS if "pnpm audit" in s.get("run", ""))
    assert STEPS.index(node) > STEPS.index(AUDIT) and "pnpm audit --audit-level high" in node["run"]
    for step in STEPS:  # nothing in the job is optional or allowed to fail
        assert "if" not in step and "continue-on-error" not in step
    assert "||" not in AUDIT["run"] + node["run"]


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX bash (CI runs it)")
@pytest.mark.parametrize("today,runs", [("2026-12-22", True), ("2027-01-08", True), ("2027-01-09", False),
                                        ("2027-01-10", False), ("2028-01-01", False)])
def test_the_exception_ends_by_itself_on_9_january_2027(today, runs):
    """The step exactly as CI runs it, with only the date and the two programs replaced."""
    fakes = f"date() {{ echo {today}; }}\npip() {{ :; }}\npip-audit() {{ echo \"AUDIT $*\"; }}\n"
    r = subprocess.run([shutil.which("bash"), "-eo", "pipefail", "-c", fakes + AUDIT["run"]], capture_output=True, text=True,
                       timeout=30)
    if runs:
        assert r.returncode == 0 and r.stdout.count("AUDIT ") == 1 and f"--ignore-vuln {ADVISORY} -r " in r.stdout
        assert "backend/requirements.txt" in r.stdout and "backend/requirements-dev.txt" in r.stdout
    else:
        assert r.returncode != 0 and "has expired" in r.stdout and "AUDIT" not in r.stdout


def test_the_exception_is_removed_with_the_upgrade():
    """The advisory covers pillow up to 13.0.0: any other pin means the exception has done its job."""
    pin = re.search(r"^pillow==(\S+)$", (BACKEND / "requirements.txt").read_text(encoding="utf-8"), re.M)[1]
    assert pin == "13.0.0", "pillow changed: remove the audit exception from ci.yml and this section"


# ── ImageMath is never used ─────────────────────────────────────────────────────────────────────────────────────

def _python_files() -> list[Path]:
    return [p for d in ("backend/app", "backend/scripts", "database", "deploy", ".github") for p in (REPO / d).rglob("*.py")
            if "tests" not in p.relative_to(REPO).parts]


def test_no_application_code_names_imagemath_and_one_module_uses_pillow():
    users = set()
    files = _python_files()
    assert len(files) > 200
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert not VULNERABLE.search(text), path
        for node in ast.walk(ast.parse(text)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            if any(n.split(".")[0] == "PIL" for n in names):
                users.add(path.relative_to(REPO).as_posix())
        assert not re.search(r"""(import_module|__import__)\(\s*["']PIL""", text), path
    assert users == {"backend/app/onboarding/images.py"}, "a new pillow user: check it against the exception first"


def test_no_installed_dependency_names_imagemath():
    """Every pinned distribution but pillow itself, read from the installed files."""
    pins = [m[1] for f in ("requirements.txt", "requirements-dev.txt")
            for m in re.finditer(r"^([\w.-]+)==", (BACKEND / f).read_text(encoding="utf-8"), re.M)]
    read = 0
    for name in set(pins) - {"pillow", "uvloop" if os.name == "nt" else ""}:  # uvloop has no Windows build
        dist = importlib.metadata.distribution(name)
        for f in dist.files or []:
            if f.suffix == ".py":
                read += 1
                text = Path(dist.locate_file(f)).read_text(encoding="utf-8", errors="replace")
                assert not VULNERABLE.search(text), (name, str(f))
    assert read > 1000


PROBE = '''
import importlib, io, json, pkgutil, sys

class Refuse:
    def find_spec(self, name, path=None, target=None):
        if name in ("PIL.ImageMath", "PIL._imagingmath"):
            raise AssertionError("ImageMath was imported")

sys.meta_path.insert(0, Refuse())
try:
    import PIL.ImageMath
except AssertionError:
    pass
else:
    raise SystemExit("the control failed: the import was not refused")

import app
modules = [m.name for m in pkgutil.walk_packages(app.__path__, "app.", onerror=lambda n: sys.exit("cannot import " + n))
           if not m.name.endswith("__main__")]
for name in modules:
    importlib.import_module(name)

from PIL import Image
from app.onboarding.images import process
MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
MODES = {"JPEG": ("L", "RGB", "CMYK"), "PNG": ("1", "L", "LA", "P", "RGB", "RGBA", "I;16"), "WEBP": ("RGB", "RGBA")}
done = 0
for fmt, modes in MODES.items():
    for mode in modes:
        for kind, size in (("profile", (300, 200)), ("background", (1920, 1080))):
            out = io.BytesIO()
            Image.new(mode, size).save(out, fmt)
            process(kind, out.getvalue(), MIME[fmt])
            done += 1
for kind, size in (("profile", (300, 200)), ("background", (1920, 1080))):  # MPO: several JPEGs in one JPEG file
    out = io.BytesIO()
    Image.new("RGB", size, "red").save(out, "MPO", save_all=True, append_images=[Image.new("RGB", size, "blue")])
    assert Image.open(io.BytesIO(out.getvalue()), formats=["JPEG"]).format == "MPO"
    process(kind, out.getvalue(), "image/jpeg")
    done += 1
loaded = [m for m in sys.modules if m.startswith("PIL.") and "math" in m.lower()]
print(json.dumps({"modules": len(modules), "images": done, "loaded": loaded}))
'''


def test_the_running_application_never_loads_imagemath():
    """A fresh process in which importing ImageMath is an error loads every application module, and with them every
    dependency they import, then takes every accepted format and pixel mode, and an MPO sent as a JPEG, through both image kinds."""
    r = subprocess.run([sys.executable, "-B", "-c", PROBE], cwd=BACKEND, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:] + r.stdout[-500:]
    out = json.loads(r.stdout.splitlines()[-1])
    assert out["modules"] > 100 and out["images"] == 26 and out["loaded"] == []


# ── a TIFF reaches no decoder ───────────────────────────────────────────────────────────────────────────────────

BIG_ENDIAN, BIG_TIFF = b"MM\x00*" + TIFF[4:], b"II+\x00" + TIFF[4:]


def test_the_accepted_formats_are_exactly_these():
    assert ALLOWED_TYPES == {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
    assert set(SPECS) == {"profile", "background"}  # the agency logo is processed as a profile picture
    assert "image/tiff" not in rules.IMAGE_TYPES


@pytest.mark.parametrize("data", [TIFF, BIG_ENDIAN, BIG_TIFF])
@pytest.mark.parametrize("declared", ["image/tiff", "image/png", "image/jpeg", "image/jpg", "image/webp", None])
@pytest.mark.parametrize("kind", ["profile", "background"])
def test_a_tiff_is_refused_whatever_it_is_called(kind, declared, data):
    with pytest.raises(ApiError) as exc:
        process(kind, data, declared)
    assert exc.value.status == 415
    assert sniff_image(data) is None  # the soundboard and donor uploads accept only what this names


@pytest.mark.parametrize("kind", ["profile", "background"])
def test_a_tiff_is_refused_by_its_declared_type_before_the_body_is_read(kind):
    with pytest.raises(ApiError) as exc:
        check_declared(kind, "image/tiff", "100")
    assert exc.value.status == 415


@pytest.mark.parametrize("header,declared", [
    (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "image/png"), (b"\xff\xd8\xff\xe0", "image/jpeg"), (b"RIFF", "image/webp")])
def test_a_tiff_behind_the_first_bytes_of_an_accepted_format_is_refused(header, declared):
    data = header + TIFF
    if header == b"RIFF":  # a complete WebP frame around it
        data = b"RIFF" + (len(TIFF) + 12).to_bytes(4, "little") + b"WEBPVP8 " + len(TIFF).to_bytes(4, "little") + TIFF
    assert sniff_image(data) == declared  # it does pass the signature check
    with pytest.raises(ApiError) as exc:
        process("profile", data, declared)
    assert (exc.value.status, exc.value.reason) == (422, "image_corrupt")  # opened as that format only (JPEG: also MPO)
