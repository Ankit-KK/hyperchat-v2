"""Which code may ask a payment provider (Razorpay, Stripe) to do something. This reads the program text and fails on every
use that is not in provider_calls_allowlist.py; test_provider_client_requests.py checks what the clients really send.

The rules:
  address  a provider's address stands in a file other than the clients
  route    our own route that starts a payment, or the operator's tool that creates a test order, is named at a place that
           is not listed, or with another method than listed: whoever calls it makes an order
  library  a file that is not listed can open a connection or start a program (in a script: curl, wget and a provider's
           own command-line program, also as an image or a workflow step, and its Python package; in the website: a
           provider's package)
  request  a client sends anything but a plain GET that is not exactly one of the listed requests
  content  a listed request, or a client's own request function, names a field or header that is not listed
  caller   a listed function, or one on the way to it, is used at a place that is not listed (up to the route)
  client   another file uses a client's own request function, also for a plain GET, or extends a client
  key      a file that is not listed reads a provider's key or secret, or gets a client or an account that holds one
  script   a file that is not Python names a client, a client's own request function, or a function on the way to a
           listed request
  lookup   a name is looked up while the program runs, so reading cannot tell what is called
  missing  something listed is no longer there

It reads every file of the repository, also the tools under tests/e2e, .github/, docs/ and the website, except: Markdown,
pictures and fonts, the automatic tests (backend/tests, database/tests, *.test.ts), installed packages, and folders whose
name begins with a dot other than .github. Settings files with real values (.env*, *.env) are never opened. A file that is
not Python is read line by line, so only the rules address, route, library, script and key hold there.

What reading cannot see:
  - an address, a function name or a program that is put together only while the program runs (settings, files, database
    rows), what a library does inside, SQL functions, and anything done by hand on a server or in a provider's dashboard;
  - whether a listed call is allowed at that moment: it knows the place, not the situation. A listed call inside a new
    loop is still one use;
  - whether a route still checks the origin and the limit that its entry names: other tests have to show that;
  - a field that another function adds to a listed request only sometimes: the second test sends each request once;
  - a donor paying an order or a page that is already open: that happens between the donor's browser and the provider;
  - payout files: they are exported and paid outside this program, so there is no provider call to find;
  - a key under a name that mentions neither provider;
  - who calls the clients' functions evidence and retrieve_raw, and with which path: they take any path, only with GET;
  - the automatic tests: they give the clients a made-up transport, but nothing here enforces that;
  - in a file that is not Python: an address that comes from a variable, or a settings file that is loaded as a whole
    with the keys in it; a file is listed once for curl, so a second curl in it is not noticed;
  - in a file that is not Python: the service's own functions "checkout" and "attempt" (they can only start a donation;
    both are common words), and a provider's program whose name is put together, comes from a variable,
    stands alone in quotes ("stripe" post) or alone at the end of a line ("- stripe" in a settings file, "entrypoint:
    stripe", "xargs stripe"), and a provider's package that is loaded by its name in quotes (import_module("stripe"));
  - in a Python file that is listed for starting programs: which program it starts;
  - a fixed value of a listed request that changes only under a condition: only the names of the fields are read here;
  - which files belong to the repository: it reads the folder on the disk, so a file that git does not know counts too;
  - a name that a migration looks up while it runs;
  - the method of a listed route, when it does not stand on the same line as the path.
It guards against mistakes, not against someone hiding a call. A change of the list needs an independent review, and no
test can enforce that."""

import ast
import os
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.security import provider_calls_allowlist as ALLOWED

ROOT = Path(__file__).resolve().parents[3]
NO_CODE = {".md", ".webm", ".ttf", ".woff", ".woff2", ".png", ".jpg", ".ico", ".webp", ".mp3", ".wav", ".gif", ".pdf",
           ".pyc", ".tsbuildinfo"}
AUTOMATIC_TESTS = {"backend/tests", "database/tests"}
INSTALLED = {"node_modules", "__pycache__", "venv", "dist", "build", "test-results", "playwright-report"}
ADDRESS = re.compile(r"(?<![\w.-])[\w.-]*\b(?:razorpay|stripe)\.com", re.IGNORECASE)
# how our own routes end that start a payment; the operator's tool and its switch; and the method on the same line
# (a slash at the very end is led on to the same route)
PAYS = re.compile(r"""/(?:donations|attempts)(?:/(?=["'`\s?#\\),;<]|$))?(?![\w/-])"""
                  r"|\bsmoke_integrations\b|\bHYPERCHAT_SMOKE_RAZORPAY_ORDER\b")
BY_METHOD = re.compile(r"""\.(get|post|put|patch|delete)\(|["'](GET|POST|PUT|PATCH|DELETE)["']""")
CONNECTS_BY = re.compile(r"""(?<!\.)\b(?:curl|wget)\b(?!-)"""  # x.curl is a settings file's name
                         r"""|(?:from|import|require)\b[\s(]*["'](?:@stripe/[\w-]+|stripe|razorpay)\b"""
                         # a provider's Python package, in a script that hands a program to python
                         r"""|\bimport\s+(?:[\w.]+(?:\s+as\s+\w+)?\s*,\s*)*(?:stripe|razorpay)\b"""
                         r"""|\bfrom\s+(?:stripe|razorpay)(?:\.\w+)*\s+import\b""")
# a provider's own program: as a command, as a list of words, as an image or a workflow step. No program: a value of our
# option --provider, a list that names both providers, the end of our webhook addresses
PROGRAM = re.compile(r"""(?<![\w.$@-])(?<!webhooks/)(?<!--provider\ )(?<!razorpay\ )(?<!stripe\ )
                             (?:stripe|razorpay)(?=(?:\.exe)?\s+(?!(?:razorpay|stripe)\b)["'$\\\w-])
                         |(?<=["'])(?:stripe|razorpay)(?=["']\s*,\s*\[?\s*["'](?!razorpay|stripe))
                         |(?<![\w.-])(?:stripe|razorpay)(?=/[\w.-])|\b(?:stripe|razorpay)(?=-cli\b)""", re.VERBOSE)
LIBRARIES = ("httpx", "httpcore", "httplib2", "websockets", "requests", "aiohttp", "urllib.request", "urllib3", "http.client", "socket", "pycurl", "boto3",
             "botocore", "anyio", "stripe", "razorpay", "subprocess")
STARTERS = {"create_subprocess_exec", "create_subprocess_shell", "open_connection", "create_connection", "popen",
            "system", "posix_spawn", "posix_spawnp", "execv", "execve", "execvp", "execvpe", "execl", "execlp", "spawnv",
            "spawnvp", "spawnl", "spawnlp", "execle", "execlpe", "spawnle", "spawnlpe", "spawnve", "spawnvpe",
            "run_process", "open_process"}
LOOKUPS = {"__import__", "import_module", "eval", "exec", "globals", "locals", "vars", "__dict__", "modules", "runpy",
           "run_module", "run_path", "__getattribute__", "spec_from_file_location"}
BY_NAME = {"getattr": 1, "setattr": 1, "attrgetter": 0, "methodcaller": 0}  # the position of the looked-up name
# the clients' own functions that take a method and pass it on, with the order of their values
HAND_ON = {"_request": ["account", "method", "path"], "_exchange": ["account", "method", "path"],
           "_call": ["method", "path"]}
SENDERS = HAND_ON | dict.fromkeys(("request", "stream", "build_request"), ["method", "path"])
VERBS = {"post", "put", "patch", "delete", "send"}
CLIENTS = {"RazorpayClient", "StripeClient", "RazorpaySettlementClient", "StripeSettlementClient", "_ReadOnlyClient",
           "ReadOnlyRazorpayClient", "ReadOnlyStripeClient"}
PAYMENT_CLIENTS = {"app.payments.razorpay", "app.payments.stripe"}

SECRET = re.compile(r"\S*(razorpay|stripe)\S*(key|secret|credential)(?!_?id\b)\S*", re.IGNORECASE)
SECRET_TABLES = re.compile(r"\b(payment|stripe)_webhook_secrets\b")
HOLDERS = {"PaymentAccounts": "accounts", "RazorpayAccount": "accounts", "for_payments": "secret",
           "webhook_secrets": "secret", "webhook_secret": "secret", "key_secret": "secret", "configured_clients": "client"}
A_CLIENT = re.compile(r"\w*(Razorpay|Stripe)\w*Client")


def tree(root: Path = ROOT) -> dict[str, str]:
    """Every file that can hold program text, wherever it lies: a new folder is read without a change here."""
    files = {}
    for folder, folders, names in os.walk(root):
        here = Path(folder).relative_to(root)
        folders[:] = [f for f in folders if (not f.startswith(".") or f == ".github") and f not in INSTALLED
                      and (here / f).as_posix() not in AUTOMATIC_TESTS]
        for name in names:
            path = here / name
            # a real one is never opened
            settings = name.endswith(".env") or name.startswith(".env") and not name.endswith(".example")
            if path.suffix.lower() in NO_CODE or settings or re.search(r"\.test\.tsx?$", name):
                continue
            files[path.as_posix()] = (root / path).read_text(encoding="utf-8", errors="replace")
    return files


def literal(node) -> str | None:
    """The text of a plain string, also when joined with + or an f-string ({} for each value)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        return node.value if isinstance(node.value, str) else node.value.decode("latin-1")
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = literal(node.left), literal(node.right)
        return None if left is None or right is None else left + right
    return None


class Reader(ast.NodeVisitor):
    """One file: every use of a name with the function it stands in."""

    def __init__(self, path: str, text: str) -> None:
        self.path, self.scope = path, []
        self.uses = []  # (place, line, name, node, the call it is the function of or None)
        self.imports = []  # (place, line, full name, local name)
        self.names, self.texts, self.bases, self.functions = [], [], [], {}
        self.visit(ast.parse(text))

    @property
    def place(self) -> str:
        return f"{self.path}::{'.'.join(self.scope) or '<module>'}"

    def _inside(self, node) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_ClassDef(self, node) -> None:
        self.bases += [(self.place, node.lineno, b) for b in node.bases]
        self._inside(node)

    def visit_FunctionDef(self, node) -> None:
        self.functions[".".join([*self.scope, node.name])] = node
        self._inside(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Import(self, node) -> None:
        self.imports += [(self.place, node.lineno, a.name, a.asname or a.name) for a in node.names]

    def visit_ImportFrom(self, node) -> None:
        self.imports += [(self.place, node.lineno, f"{node.module or ''}.{a.name}", a.asname or a.name)
                         for a in node.names]

    def visit_Expr(self, node) -> None:
        if not isinstance(node.value, ast.Constant):  # a docstring is no program text
            self.generic_visit(node)

    def visit_Call(self, node) -> None:
        name = getattr(node.func, "attr", getattr(node.func, "id", None))
        if isinstance(node.func, ast.Attribute):
            self.uses.append((self.place, node.lineno, name, node.func, node))
            self.visit(node.func.value)
        else:
            self.visit(node.func)
        if name in BY_NAME:
            asked = node.args[BY_NAME[name]] if len(node.args) > BY_NAME[name] else None
            self.uses.append((self.place, node.lineno, literal(asked) if isinstance(asked, ast.Constant) else name,
                              node, None))
        for child in [*node.args, *node.keywords]:
            self.visit(child)

    def visit_Attribute(self, node) -> None:
        self.uses.append((self.place, node.lineno, node.attr, node, None))
        self.generic_visit(node)

    def visit_Name(self, node) -> None:
        if isinstance(node.ctx, ast.Load):
            self.names.append((self.place, node.lineno, node.id))

    def _text(self, node) -> None:
        value = literal(node)
        if value is None:
            self.generic_visit(node)
        else:
            self.texts.append((self.place, node.lineno, value))
            if isinstance(node, ast.JoinedStr):  # its pieces too; {} shows that a value follows
                for piece, after in zip(node.values, [*node.values[1:], None], strict=True):
                    if isinstance(piece, ast.Constant):
                        self.texts.append((self.place, piece.lineno, piece.value + ("{}" if after else "")))
                    else:
                        self.visit(piece)

    visit_Constant = visit_JoinedStr = visit_BinOp = _text


# in a file that is not Python: a client, what hands one out, a client's own request function, or a function on the way to
# a listed request ("checkout" and "attempt" are common words). After } it is the end of another word: ${side}_request
ASKS = re.compile(r"(?<!\})\b(%s)\b" % "|".join(sorted(
    {re.split(r"::|\.", f)[-1] for f in ALLOWED.CALLERS} - {"checkout", "attempt"} | HAND_ON.keys() | {"PaymentService"}
    | CLIENTS | HOLDERS.keys() - {"webhook_secret"})))


@lru_cache(maxsize=None)
def read(path: str, text: str) -> Reader:
    return Reader(path, text)


def scan(files: dict[str, str], allowed=ALLOWED, off: tuple[str, ...] = ()) -> set[tuple[str, str]]:
    """Every finding as (rule, text). `off` leaves rules out: the made-up cases below show that each is needed."""
    found = set()
    readers, others = {}, {}
    for path, text in files.items():
        if path.endswith(".py") or text.startswith("#!") and "python" in text.split("\n", 1)[0]:
            try:
                readers[path] = read(path, text)
            except SyntaxError:
                found.add(("lookup", f"{path}: cannot be read as Python"))
        else:
            others[path] = program_lines(path, text)
    for path, r in readers.items():
        if path not in allowed.PROVIDER_FILES:
            found |= _client(r)
    found |= _text(files, readers, others, allowed)
    found |= _key(readers, others, allowed) | _library(readers, others, allowed) | _lookup(readers, allowed) | _caller(readers, allowed)
    for path in allowed.PROVIDER_FILES:
        if path in readers:
            found |= _request(readers[path], allowed) | _content(readers[path], allowed)
        else:
            found.add(("missing", path))
    return {f for f in found if f[0] not in off}


@lru_cache(maxsize=None)
def program_lines(path: str, text: str) -> list[tuple[int, str]]:
    """The lines of a file that is not Python that a rule can find, without those that are only a comment."""
    comment = ("//", "/*", "* ") if path.endswith((".ts", ".tsx", ".js", ".mjs", ".css")) else ("#",)
    return [(n, line) for n, line in enumerate(text.splitlines(), 1) if not line.lstrip().startswith(comment)
            and any(p.search(line) for p in (ADDRESS, PAYS, CONNECTS_BY, PROGRAM, SECRET, SECRET_TABLES, ASKS))]


def _text(files: dict, readers: dict, others: dict, allowed) -> set[tuple[str, str]]:
    """What a file says: a provider's address, our own paying routes, and in a file that is not Python a client's name."""
    texts = {path: [(line, text) for _, line, text in r.texts] + [(line, full) for _, line, full, _ in r.imports]
             for path, r in readers.items()} | others
    found = set()
    for rule, pattern, listed, where in (("address", ADDRESS, allowed.ADDRESSES, texts), ("route", PAYS, allowed.PAYS, texts),
                                         ("script", ASKS, {}, others)):
        seen, lines = Counter(), {}
        for path, those in where.items():
            if rule == "address" and path in allowed.PROVIDER_FILES:
                continue
            for line, text in those:
                for hit in pattern.findall(text):
                    key = (path, hit.lower() if rule == "address" else hit)
                    if rule == "route" and hit.startswith("/"):
                        method = BY_METHOD.search(files[path].splitlines()[line - 1])
                        key += ((method[1] or method[2]).upper() if method else "",)
                    seen[key] += 1
                    lines[key] = line
        found |= _compare(rule, seen, {key: count for key, (count, _) in listed.items()}, lines)
    return found


def _compare(rule: str, seen: Counter, listed: dict, lines: dict) -> set[tuple[str, str]]:
    found = set()
    for key in seen.keys() | listed.keys():
        have, want = seen[key], listed.get(key, 0)
        if have > want:
            found.add((rule, f"{key} (line {lines[key]}): {have} found, {want} listed"))
        elif have < want:
            found.add(("missing", f"{key}: {have} found, {want} listed"))
    return found


def _library(readers: dict, others: dict, allowed) -> set[tuple[str, str]]:
    seen, lines = Counter(), {}
    for path, r in readers.items():
        used = {}
        for _, line, name, _ in r.imports:
            if name in ("urllib", "http"):
                used.setdefault(name, line)
            for lib in LIBRARIES:
                if name == lib or name.startswith(lib + "."):
                    used.setdefault(lib, line)
            if name.rpartition(".")[2] in STARTERS:
                used.setdefault(name.rpartition(".")[2], line)
        for _, line, name, _, _ in r.uses:
            if name in STARTERS:
                used.setdefault(name, line)
        for lib, line in used.items():
            seen[(path, lib)], lines[(path, lib)] = 1, line
    for path, those in others.items():
        for line, text in those:
            for program in [*CONNECTS_BY.findall(text), *PROGRAM.findall(text)]:
                seen[(path, program)] = 1
                lines.setdefault((path, program), line)
    return _compare("library", seen, dict.fromkeys(allowed.CONNECTS, 1), lines)


def _key(readers: dict, others: dict, allowed) -> set[tuple[str, str]]:
    seen, lines = Counter(), {}
    for path, r in readers.items():
        names = [(line, full.rpartition(".")[2]) for _, line, full, _ in r.imports]
        names += [(line, name) for _, line, name, _, _ in r.uses] + [(line, name) for _, line, name in r.names]
        kinds = [(line, "client" if A_CLIENT.fullmatch(n) else HOLDERS.get(n) or SECRET.fullmatch(n) and "secret")
                 for line, n in names]
        if not path.startswith("database/migrations/"):  # they create the table and its columns
            kinds += [(line, "secret") for _, line, text in r.texts
                      if SECRET.fullmatch(text) or SECRET_TABLES.search(text)]
        for line, kind in kinds:
            if kind and (kind != "client" or path not in allowed.PROVIDER_FILES):  # those define the clients
                seen[(path, kind)] = 1
                lines.setdefault((path, kind), line)
    for path, those in others.items():
        for line, text in those:
            if SECRET.search(text) or SECRET_TABLES.search(text):
                seen[(path, "secret")] = 1
                lines.setdefault((path, "secret"), line)
    return _compare("key", seen, dict.fromkeys(allowed.KEYS, 1), lines)


def _lookup(readers: dict, allowed) -> set[tuple[str, str]]:
    seen, lines = Counter(), {}
    for path, r in readers.items():
        if path.startswith("database/migrations/"):  # they load each other by number, all the time
            continue
        hits = [(place, line) for place, line, name, node, _ in r.uses
                if name in LOOKUPS or isinstance(node, ast.Call) and name in BY_NAME]
        hits += [(place, line) for place, line, name in r.names if name in LOOKUPS]
        hits += [(place, line) for place, line, name, _ in r.imports if name.rpartition(".")[2] in LOOKUPS | {"*"}]
        for place, line in hits:
            seen[place] += 1
            lines[place] = line
    return _compare("lookup", seen, {place: count for place, (count, _) in allowed.LOOKUPS.items()}, lines)


def _client(r: Reader) -> set[tuple[str, str]]:
    local = {name for _, _, full, name in r.imports if full.rpartition(".")[2] in CLIENTS} | CLIENTS
    near = any(full.rpartition(".")[0] in PAYMENT_CLIENTS or full in PAYMENT_CLIENTS for _, _, full, _ in r.imports)
    found = {("client", f"{place} (line {line}): extends a client") for place, line, base in r.bases
             if getattr(base, "attr", getattr(base, "id", None)) in local}
    return found | {("client", f"{place} (line {line}): {name}") for place, line, name, node, _ in r.uses
                    if name in ("_request", "_exchange") or name == "_call" and (near or not _on_self(node))}


def _on_self(node) -> bool:
    """Other classes have a function _call too; they use their own. A client's is reached through something else."""
    return isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self"


def _given(name: str, call) -> dict | None:
    """The values of a request by name; None when they cannot be read (no direct call, or values unpacked into it)."""
    if call is None or any(k.arg is None for k in call.keywords) or any(isinstance(a, ast.Starred) for a in call.args):
        return None
    given = dict(zip(SENDERS[name], call.args, strict=False)) | {k.arg: k.value for k in call.keywords}
    return given | ({"path": given["url"]} if "url" in given else {})


def _is_get(method) -> bool:
    return isinstance(method, ast.Constant) and method.value == "GET"


def _caller(readers: dict, allowed) -> set[tuple[str, str]]:
    on_the_way = {**dict.fromkeys(allowed.ENTRY_POINTS, {}), **allowed.CALLERS}
    listed = {key: count for key, (count, _) in allowed.SAME_NAME.items()}
    for function, places in on_the_way.items():
        for place, (count, _) in places.items():
            key = (place, function.rpartition("::")[2].rpartition(".")[2])
            listed[key] = listed.get(key, 0) + count
    names = {f.rpartition("::")[2].rpartition(".")[2] for f in on_the_way}
    seen, lines, found = Counter(), {}, set()

    def add(place: str, line: int, name: str) -> None:
        seen[(place, name)] += 1
        lines[(place, name)] = line

    for path, r in readers.items():
        # a bare name counts where it is this function: defined in the file, or imported (perhaps under another name)
        bare = {f.rpartition("::")[2]: f.rpartition("::")[2] for f in on_the_way if f.startswith(path + "::")
                and "." not in f.rpartition("::")[2]}
        for place, line, full, local in r.imports:
            if (name := full.rpartition(".")[2]) in names:
                add(place, line, name)
                bare[local] = name
        for place, line, name, _, _ in r.uses:
            if name in names:
                add(place, line, name)
        for place, line, name in r.names:
            if name in bare:
                add(place, line, bare[name])
    for function in on_the_way:
        path, _, qualname = function.partition("::")
        node = readers[path].functions.get(qualname) if path in readers else None
        if node is None:
            found.add(("missing", function))
            continue
        route = allowed.ENTRY_POINTS.get(function, {}).get("route")
        decorators = [_decorator(d) for d in node.decorator_list]
        if decorators != ([route] if route else []):
            found.add(("caller", f"{function}: decorated with {decorators}, listed {route}"))
    return found | _compare("caller", seen, listed, lines)


def _decorator(node) -> str:
    if isinstance(node, ast.Call) and node.args and literal(node.args[0]) is not None:
        return f"{ast.unparse(node.func)} {literal(node.args[0])}"
    return ast.unparse(node)


def _request(r: Reader, allowed) -> set[tuple[str, str]]:
    """In a client: every request is a plain GET or exactly a listed one, or hands on the caller's method and path."""
    listed = {(place, m["request"]): 1 for place, m in allowed.MUTATIONS.items() if place.startswith(r.path + "::")}
    seen, lines, found = Counter(), {}, set()
    for qualname, node in r.functions.items():
        if (name := qualname.rpartition(".")[2]) in HAND_ON:
            if [a.arg for a in node.args.args[1:]][:len(HAND_ON[name])] != HAND_ON[name]:
                found.add(("request", f"{r.path}::{qualname}: takes its values in another order"))
    for place, line, full, _ in r.imports:
        if full.startswith("httpx."):
            found.add(("request", f"{place} (line {line}): {full} is taken out of httpx"))
    for place, line, name, _, call in r.uses:
        if name not in SENDERS and name not in VERBS:
            continue
        where = f"{place} (line {line}): {name}"
        if name in VERBS or (given := _given(name, call)) is None:
            found.add(("request", f"{where}: cannot be judged by reading"))
            continue
        method, path = given.get("method"), given.get("path")
        if _is_get(method):
            continue
        if isinstance(method, ast.Constant) and isinstance(method.value, str) and literal(path) is not None:
            key = (place, f"{method.value} {literal(path)}")
            seen[key] += 1
            lines[key] = line
        elif not _handed_on(r, place, method, path):
            found.add(("request", f"{where}: the method or address is not plain text"))
    return found | _compare("request", seen, listed, lines)


def _content(r: Reader, allowed) -> set[tuple[str, str]]:
    """In a client: a listed request and the request functions name only listed fields and headers, also under an `if`."""
    checked = {name: {"Authorization"} for name in r.functions if name.rpartition(".")[2] in HAND_ON}
    checked |= {place.partition("::")[2]: {*m["fields"], *m["headers"]} for place, m in allowed.MUTATIONS.items()
                if place.startswith(r.path + "::")}
    found = set()
    for qualname in checked.keys() & r.functions.keys():
        for node in (n for part in r.functions[qualname].body for n in ast.walk(part)):
            names = []
            if isinstance(node, ast.Dict):  # None: another dict is unpacked into it; the request functions hand it on
                names = [k for k in node.keys if k is not None or qualname.rpartition(".")[2] not in HAND_ON]
            elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
                names = [node.slice]
            elif (isinstance(node, (ast.BinOp, ast.AugAssign)) and isinstance(node.op, ast.BitOr)
                  or isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None))
                  in ("dict", "update", "setdefault", "__setitem__")):
                names = [None]
            found |= {("content", f"{r.path}::{qualname} (line {node.lineno}): "
                       f"{text or 'cannot be judged by reading'}") for text in map(literal, names)
                      if text not in checked[qualname]}
    return found


def _handed_on(r: Reader, place: str, method, path) -> bool:
    function = r.functions.get(place.partition("::")[2])
    if function is None or function.name not in HAND_ON:
        return False
    given = {a.arg for a in function.args.args}
    changed = {n.id for n in ast.walk(function) if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)}
    return all(isinstance(n, ast.Name) and n.id == want and want in given - changed
               for n, want in ((method, "method"), (path, "path")))


def report(found: set[tuple[str, str]]) -> str:
    return "\n".join(["not in tests/security/provider_calls_allowlist.py (a change there needs an independent review):",
                      *sorted(f"  {rule}: {text}" for rule, text in found)])


# ── the repository itself ─────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture(scope="module")
def files() -> dict[str, str]:
    return tree()


def test_every_provider_call_in_the_repository_is_listed(files):
    assert {"backend/app/worker.py", "backend/app/cli.py", "backend/scripts/legacy_asset_copy.py",
            "database/etl/rehearsal.py", "deploy/tools/check_media_access.py", "deploy/systemd/hyperchat-worker.service",
            TOOL, ".github/workflows/ci.yml", "docs/operations/prod-permission-repair/apply.sh",
            "frontend/apps/web/lib/headers.ts"} <= files.keys()
    found = scan(files)
    assert not found, report(found)


def test_a_file_is_read_wherever_it_lies(tmp_path):
    read_, left_out = {"backend/tools/a.py", "a.py", "database/a.py", "tests/e2e/a.py", "tests/a.sh", "new/tests/a.py",
                       ".github/a.yml", "docs/a.sh", "frontend/a.ts", "backend/Makefile",
                       "frontend/.env.example", "deploy/api.env.example"}, {
        "backend/tests/a.py", "database/tests/a.py", "docs/a.md", "frontend/a.test.ts", "frontend/node_modules/a.js",
        ".claude/a.py", "backend/.env", "frontend/.env.local", "deploy/api.env"}
    for path in read_ | left_out:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).touch()
    assert tree(tmp_path).keys() == read_


def test_the_list_is_plain_complete_and_ends_at_the_routes():
    source = ast.parse(Path(ALLOWED.__file__).read_text(encoding="utf-8"))
    assert isinstance(source.body[0], ast.Expr)
    for node in source.body[1:]:
        assert isinstance(node, ast.Assign), ast.unparse(node)
        ast.literal_eval(node.value)
    counted = [*ALLOWED.SAME_NAME.values(), *ALLOWED.LOOKUPS.values(), *ALLOWED.ADDRESSES.values(), *ALLOWED.PAYS.values(),
               *(entry for places in ALLOWED.CALLERS.values() for entry in places.values())]
    assert all(count > 0 and why.strip() for count, why in counted)
    assert all(why.strip() for why in [*ALLOWED.CONNECTS.values(), *ALLOWED.KEYS.values(), *ALLOWED.PROVIDER_FILES.values(),
                                       *(why for _, why in ALLOWED.READS.values())])
    assert all(value.strip() for entry in [*ALLOWED.MUTATIONS.values(), *ALLOWED.ENTRY_POINTS.values()]
               for value in entry.values() if isinstance(value, str))
    assert all(entry.keys() == {"request", "sent", "fields", "headers", "does", "why"}
               for entry in ALLOWED.MUTATIONS.values())
    assert ALLOWED.MUTATIONS.keys() <= ALLOWED.CALLERS.keys()
    for function, places in ALLOWED.CALLERS.items():
        if function in ALLOWED.ENTRY_POINTS:  # an operator's tool: its start inside the same file is no further way
            assert all(place.partition("::")[0] == function.partition("::")[0] for place in places)
            continue
        assert any(not p.endswith("::<module>") for p in places)
        for place in places:
            assert place.endswith("::<module>") or place in ALLOWED.CALLERS or place in ALLOWED.ENTRY_POINTS, place


# ── made-up cases: each is found by exactly one rule, and by none without it ─────────────────────────────────────
RAZORPAY, STRIPE = "backend/app/payments/razorpay.py", "backend/app/payments/stripe.py"
SERVICE, ATTEMPTS = "backend/app/payments/service.py", "backend/app/payments/attempts.py"
WORKER, CLI, ROUTES = "backend/app/worker.py", "backend/app/cli.py", "backend/app/routers/payments.py"
NEW = "backend/app/payments/made_up.py"
TOOL = "tests/e2e/smoke_integrations.py"
END = "\n\n"  # append to the file

METHOD = "    async def made_up(self, account):\n        "
CASES = {
    # a new request in a client
    "refund in the Razorpay client": ("request", RAZORPAY, "    async def probe(", METHOD
        + 'await self._request(account, "POST", "/payments/pay_1/refund", json={})\n\n    async def probe('),
    "refund in the Stripe client": ("request", STRIPE, "    async def session_state(", METHOD
        + 'await self._call("POST", "/refunds", {})\n\n    async def session_state('),
    "a second request in a listed function": ("request", RAZORPAY, "        if order.amount != amount or",
        '        await self._request(account, "POST", "/orders", json={})\n        if order.amount != amount or'),
    **{f"method {m}": ("request", RAZORPAY, "    async def probe(", METHOD
        + f'await self._request(account, "{m}", "/payments/pay_1")\n\n    async def probe(')
       for m in ("PUT", "PATCH", "DELETE", "post")},
    "method as a keyword": ("request", STRIPE, "    async def session_state(", METHOD
        + 'await self._call(path="/refunds", method="POST")\n\n    async def session_state('),
    "method in a variable": ("request", STRIPE, "    async def session_state(", METHOD
        + 'm = "POST"\n        await self._call(m, "/refunds")\n\n    async def session_state('),
    "method in two pieces": ("request", STRIPE, "    async def session_state(", METHOD
        + 'await self._call("PO" + "ST", "/refunds")\n\n    async def session_state('),
    "method by condition": ("request", STRIPE, "    async def session_state(", METHOD
        + 'await self._call("GET" if account else "POST", "/refunds")\n\n    async def session_state('),
    "method changed on the way": ("request", STRIPE, "        try:\n            async with httpx.AsyncClient(",
        '        method = "POST"\n        try:\n            async with httpx.AsyncClient('),
    "address changed on the way": ("request", STRIPE, "        try:\n            async with httpx.AsyncClient(",
        '        path = "/refunds"\n        try:\n            async with httpx.AsyncClient('),
    "values in another order": ("request", RAZORPAY, "    async def probe(",
        "    async def _call(self, path, method):\n        pass\n\n    async def probe("),
    "values unpacked into the call": ("request", STRIPE, "    async def session_state(", METHOD
        + "await self._call(*account)\n\n    async def session_state("),
    "a direct post in a client": ("request", STRIPE, "    async def session_state(", METHOD
        + 'await httpx.AsyncClient().post(self._base_url + "/refunds")\n\n    async def session_state('),
    "the request function handed on in a client": ("request", STRIPE, "    async def session_state(", METHOD
        + "return self._call\n\n    async def session_state("),
    "post taken out of the library in a client": ("request", STRIPE, "import httpx\n",
        "import httpx\nfrom httpx import post as fetch\n"),
    # more inside a listed request
    "a transfer in the payment page": ("content", STRIPE, '            "mode": "payment", ',
        '            "mode": "payment", "payment_intent_data[transfer_data][destination]": "acct_1", '),
    "a transfer only for large amounts": ("content", STRIPE, '        data = await self._call("POST", "/checkout/sessions"',
        '        if amount > 100000:\n            form["payment_intent_data[transfer_data][destination]"] = "acct_1"\n'
        '        data = await self._call("POST", "/checkout/sessions"'),
    **{f"fields added by {how}": ("content", STRIPE, '        data = await self._call("POST", "/checkout/sessions"',
        f'        {how}\n        data = await self._call("POST", "/checkout/sessions"')
       for how in ("form.update(self.extra)", "form |= self.extra", "form = form | self.extra",
                   "form = {**form, **self.extra}", "form = dict(form, on_behalf_of='acct_1')")},
    "another account in a header": ("content", STRIPE, '{"Idempotency-Key": f"hyperchat-{order_id}"}',
        '{"Idempotency-Key": f"hyperchat-{order_id}", "Stripe-Account": "acct_1"}'),
    "another account in every header": ("content", STRIPE, '"Authorization": f"Bearer {self._key}", ',
        '"Authorization": f"Bearer {self._key}", "Stripe-Account": "acct_1", '),
    "a transfer in the order": ("content", RAZORPAY, '"receipt": receipt', '"receipt": receipt, "transfers": []'),
    # a provider's address elsewhere
    "a provider's address in the worker": ("address", WORKER, END,
        '\n\ndef made_up():\n    httpx.post("https://api.razorpay.com/v1/payouts")\n'),
    "an address in two pieces": ("address", WORKER, END, '\n\nMADE_UP = "https://api.razor" + "pay.com/v1"\n'),
    "an address in an f-string": ("address", WORKER, END, '\n\nMADE_UP = f"https://api.stripe.com/v1/{END}"\n'),
    "a shell script": ("address", "deploy/tools/made_up.sh", None,
        "#!/bin/sh\nfetch -X POST https://api.stripe.com/v1/refunds\n"),
    "a systemd unit": ("address", "deploy/systemd/made-up.service", None,
        "[Service]\nExecStart=/usr/bin/fetch -d x https://api.razorpay.com/v1/payouts\n"),
    "an address in a tool under tests": ("address", TOOL, END, '\n\nMADE_UP = "https://api.razorpay.com/v1/refunds"\n'),
    "an address in a workflow": ("address", ".github/workflows/made-up.yml", None, "run: x https://api.stripe.com/v1/refunds\n"),
    "an address in the website": ("address", "frontend/apps/web/lib/made-up.ts", None,
        'await fetch("https://api.stripe.com/v1/refunds", { method: "POST" });\n'),
    "a second address in a listed file": ("address", "frontend/apps/web/lib/headers.ts", END,
        '\nconst MADE_UP = "https://api.razorpay.com/v1/payouts";\n'),
    # an order through our own route
    "a donation started by a tool": ("route", "tests/e2e/smoke_dev_backend.py", END,
        '\n\ndef made_up(slug):\n    httpx.post(f"{API}/api/v1/public/streamers/{slug}/donations", json={})\n'),
    "a workflow that starts the operator's tool": ("route", ".github/workflows/made-up.yml", None,
        "run: python tests/e2e/smoke_integrations.py\n"),
    "a service that sets the tool's switch": ("route", "deploy/systemd/made-up.service", None,
        "[Service]\nEnvironment=HYPERCHAT_SMOKE_RAZORPAY_ORDER=1\n"),
    "a program that uses the operator's tool": ("route", "tests/e2e/made_up.py", None,
        "import smoke_integrations\n\nsmoke_integrations.main({}, [])\n"),
    "a new attempt by the worker": ("route", WORKER, END,
        '\n\nasync def made_up(http, order):\n    await http.post("/api/v1/public/donations/" + order + "/attempts")\n'),
    "a donation started by the website elsewhere": ("route", "frontend/apps/web/lib/made-up.ts", None,
        'await api.post("/api/v1/public/streamers/{slug}/donations", body);\n'),
    "a donation with a slash at the end": ("route", "tests/e2e/smoke_dev_backend.py", END,
        '\n\ndef made_up(slug):\n    httpx.post(f"{API}/api/v1/public/streamers/{slug}/donations/", json={})\n'),
    "a new attempt with a slash at the end": ("route", "frontend/apps/web/lib/made-up.ts", None,
        'await api.post(`/api/v1/public/donations/${id}/attempts/`, body);\n'),
    # another language that uses a client
    "a refund in Python inside a shell script": ("script", "docs/operations/made-up.sh", None,
        "python3 - <<'EOF'\nfrom app.payments.stripe import StripeClient\nEOF\n"),
    **{f"in a shell script: {name}": ("script", "docs/operations/made-up.sh", None,
        f"python3 - <<'EOF'\nfrom app.payments import {name}\nEOF\n")
       for name in ("ReadOnlyRazorpayClient", "ReadOnlyStripeClient")},
    "an order inside a workflow": ("script", ".github/workflows/made-up.yml", None,
        'run: python -c "import x; x.client.create_order(1)"\n'),
    "a refund through the running application in a shell script": ("script", "docs/operations/made-up.sh", None,
        "python3 - <<'EOF'\nfrom app.main import app\n"
        'await app.state.payments.stripe._call("POST", "/refunds", {"payment_intent": "pi_1"})\nEOF\n'),
    **{f"in a shell script: {name}": ("script", "docs/operations/made-up.sh", None,
        f'python3 -c "import x; x.run(x.service.{name}(1))"\n') for name in (
        "_request", "_exchange", "_stripe_checkout", "_start_attempt", "next_attempt", "new_attempt",
        "close_stripe_attempt", "check_razorpay", "PaymentService")},
    # a new file that can connect
    **{f"a provider's program: {line}": ("library", path, None, f"{line}\n") for path, lines in {
        "docs/operations/made-up.sh": (
            "stripe post /v1/refunds -d charge=ch_1", "stripe refunds create --charge ch_1", 'stripe "$@"',
            'sudo -u x timeout 9 stripe post /v1/refunds', 'R="$(stripe post /v1/refunds)"',
            "/usr/local/bin/stripe post /v1/refunds", "/opt/tools/stripe post /v1/refunds", '"$T"/stripe post /v1/refunds',
            "./stripe post /v1/refunds", 'bash -c "stripe post /v1/refunds"',
            "stripe \\", "razorpay refund pay_1", "docker run --rm stripe/stripe-cli post /v1/refunds",
            "docker run docker.io/stripe/stripe-cli:latest post /v1/refunds"),
        ".github/workflows/made-up.yml": (
            "run: stripe post /v1/refunds", "uses: stripe/made-up-action@v1", 'command: ["stripe", "post", "/v1/refunds"]'),
        "deploy/systemd/made-up.service": ("[Service]\nExecStart=/usr/bin/stripe post /v1/refunds",),
        "frontend/apps/web/lib/made-up.ts": ('spawn("stripe", ["post", "/v1/refunds"]);',),
    }.items() for line in lines},
    **{f"a provider's package: {line}": ("library", path, None, f"{line}\n") for path, line in (
        ("docs/operations/made-up.sh", """python3 -c "import stripe; stripe.Refund.create(charge='ch_1')\""""),
        ("docs/operations/made-up.sh", """python3 -c "import os, stripe; stripe.Refund.create(charge='ch_1')\""""),
        ("docs/operations/made-up.sh", 'python3 -c "from stripe.made_up import Refund; Refund.create()"'),
        (".github/workflows/made-up.yml", """run: python -c "import razorpay; razorpay.Client(auth=a).refund('pay_1')\""""))},
    "curl in a shell script": ("library", "docs/operations/made-up.sh", None, '#!/bin/sh\ncurl -X POST "$URL"\n'),
    "a provider's package in the website": ("library", "frontend/apps/web/lib/made-up.ts", None,
        'import Stripe from "stripe";\nawait new Stripe(process.env.K).refunds.create({});\n'),
    "a library in a tool under tests": ("library", "tests/e2e/made_up.py", None, "import requests\n"),
    "a library in a new folder": ("library", "tools/tests/made_up.py", None, "import httpx\n"),
    **{f"library: {line}": ("library", NEW, None, f"{line}\n") for line in (
        "import requests", "import httpx as h", "from httpx import post", "import stripe", "import razorpay",
        "from urllib import request", "from http import client", "import subprocess", "from os import system",
        "import anyio", "from os import execle", "from os import execlpe", "from os import spawnle",
        "from os import spawnlpe", "from os import spawnve", "from os import spawnvpe",
        "from made_up import run_process", "from made_up import open_process")},
    "a library inside a function": ("library", NEW, None, "def made_up():\n    import httpx\n"),
    "a program started by asyncio": ("library", NEW, None,
        'import asyncio\n\n\nasync def made_up(url):\n    await asyncio.create_subprocess_exec("curl", url)\n'),
    "a program started by os": ("library", NEW, None, 'import os\n\n\ndef made_up(url):\n    os.system(url)\n'),
    # a new use of a listed function
    "an order from a new file": ("caller", NEW, None,
        "async def made_up(client, account):\n    await client.create_order(account, amount=1)\n"),
    "a payment page from a new file": ("caller", NEW, None,
        'async def made_up(stripe):\n    await stripe.create_session(order_id="x")\n'),
    "a function handed on": ("caller", NEW, None, "def made_up(client, run):\n    run(client.create_order)\n"),
    "a function by its name as text": ("caller", NEW, None,
        'def made_up(client):\n    return getattr(client, "expire_session")\n'),
    "a second order in a listed place": ("caller", SERVICE, "            order = await self.client.create_order(",
        "            await self.client.create_order(account)\n            order = await self.client.create_order("),
    "a second order in a tool under tests": ("caller", TOOL, "        order = await client.create_order(",
        "        await client.create_order(accounts)\n        order = await client.create_order("),
    "an order from another tool under tests": ("caller", "tests/e2e/smoke_policy.py", END,
        "\n\nasync def made_up(client, account):\n    await client.create_order(account, amount=100)\n"),
    "the tool's order started twice": ("caller", TOOL, END, "\n\nMADE_UP = check_razorpay\n"),
    # a new use further up the way
    "a worker that starts a donation": ("caller", WORKER, END,
        "\n\nasync def made_up(service, body):\n    await service.checkout('slug', body)\n"),
    "a command that pays another way": ("caller", CLI, END,
        "\n\nasync def made_up(service):\n    await service.attempt('id', None, 'razorpay', None)\n"),
    "a later attempt from the worker": ("caller", WORKER, END,
        "\n\nasync def made_up(service, src):\n    await service.next_attempt(src, 'stripe', None)\n"),
    "the inner step from a new method": ("caller", SERVICE, "    async def payment_options(",
        "    async def made_up(self, creator, row):\n        await self._start_attempt(creator, 'stripe', row)\n\n"
        "    async def payment_options("),
    "an imported step under another name": ("caller", NEW, None,
        "from app.payments.attempts import new_attempt as go\n"),
    "a step through its module": ("caller", NEW, None,
        "from app.payments import attempts\n\n\nasync def made_up(s):\n    await attempts.close_stripe_attempt(s, {})\n"),
    "a second use inside its own file": ("caller", ATTEMPTS, END,
        "\n\nasync def made_up(service):\n    await new_attempt(service, 'id', None, 'razorpay', None)\n"),
    "a new route": ("caller", ROUTES, END, "\n\n@donations_router.post('/made-up')\nasync def made_up(body, service):\n"
        "    return await service.checkout('slug', body)\n"),
    "a second route on a listed function": ("caller", ROUTES, '@checkout_router.post("/{slug}/donations"',
        '@donations_router.post("/made-up")\n@checkout_router.post("/{slug}/donations"'),
    "a route function called directly": ("caller", WORKER, END, "\n\nfrom app.routers.payments import checkout\n"),
    "a background task": ("caller", ROUTES, END,
        "\n\ndef made_up(background, service):\n    background.add_task(service.checkout, 'slug')\n"),
    # around the clients
    "a client extended elsewhere": ("client", SERVICE, END,
        "\n\nfrom app.payments.stripe import StripeClient as Base\n\n\nclass MadeUp(Base):\n    pass\n"),
    "a client's request function used elsewhere": ("client", NEW, None,
        'async def made_up(client, account):\n    await client._request(account, "POST", "/refunds")\n'),
    "a Stripe client's request function used elsewhere": ("client", NEW, None, "from app.payments.stripe import "
        'StripeError\n\n\nasync def made_up(client):\n    await client._call("POST", "/refunds")\n'),
    "a Stripe refund through the service, without an import": ("client", ROUTES, END, "\n\nasync def made_up(service):\n"
        '    await service.stripe._call("POST", "/refunds", {"payment_intent": "pi_1"})\n'),
    "a Stripe refund from inside another class": ("client", NEW, None,
        'class MadeUp:\n    async def made_up(self):\n        await self.stripe._call("POST", "/refunds")\n'),
    "a Stripe client's request function handed on, without an import": ("client", NEW, None,
        "def made_up(service, run):\n    run(service.stripe._call)\n"),
    "GET beside another method elsewhere": ("client", NEW, None, "from app.payments.stripe import "
        'StripeError\n\n\nasync def made_up(client):\n    await client._call("POST", "GET", method="POST")\n'),
    **{f"a read through a client's request function elsewhere: {call}": ("client", NEW, None, "from app.payments.stripe "
        f"import StripeError\n\n\nasync def made_up(client, account):\n    await client.{call}\n") for call in (
        '_request(account, "GET", "/refunds")', '_exchange(account, "GET", "/refunds")',
        '_call("GET", "/refunds", raw=True)')},
    "a read through the service, without an import": ("client", ROUTES, END, "\n\nasync def made_up(service):\n"
        '    await service.stripe._call("GET", "/refunds")\n'),
    "a read-only client extended elsewhere": ("client", SERVICE, END,
        "\n\nfrom app.payments.stripe import ReadOnlyStripeClient as Base\n\n\nclass MadeUp(Base):\n    pass\n"),
    "a client's request function handed on elsewhere": ("client", NEW, None,
        "def made_up(client, run):\n    run(client._exchange)\n"),
    "a refund in a tool under tests": ("client", TOOL, "        order = await client.create_order(",
        '        await client._request(accounts, "POST", "/payments/pay_1/refund")\n'
        "        order = await client.create_order("),
    # a new use of a key
    "a key in a tool under tests": ("key", "tests/e2e/smoke_policy.py", END,
        "\n\ndef made_up(settings):\n    return settings.stripe_secret_key\n"),
    "a key in a service unit": ("key", "deploy/systemd/made-up.service", None,
        "[Service]\nLoadCredential=stripe-secret-key:/etc/x\n"),
    "a key in a workflow": ("key", ".github/workflows/made-up.yml", None,
        "env:\n  KEY: ${{ secrets.RAZORPAY_KEY_SECRET }}\n"),
    **{f"key: {line}": ("key", WORKER, END, f"\n\ndef made_up(settings, accounts, account, os):\n    return {line}\n")
       for line in ("settings.stripe_secret_key", "settings.razorpay_primary_key_secret", "settings.stripe_readonly_key",
                    'settings.razorpay_credentials("primary")', 'getattr(settings, "stripe_secret_key")',
                    'settings.model_dump()["settlement_sync_stripe_key"]', 'os.environ["HYPERCHAT_STRIPE_SECRET_KEY"]',
                    'open("/run/credentials/x/stripe-monitor-key")', 'accounts.for_payments("primary")',
                    "account.key_secret", "accounts.webhook_secrets()",
                    '"SELECT secret FROM public.stripe_webhook_secrets"')},
    "a client built in the worker": ("key", WORKER, END,
        "\n\nfrom app.payments.stripe import StripeClient as Made\n\nMADE_UP = Made('x')\n"),
    "a client built through its module": ("key", NEW, None,
        "from app.payments import razorpay\n\nMADE_UP = razorpay.RazorpayClient()\n"),
    "a read-only client built in a new file": ("key", NEW, None,
        "from app.ledger.settlement_sync_clients import configured_clients\n"),
    "the accounts in a new file": ("key", NEW, None, "from app.payments.accounts import PaymentAccounts\n"),
    # what reading cannot follow
    "a function looked up by a variable": ("lookup", NEW, None,
        "async def made_up(client, name):\n    await getattr(client, name)()\n"),
    "a function looked up by a made name": ("lookup", NEW, None,
        'async def made_up(client, name):\n    await getattr(client, f"create_{name}")()\n'),
    "a module loaded by name": ("lookup", NEW, None,
        "import importlib\n\n\ndef made_up(name):\n    return importlib.import_module(name)\n"),
    "everything imported": ("lookup", NEW, None, "from app.payments.attempts import *\n"),
    "text run as program": ("lookup", NEW, None, "def made_up(text):\n    exec(text)\n"),
    # something listed that is gone
    "a listed call is gone": ("missing", SERVICE, "await self.stripe.expire_session(session.id)", "pass"),
    "a listed request is gone": ("missing", STRIPE,
        'await self._call("POST", f"/checkout/sessions/{_safe(SESSION_ID, session_id)}/expire")', "pass"),
}


def changed(files: dict[str, str], path: str, old: str | None, new: str) -> dict[str, str]:
    """The repository with one made-up change; it fails when the text to change is not there (exactly once)."""
    if old is None:
        assert path not in files
        return {**files, path: new}
    if old == END:
        return {**files, path: files[path] + new}
    assert files[path].count(old) == 1, f"{path}: the text of this case is there {files[path].count(old)} times"
    return {**files, path: files[path].replace(old, new)}


@pytest.mark.parametrize("name", CASES)
def test_a_made_up_case_is_found_by_its_rule_alone(files, name):
    rule, path, old, new = CASES[name]
    case = changed(files, path, old, new)
    assert {r for r, _ in scan(case)} == {rule}, report(scan(case))
    assert scan(case, off=(rule,)) == set()


def test_another_address_in_a_listed_function_is_new_and_the_listed_one_is_gone(files):
    case = changed(files, RAZORPAY, '"POST", "/orders"', '"POST", "/payouts"')
    assert {r for r, _ in scan(case)} == {"request", "missing"}
    assert scan(case, off=("request", "missing")) == set()


@pytest.mark.parametrize("path, old, new", [
    ("frontend/apps/admin/lib/admin.ts", 'adminApi.get("/api/v1/admin/donations"',
     'adminApi.post("/api/v1/public/streamers/x/donations"'),
    ("tests/e2e/smoke_dev_backend.py", 'owner_a.get(base + "/donations"', 'owner_a.write("POST", base + "/donations"')])
def test_a_listed_read_turned_into_a_donation_is_new_and_the_read_is_gone(files, path, old, new):
    assert {r for r, _ in scan(changed(files, path, old, new))} == {"route", "missing"}


def test_a_missing_client_file_is_a_failure(files):
    assert ("missing", STRIPE) in scan({p: t for p, t in files.items() if p != STRIPE})


def test_a_file_that_cannot_be_read_is_a_failure(files):
    assert {r for r, _ in scan({**files, NEW: "def made_up(:\n"})} == {"lookup"}


def test_harmless_code_passes(files):
    """A client that refuses everything but GET, new reads in a client or through its public function, an address in a
    comment or docstring, a sign-in session."""
    case = changed(files, RAZORPAY, END, '''

class ReadOnlyRazorpayClient(RazorpayClient):
    async def _exchange(self, account, method, path, *, json=None, params=None):
        if method != "GET" or json is not None:
            raise RazorpayError("read_only")
        return await super()._exchange(account, method, path, params=params)
''')
    case = changed(case, STRIPE, "    async def session_state(", '''    async def one_refund(self, refund_id):
        return await self._call("GET", f"/refunds/{_safe(REFUND_ID, refund_id)}")

    async def session_state(''')
    case["backend/app/payments/made_up_reads.py"] = (
        'from app.payments.stripe import StripeError\n\n\nasync def made_up(client):\n'
        '    await client.retrieve_raw("/refunds/re_1")\n')
    case["backend/app/payments/made_up_other.py"] = (
        'class Other:\n    async def made_up(self):\n        await self._call("POST", "/anything")\n')
    case[NEW] = ('"""See https://docs.stripe.com/refunds."""\n# https://razorpay.com/docs\n\n\n'
                 'def made_up(session, name="create_session"):\n    """api.stripe.com"""\n    return getattr(session, "id")\n')
    case["deploy/tools/made_up.sh"] = (
        "python -m app.paymonitor --provider stripe --once\nNAMES='razorpay stripe didit'\n"
        "for p in stripe razorpay; do :; done\n"
        'send "$HOST"/api/v1/webhooks/stripe -d x\n# stripe post /v1/refunds\nget "$API/api/v1/public/donations/$ID/status"\n')
    case["tests/e2e/made_up.py"] = (
        'def made_up(api, id):\n    api.get(f"/api/v1/public/donations/{id}/status")\n'
        '    api.get("/api/v1/public/donations/stats")\n')
    case["frontend/apps/web/lib/made-up.ts"] = (
        'const names = ["razorpay", "stripe"] as const;\nconst cause = `${side}_request`;\n'
        'if (gateway === "stripe" && ready) show("Stripe payment");\nawait api.get(`/api/v1/public/donations/${id}/`);\n')
    assert scan(case) == set(), report(scan(case))


def test_a_listed_use_must_carry_its_own_entry(files):
    """The list is what lets a use pass: without the entry the same code fails."""
    shorter = SimpleNamespace(**{k: getattr(ALLOWED, k) for k in vars(ALLOWED) if k.isupper()})
    shorter.SAME_NAME = {}
    assert {r for r, _ in scan(files, shorter)} == {"caller"}
