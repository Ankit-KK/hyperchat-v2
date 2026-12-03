"""T17 legacy asset copy tooling (backend/scripts/legacy_asset_copy.py): fixtures only, no database, no network, no R2.

Fixture legacy files are written under tmp_path; the inventory CSV is the inventory tool's own output on fixture rows,
so the two tools are tested together exactly as an operator chains them."""

import csv
import hashlib
import importlib.util
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from app.uploads.media import sniff_image as app_sniff

REPO = Path(__file__).resolve().parents[3]
TOOLS = REPO / "deploy/tools"  # the inventory (read-only, D-M2b)
SCRIPTS = REPO / "backend/scripts"  # the copy tool (T17)
BASE = "https://media.example.test"
A = "0f1e2d3c-0000-4000-8000-000000000001"
B = "7a6b5c4d-0000-4000-8000-000000000002"
C = "9c8d7e6f-0000-4000-8000-000000000003"

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 21
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 60
GIF = b"GIF89a" + b"\x00" * 20
WEBP = b"RIFF" + (24 - 8).to_bytes(4, "little") + b"WEBPVP8 " + b"\x00" * 8


def load(name: str, where: Path):
    spec = importlib.util.spec_from_file_location(name, where / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


copy_tool, inventory_tool = load("legacy_asset_copy", SCRIPTS), load("legacy_asset_inventory", TOOLS)


def legacy(tmp_path: Path, files: dict[str, bytes]) -> Path:
    src = tmp_path / "legacy"
    for rel, data in files.items():
        p = src / "assets" / "streamers" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return src


def inventory_rows(rows: list[dict]) -> list[dict]:
    """The inventory tool's records, as its CSV reads back (strings)."""
    return [{k: str(v) for k, v in r.items()} for r in inventory_tool.inventory(rows, (BASE,))]


def row(sid, slug, logo=None, background=None):
    return {"id": sid, "streamer_slug": slug, "status": "active", "brand_logo_url": logo, "background_url": background}


def key(sid, kind, data, ext):
    return f"creator-assets/{sid}/{kind}/{hashlib.sha256(data).hexdigest()}.{ext}"


@pytest.mark.parametrize("data", [PNG, JPEG, GIF, WEBP, b"", b"<svg/>", WEBP[:-1], PNG[:20]])
def test_the_tool_sniffs_exactly_like_the_upload_pipeline(data):
    assert copy_tool.sniff_image(data) == app_sniff(data)


def test_planned_cells_get_content_addressed_keys_and_new_values(tmp_path):
    src = legacy(tmp_path, {"alpha/logo.png": PNG, "alpha/bg.JPEG": JPEG, "gamma/logo.webp": WEBP})
    rows = inventory_rows([row(A, "alpha", "/assets/streamers/alpha/logo.png", "/assets/streamers/alpha/bg.JPEG"),
                           row(C, "gamma", "/assets/streamers/gamma/logo.webp", f"{BASE}/x.png")])
    plan = copy_tool.build_plan(rows, src, BASE)
    by = {(p["streamer_id"], p["column"]): p for p in plan}
    logo = by[(A, "brand_logo_url")]
    assert logo["status"] == "planned" and logo["r2_key"] == key(A, "logo", PNG, "png")
    assert logo["new_value"] == f"{BASE}/{logo['r2_key']}" and logo["content_type"] == "image/png"
    assert logo["bytes"] == str(len(PNG)) and logo["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert by[(A, "background_url")]["r2_key"] == key(A, "background", JPEG, "jpg")  # .JPEG -> .jpg
    assert by[(C, "brand_logo_url")]["r2_key"] == key(C, "logo", WEBP, "webp")
    assert by[(C, "background_url")]["status"] == "not_legacy"  # already on R2: untouched


def test_missing_oversize_and_gif_are_reported_and_skipped(tmp_path):
    big = JPEG + b"\x00" * (1024 * 1024)
    src = legacy(tmp_path, {"alpha/logo.jpg": big, "alpha/bg.gif": GIF, "beta/bg.jpg": JPEG + b"\x00" * (2 * 1024 * 1024)})
    rows = inventory_rows([row(A, "alpha", "/assets/streamers/alpha/logo.jpg", "/assets/streamers/alpha/bg.gif"),
                           row(B, "beta", "/assets/streamers/beta/gone.png", "/assets/streamers/beta/bg.jpg")])
    status = {(p["streamer_id"], p["column"]): p["status"] for p in copy_tool.build_plan(rows, src, BASE)}
    assert status == {(A, "brand_logo_url"): "o6_review",    # a logo over 1 MB
                      (A, "background_url"): "o6_review",    # GIF is outside D-M2c
                      (B, "brand_logo_url"): "missing",
                      (B, "background_url"): "planned"}      # a background up to 3 MB is fine


def test_an_extension_that_lies_stops_the_whole_creator(tmp_path):
    src = legacy(tmp_path, {"alpha/logo.png": JPEG, "alpha/bg.jpg": JPEG, "beta/logo.png": b"not an image"})
    rows = inventory_rows([row(A, "alpha", "/assets/streamers/alpha/logo.png", "/assets/streamers/alpha/bg.jpg"),
                           row(B, "beta", "/assets/streamers/beta/logo.png")])
    status = {(p["streamer_id"], p["column"]): p["status"] for p in copy_tool.build_plan(rows, src, BASE)}
    assert status[(A, "brand_logo_url")] == "stop" and status[(A, "background_url")] == "creator_stopped"
    assert status[(B, "brand_logo_url")] == "stop"


@pytest.mark.parametrize("value", ["/assets/streamers/../logo.png", "/assets/streamers/./logo.png"])
def test_a_path_that_leaves_the_source_is_refused(tmp_path, value):
    (tmp_path / "logo.png").write_bytes(PNG)
    src = legacy(tmp_path, {"alpha/x.png": PNG})
    rows = [{"streamer_id": A, "streamer_slug": "alpha", "column": "brand_logo_url", "value": value,
             "class": "legacy_frontend_path"}]
    assert copy_tool.build_plan(rows, src, BASE)[0]["status"] == "bad_row"


def test_a_symlink_out_of_the_source_is_refused(tmp_path):
    outside = tmp_path / "secret.png"
    outside.write_bytes(PNG)
    src = legacy(tmp_path, {"alpha/x.png": PNG})
    link = src / "assets" / "streamers" / "alpha" / "logo.png"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks not available")
    rows = inventory_rows([row(A, "alpha", "/assets/streamers/alpha/logo.png")])
    assert copy_tool.build_plan(rows, src, BASE)[0]["status"] == "bad_row"


@pytest.mark.parametrize("target", ["s3://bucket/x", "r2:bucket", "https://media.example.test/", "S3:bucket",
                                    "file://C:/x"])
def test_copy_to_refuses_any_url_or_bucket(target):
    with pytest.raises(ValueError, match="local directory"):
        copy_tool.check_copy_target(target)


@pytest.mark.parametrize("base", ["http://media.example.test", "media.example.test", "https://m.example.test/?a=1",
                                  "https://m.example.test/it's"])
def test_r2_base_must_be_plain_https(base):
    with pytest.raises(ValueError):
        copy_tool.check_base(base)


def test_review_sql_is_one_guarded_transaction_per_creator(tmp_path):
    src = legacy(tmp_path, {"alpha/logo.png": PNG, "alpha/bg.jpg": JPEG, "o'neil/logo.png": PNG})
    rows = inventory_rows([row(A, "alpha", "/assets/streamers/alpha/logo.png", "/assets/streamers/alpha/bg.jpg")])
    sql = copy_tool.review_sql(copy_tool.build_plan(rows, src, BASE), "legacy-fe@abc123's")
    assert sql.count("BEGIN;") == 1 and sql.count("COMMIT;") == 1 and sql.count("INSERT INTO") == 2
    assert sql.count("IF n <> 1 THEN RAISE EXCEPTION") == 2
    assert "AND brand_logo_url = '/assets/streamers/alpha/logo.png'" in sql
    assert "'legacy-fe@abc123''s'" in sql  # quoted literal
    assert "\\set ON_ERROR_STOP on" in sql


def test_dry_run_writes_only_the_plan_and_sql(tmp_path, monkeypatch):
    src = legacy(tmp_path, {"alpha/logo.png": PNG})
    inv = tmp_path / "inv.csv"
    with open(inv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=inventory_tool.FIELDS)
        w.writeheader()
        w.writerows(inventory_tool.inventory([row(A, "alpha", "/assets/streamers/alpha/logo.png")], (BASE,)))

    def no_network(*a, **k):
        raise AssertionError("the tool opened a network connection")
    monkeypatch.setattr(socket, "socket", no_network)
    before = {p for p in tmp_path.rglob("*")}
    assert copy_tool.main(["--inventory", str(inv), "--source-dir", str(src), "--r2-base", BASE,
                           "--source-label", "fixture", "--plan", str(tmp_path / "plan.csv"),
                           "--sql", str(tmp_path / "review.sql")]) == 0
    assert {p for p in tmp_path.rglob("*")} - before == {tmp_path / "plan.csv", tmp_path / "review.sql"}


def test_staging_copies_byte_for_byte_and_reruns_are_idempotent(tmp_path):
    src = legacy(tmp_path, {"alpha/logo.png": PNG, "alpha/bg.jpg": JPEG})
    rows = inventory_rows([row(A, "alpha", "/assets/streamers/alpha/logo.png", "/assets/streamers/alpha/bg.jpg")])
    plan = copy_tool.build_plan(rows, src, BASE)
    out = tmp_path / "staging"
    originals = {p: p.read_bytes() for p in src.rglob("*") if p.is_file()}
    assert copy_tool.stage(plan, src, out) == 2
    assert (out / key(A, "logo", PNG, "png")).read_bytes() == PNG
    assert (out / key(A, "background", JPEG, "jpg")).read_bytes() == JPEG
    assert copy_tool.stage(plan, src, out) == 0  # a re-run keeps what is there
    assert {p: p.read_bytes() for p in src.rglob("*") if p.is_file()} == originals  # originals untouched


def test_staging_never_overwrites_other_bytes_and_writes_nothing_then(tmp_path):
    src = legacy(tmp_path, {"alpha/logo.png": PNG, "alpha/bg.jpg": JPEG})
    rows = inventory_rows([row(A, "alpha", "/assets/streamers/alpha/logo.png", "/assets/streamers/alpha/bg.jpg")])
    plan = copy_tool.build_plan(rows, src, BASE)
    out = tmp_path / "staging"
    clash = out / key(A, "background", JPEG, "jpg")
    clash.parent.mkdir(parents=True)
    clash.write_bytes(b"other")
    with pytest.raises(RuntimeError, match="existing object differs"):
        copy_tool.stage(plan, src, out)
    assert clash.read_bytes() == b"other" and not (out / key(A, "logo", PNG, "png")).exists()


def test_staging_stops_when_the_source_changed_after_planning(tmp_path):
    src = legacy(tmp_path, {"alpha/logo.png": PNG})
    plan = copy_tool.build_plan(inventory_rows([row(A, "alpha", "/assets/streamers/alpha/logo.png")]), src, BASE)
    (src / "assets/streamers/alpha/logo.png").write_bytes(PNG + b"x")
    with pytest.raises(RuntimeError, match="source changed"):
        copy_tool.stage(plan, src, tmp_path / "staging")
    assert not (tmp_path / "staging").exists()


def test_cli_end_to_end_with_staging_and_a_refused_bucket(tmp_path):
    src = legacy(tmp_path, {"alpha/logo.png": PNG})
    inv = tmp_path / "inv.csv"
    subprocess_rows = tmp_path / "rows.json"
    subprocess_rows.write_text(
        '[{"id": "%s", "streamer_slug": "alpha", "status": "active", '
        '"brand_logo_url": "/assets/streamers/alpha/logo.png", "background_url": null}]' % A, encoding="utf-8")
    run = lambda *a: subprocess.run([sys.executable, "-B", *a], capture_output=True, text=True)  # noqa: E731
    assert run(str(TOOLS / "legacy_asset_inventory.py"), "--fixture", str(subprocess_rows), "--r2-base", BASE,
               "--csv", str(inv)).returncode == 0
    common = ["--inventory", str(inv), "--source-dir", str(src), "--r2-base", BASE, "--source-label", "fixture",
              "--plan", str(tmp_path / "plan.csv"), "--sql", str(tmp_path / "review.sql")]
    r = run(str(SCRIPTS / "legacy_asset_copy.py"), *common, "--copy-to", "s3://hyperchat-media")
    assert r.returncode == 2 and "local directory" in r.stderr
    r = run(str(SCRIPTS / "legacy_asset_copy.py"), *common, "--copy-to", str(tmp_path / "staging"))
    assert r.returncode == 0, r.stderr
    assert "planned=1" in r.stdout and "staged 1 object(s) locally" in r.stdout and A not in r.stdout
    assert (tmp_path / "staging" / key(A, "logo", PNG, "png")).read_bytes() == PNG
