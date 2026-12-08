"""deploy/invoice-scan/pdf_check.py (D2 step 2) on a corpus built at test time: no committed binaries, no malware
sample. Needs qpdf, fix-qdf and pikepdf (the CI job apt-installs qpdf and python3-pikepdf); skipped where they are
missing. ClamAV is not exercised here (see docs/agency-invoice-scan.md for the disposable-box checks)."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pikepdf = pytest.importorskip("pikepdf")
if not (shutil.which("qpdf") and shutil.which("fix-qdf")):
    pytest.skip("qpdf / fix-qdf not installed", allow_module_level=True)

CHECK = Path(__file__).resolve().parents[3] / "deploy" / "invoice-scan" / "pdf_check.py"


def run(path: Path) -> dict:
    done = subprocess.run([sys.executable, "-I", str(CHECK), str(path)], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert len(lines) == 1
    return json.loads(lines[0])


def blank(pages: int = 1) -> "pikepdf.Pdf":
    pdf = pikepdf.new()
    for _ in range(pages):
        pdf.add_blank_page()
    return pdf


def save(pdf, path: Path, **kw) -> Path:
    pdf.save(path, **kw)
    return path


def js_action(pdf):
    return pdf.make_indirect(pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS=pikepdf.String("app.alert(1)")))


def test_benign_and_uri(tmp_path):
    assert run(save(blank(), tmp_path / "a.pdf"))["verdict"] == "pass"
    pdf = blank()
    link = pikepdf.Dictionary(Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[0, 0, 10, 10],
                              A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=pikepdf.String("https://example.com")))
    pdf.pages[0].Annots = pdf.make_indirect(pikepdf.Array([link]))
    out = run(save(pdf, tmp_path / "uri.pdf"))
    assert (out["verdict"], out["uri"]) == ("pass", True)


@pytest.mark.parametrize("shape", ["open_action", "names_tree", "page_aa", "object_stream", "launch", "embedded",
                                   "rich_media"])
def test_active_content_is_rejected(tmp_path, shape):
    pdf = blank()
    if shape == "open_action":
        pdf.Root.OpenAction = js_action(pdf)
    elif shape == "names_tree":  # a document-level script: a direct /Names dictionary, no /OpenAction
        pdf.Root.Names = pikepdf.Dictionary(JavaScript=pikepdf.Dictionary(
            Names=pikepdf.Array([pikepdf.String("x"), js_action(pdf)])))
    elif shape == "page_aa":
        pdf.pages[0].AA = pikepdf.Dictionary(O=js_action(pdf))
    elif shape == "object_stream":
        pdf.Root.OpenAction = js_action(pdf)
    elif shape == "launch":
        pdf.pages[0].Annots = pdf.make_indirect(pikepdf.Array([pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[0, 0, 1, 1],
            A=pikepdf.Dictionary(S=pikepdf.Name.Launch, F=pikepdf.String("calc.exe")))]))
    elif shape == "embedded":
        pdf.attachments["a.txt"] = pikepdf.AttachedFileSpec(pdf, b"hello", mime_type="text/plain")
    elif shape == "rich_media":  # /RichMedia is an annotation /Subtype value, never a key
        pdf.pages[0].Annots = pdf.make_indirect(pikepdf.Array([pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.RichMedia, Rect=[0, 0, 1, 1])]))
    kw = {"object_stream_mode": pikepdf.ObjectStreamMode.generate} if shape == "object_stream" else {}
    out = run(save(pdf, tmp_path / f"{shape}.pdf", **kw))
    assert out["verdict"] == "reject" and out["reason"].startswith("active_content:"), out


def test_a_hex_escaped_name_is_still_caught(tmp_path):
    """/J#61vaScript is /JavaScript to every reader: write it raw into a QDF file and let fix-qdf repair the offsets."""
    pdf = blank()
    pdf.Root.OpenAction = js_action(pdf)
    qdf = save(pdf, tmp_path / "q.pdf", qdf=True, compress_streams=False)
    raw = qdf.read_bytes()
    assert raw.count(b"/JavaScript") == 1
    (tmp_path / "hex.qdf").write_bytes(raw.replace(b"/JavaScript", b"/J#61vaScript").replace(b"/OpenAction",
                                                                                         b"/Open#41ction"))
    fixed = subprocess.run(["fix-qdf", str(tmp_path / "hex.qdf")], capture_output=True, check=True).stdout
    assert b"/J#61vaScript" in fixed
    (tmp_path / "hex.pdf").write_bytes(fixed)
    out = run(tmp_path / "hex.pdf")
    assert out["verdict"] == "reject" and out["reason"].startswith("active_content:"), out


def test_encryption_limits_and_damage(tmp_path):
    owner_only = save(blank(), tmp_path / "enc.pdf", encryption=pikepdf.Encryption(owner="o", user=""))
    assert run(owner_only)["reason"] == "encrypted"
    user = save(blank(), tmp_path / "pw.pdf", encryption=pikepdf.Encryption(owner="o", user="u"))
    assert run(user)["verdict"] == "reject"
    assert run(save(blank(101), tmp_path / "pages.pdf"))["reason"] == "too_many_pages"
    good = save(blank(), tmp_path / "ok.pdf").read_bytes()
    (tmp_path / "cut.pdf").write_bytes(good[: len(good) // 2] + b"\n%%EOF\n")
    assert run(tmp_path / "cut.pdf")["verdict"] == "reject"
    (tmp_path / "junk.pdf").write_bytes(b"%PDF-1.7\nnot a pdf\n%%EOF\n")
    assert run(tmp_path / "junk.pdf")["verdict"] == "reject"
