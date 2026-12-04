"""deploy/tools/check_media_access.py against a local server that stands in for a private R2 bucket."""

import importlib.util
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[3] / "deploy/tools/check_media_access.py"
SOUND = "hypersounds/air horn.mp3"
OPEN = "system/silence.mp3"  # private like everything else
RAW = "hypersounds/air%20horn.mp3"


def load():
    spec = importlib.util.spec_from_file_location("check_media_access", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def server():
    """rule(method, raw path, has Range) -> status; the default refuses everything."""
    state = {"rule": lambda method, path, ranged: 403, "seen": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            # not self.path: http.server collapses a leading "//"
            request = (self.command, self.requestline.split()[1], "Range" in self.headers)
            state["seen"].append(request)
            self.send_response(state["rule"](*request))
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{httpd.server_port}"
    yield state
    httpd.shutdown()
    httpd.server_close()


def run(server, *extra):
    return load().main(["--base", server["url"], "--key", SOUND, *extra])


def test_a_correct_rule_passes_and_every_variant_is_sent_raw(server, capsys):
    assert run(server) == 0
    assert server["seen"] == [
        ("GET", f"/{RAW}", False), ("HEAD", f"/{RAW}", False), ("GET", f"/{RAW}", True),
        ("GET", "/hypersounds%2Fair%20horn.mp3", False), ("GET", f"/x/../{RAW}", False),
        ("GET", f"/x/%2e%2e/{RAW}", False), ("GET", f"//{RAW}", False), ("GET", "/hypersounds/air%20horn.MP3", False),
        ("GET", f"/{RAW}?x=1", False)]
    assert "SUMMARY: 9 checks, 0 failed: PASS" in capsys.readouterr().out


@pytest.mark.parametrize("label,leak,status", [
    ("head", ("HEAD", f"/{RAW}", False), 200),
    ("range", ("GET", f"/{RAW}", True), 206),
    ("dotdot", ("GET", f"/x/../{RAW}", False), 200),
    ("query", ("GET", f"/{RAW}?x=1", False), 200),
    ("encoded-slash", ("GET", "/hypersounds%2Fair%20horn.mp3", False), 302),
    ("double-slash", ("GET", f"//{RAW}", False), 500),
])
def test_one_leaking_or_unproven_variant_fails(server, capsys, label, leak, status):
    correct = server["rule"]
    server["rule"] = lambda *request: status if request == leak else correct(*request)
    assert run(server) == 1
    failed = [line for line in capsys.readouterr().out.splitlines() if line.startswith("FAIL")]
    assert len(failed) == 1 and failed[0].startswith(f"FAIL {status} ") and f"[{label}]" in failed[0]
    assert ("not proven" in failed[0]) == (status in (302, 500))


def test_every_class_must_be_refused_on_every_address_even_the_silent_file(server):
    assert run(server, "--key", OPEN, "--s3", server["url"] + "/bucket") == 0
    server["rule"] = lambda method, path, ranged: 200 if path == f"/bucket/{OPEN}" else 403
    assert run(server, "--key", OPEN, "--s3", server["url"] + "/bucket") == 1


def test_a_bucket_that_never_had_a_public_address_is_checked_through_s3_alone(server):
    assert load().main(["--s3", server["url"] + "/bucket", "--key", SOUND]) == 0


def test_a_network_error_is_not_a_pass(capsys):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = httpd.server_port
    httpd.server_close()
    assert load().main(["--base", f"http://127.0.0.1:{port}", "--key", SOUND]) == 1
    assert "not proven" in capsys.readouterr().out


BASE = ["--base", "https://media.invalid"]
KEY = ["--key", SOUND]


@pytest.mark.parametrize("argv", [
    KEY,
    BASE,
    ["--base", "http://media.invalid", *KEY],
    ["--base", "https://user:hidden@media.invalid", *KEY],
    ["--base", "https://media.invalid:hidden", *KEY],
    [*BASE, *KEY, "--s3", "https://s3.invalid/b?hidden=1"],
    ["--base", "https://x-amz-hidden.invalid", *KEY],
    ["--base=https://media.invalid/X-Amz-hidden", *KEY],
    [*BASE, "--key", "backups/hidden.dump"],
    [*BASE, "--key", "hidden"],
])
def test_bad_arguments_exit_2_without_echoing_values(argv, capsys):
    try:
        code = load().main(argv)
    except SystemExit as exc:  # argparse's own errors
        code = exc.code
    assert code == 2
    out = capsys.readouterr()
    assert "hidden" not in out.out + out.err
