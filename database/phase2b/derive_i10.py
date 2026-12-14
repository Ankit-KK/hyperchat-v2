"""Phase 2B, derivation B: the I10 catalog baseline derived from SOURCE ONLY (no database, no capture).

    python database/phase2b/derive_i10.py [--out database/phase2b/derived/i10-derivation-pg17.json] [--check]

Inputs (read as text, never executed against a server):
  * database/migrations/env.py          which role runs the migrations (and so owns alembic_version)
  * database/migrations/versions/*.py   each upgrade() is called with a RECORDING `op`: every op.execute string is
                                        collected (the migrations use op.execute only; any other op attribute fails)
  * deploy/postgres/roles.sql           the roles and the hyperchat_migrator -> hyperchat_owner membership
  * deploy/postgres/setup_cluster.sh    the documented database creation (CREATE DATABASE ... OWNER hyperchat_owner)

The recorded SQL is replayed into a small model of the catalog objects I10 reads (tables / views and their table and
column ACLs, functions and their headers, bodies and ACLs, triggers, schema public, alembic_version, the migrator
edge). PostgreSQL's own defaults are explicit rules below, each with its source (R1-R12). Any statement the model does
not understand fails the run (fail closed), except the statement kinds listed in IGNORED, which cannot change an
object I10 reads. DO blocks are classified one by one (DO_BLOCKS).

The I10 SCOPE (which functions, relations and trigger relations to emit) is taken from verify.py's registry names;
no expected VALUE is read from verify.py. The output is one canonical JSON document (sorted keys, no OIDs) with one
entry per registered head 0034..head, plus its SHA-256 next to it.

PostgreSQL 17 rules applied (documentation of PostgreSQL 17 unless stated):
  R1  initdb (15+) creates schema public owned by pg_database_owner with ACL {pg_database_owner=UC, =U}
      ("Schemas" / "The Public Schema", PG15 release notes); CREATE DATABASE copies template1, so it keeps that.
  R2  A new table / view gets acldefault('r', owner) = the owner's arwdDxtm (17 adds MAINTAIN 'm'), not grantable,
      merged with the pg_default_acl entries for (owner, schema) (ALTER DEFAULT PRIVILEGES).
  R3  A new function gets acldefault('f', owner) = owner EXECUTE plus PUBLIC EXECUTE, merged with the defaults.
  R4  "Default privileges that are specified per-schema are added to whatever the global default privileges are ...
      you cannot revoke privileges per-schema if they are granted globally" (ALTER DEFAULT PRIVILEGES, Notes): a
      per-schema REVOKE only undoes an earlier per-schema GRANT. 0007's "IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS
      FROM PUBLIC" is therefore a no-op for new functions.
  R5  CREATE OR REPLACE FUNCTION keeps the owner and the ACL and replaces every other attribute, SET clauses included
      (CREATE FUNCTION, Notes: "the ownership and permissions of the function do not change").
  R6  ALL privileges on a table are SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN (17).
  R7  REVOKE on a table also revokes the same privilege on each of its columns (REVOKE, Description).
  R8  pg_get_function_identity_arguments: every argument except TABLE ones, "IN" omitted, OUT / INOUT / VARIADIC
      printed, the name when given, the type by format_type without typmod; defaults omitted.
  R9  prorettype: SETOF t -> t; RETURNS TABLE with two or more columns / two or more OUT arguments -> record;
      one TABLE column or one OUT argument -> its type (CREATE FUNCTION: TABLE columns are OUT parameters).
  R10 proconfig entries are "name=value"; a list value is rendered by flatten_set_variable_args: identifiers
      lower-cased, string constants verbatim, search_path elements through quote_identifier, joined with ", ";
      ALTER FUNCTION ... SET replaces an existing entry in place or appends it; RESET removes it.
  R11 tgtype bits ROW 1, BEFORE 2, INSERT 4, DELETE 8, UPDATE 16, TRUNCATE 32, INSTEAD 64 (pg_trigger.h); a
      trigger without FOR EACH is FOR EACH STATEMENT; tgargs = each argument's text followed by a NUL byte; a
      constraint trigger is always FOR EACH ROW; tgenabled 'O' until ALTER TABLE ... DISABLE / ENABLE TRIGGER.
  R12 PG16+ GRANT role TO member without options: SET TRUE, ADMIN FALSE, INHERIT = the member's rolinherit at
      grant time (GRANT, "Role membership"; roles.sql sets the migrator NOINHERIT before the grant).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
VERSIONS = ROOT / "database" / "migrations" / "versions"
OWNER, MIGRATOR, DBOWNER_ROLE = "hyperchat_owner", "hyperchat_migrator", "pg_database_owner"
TABLE_ALL = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN")  # R6 (17)
DERIVATION_VERSION = "phase2b-derive-1"


class Unmodelled(Exception):
    """A statement the model cannot apply exactly: the derivation fails closed."""


# ── SQL text: splitting and tokens ────────────────────────────────────────────────────────────────────────────────
_DOLLAR = re.compile(r"\$([A-Za-z_][A-Za-z_0-9]*)?\$")


def split_statements(sql: str) -> list[str]:
    """Top-level ';'-separated statements; quotes, E'' strings, dollar quotes and comments are respected."""
    out, buf, i, n = [], [], 0, len(sql)
    while i < n:
        c = sql[i]
        if c == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            buf.append(sql[i:j]); i = j
        elif c == "/" and sql.startswith("/*", i):
            j = sql.index("*/", i) + 2
            buf.append(sql[i:j]); i = j
        elif c == "'":
            esc = i > 0 and sql[i - 1] in "eE" and (i < 2 or not (sql[i - 2].isalnum() or sql[i - 2] == "_"))
            j = i + 1
            while True:
                if sql[j] == "\\" and esc:
                    j += 2; continue
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2; continue
                    break
                j += 1
            buf.append(sql[i:j + 1]); i = j + 1
        elif c == '"':
            j = sql.index('"', i + 1)
            while j + 1 < n and sql[j + 1] == '"':
                j = sql.index('"', j + 2)
            buf.append(sql[i:j + 1]); i = j + 1
        elif c == "$" and (m := _DOLLAR.match(sql, i)) and not (i > 0 and (sql[i - 1].isalnum() or sql[i - 1] == "_")):
            tag = m.group(0)
            j = sql.index(tag, m.end())
            buf.append(sql[i:j + len(tag)]); i = j + len(tag)
        elif c == ";":
            out.append("".join(buf)); buf = []; i += 1
        else:
            buf.append(c); i += 1
    out.append("".join(buf))
    return [s for s in (strip_comments(x).strip() for x in out) if s]


def strip_comments(s: str) -> str:
    """Leading / whole-line comments removed outside literals (bodies keep theirs: they are dollar-quoted)."""
    toks, i, n, out = None, 0, len(s), []
    while i < n:
        c = s[i]
        if c == "-" and s.startswith("--", i):
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "/" and s.startswith("/*", i):
            i = s.index("*/", i) + 2
            out.append(" ")
            continue
        if c in "'\"" or (c == "$" and _DOLLAR.match(s, i) and not (i > 0 and (s[i - 1].isalnum() or s[i - 1] == "_"))):
            j = _literal_end(s, i)
            out.append(s[i:j]); i = j
            continue
        out.append(c); i += 1
    return "".join(out)


def _literal_end(s: str, i: int) -> int:
    c = s[i]
    if c == "$":
        m = _DOLLAR.match(s, i)
        return s.index(m.group(0), m.end()) + len(m.group(0))
    q, j = c, i + 1
    esc = c == "'" and i > 0 and s[i - 1] in "eE"
    while True:
        if esc and s[j] == "\\":
            j += 2; continue
        if s[j] == q:
            if j + 1 < len(s) and s[j + 1] == q:
                j += 2; continue
            return j + 1
        j += 1


_TOKEN = re.compile(r"""\s*(?:
    (?P<dollar>\$(?P<tag>[A-Za-z_][A-Za-z_0-9]*)?\$) |
    (?P<estr>[eE]'(?:[^'\\]|\\.|'')*') |
    (?P<str>'(?:[^']|'')*') |
    (?P<qid>"(?:[^"]|"")*") |
    (?P<num>\d+(?:\.\d+)?) |
    (?P<id>[A-Za-z_][A-Za-z_0-9$]*) |
    (?P<op>::|<>|!=|<=|>=|=>|\|\||[(),.;=*\[\]+\-/<>%~!@#^&|`?:{}]))""", re.X | re.S)


class Tok:
    __slots__ = ("kind", "val", "raw")

    def __init__(self, kind, val, raw):
        self.kind, self.val, self.raw = kind, val, raw

    def __repr__(self):
        return f"{self.kind}:{self.val!r}"

    def kw(self, *words) -> bool:
        return self.kind == "id" and self.val.upper() in words


def tokenize(s: str) -> list[Tok]:
    out, i = [], 0
    s = s.rstrip()
    while i < len(s):
        m = _TOKEN.match(s, i)
        if not m or m.end() == i:
            if s[i:].strip() == "":
                break
            raise Unmodelled(f"cannot tokenize at {s[i:i + 60]!r}")
        if m.group("dollar"):
            tag = m.group("dollar")
            j = s.index(tag, m.end())
            out.append(Tok("str", s[m.end():j], s[m.start("dollar"):j + len(tag)]))
            i = j + len(tag)
            continue
        i = m.end()
        if m.group("estr"):
            raw = m.group("estr")
            body = raw[2:-1].replace("''", "'")
            out.append(Tok("str", body.encode("latin-1", "backslashreplace").decode("unicode_escape"), raw))
        elif m.group("str"):
            raw = m.group("str")
            out.append(Tok("str", raw[1:-1].replace("''", "'"), raw))
        elif m.group("qid"):
            raw = m.group("qid")
            out.append(Tok("qid", raw[1:-1].replace('""', '"'), raw))
        elif m.group("num"):
            out.append(Tok("num", m.group("num"), m.group("num")))
        elif m.group("id"):
            out.append(Tok("id", m.group("id"), m.group("id")))
        else:
            out.append(Tok("op", m.group("op"), m.group("op")))
    return out


class P:
    """A cursor over tokens."""

    def __init__(self, toks):
        self.t, self.i = toks, 0

    def peek(self, k=0):
        return self.t[self.i + k] if self.i + k < len(self.t) else Tok("eof", "", "")

    def next(self):
        tok = self.peek()
        self.i += 1
        return tok

    def at(self, *words) -> bool:
        return self.peek().kw(*words)

    def accept(self, *words) -> bool:
        if self.at(*words):
            self.i += 1
            return True
        return False

    def expect(self, *words):
        if not self.accept(*words):
            raise Unmodelled(f"expected {words}, got {self.peek()!r}")

    def accept_op(self, op) -> bool:
        if self.peek().kind == "op" and self.peek().val == op:
            self.i += 1
            return True
        return False

    def expect_op(self, op):
        if not self.accept_op(op):
            raise Unmodelled(f"expected {op!r}, got {self.peek()!r}")

    def ident(self) -> str:
        tok = self.next()
        if tok.kind == "id":
            return tok.val.lower()
        if tok.kind == "qid":
            return tok.val
        raise Unmodelled(f"expected an identifier, got {tok!r}")

    def qname(self) -> tuple[str, str]:
        """[schema.]name -> (schema, name); unqualified names resolve to public (search_path of the migrations)."""
        a = self.ident()
        if self.accept_op("."):
            return a, self.ident()
        return "public", a

    def balanced(self) -> list[Tok]:
        """The tokens inside the next (...), parentheses balanced."""
        self.expect_op("(")
        depth, out = 1, []
        while True:
            tok = self.next()
            if tok.kind == "eof":
                raise Unmodelled("unbalanced parentheses")
            if tok.kind == "op" and tok.val == "(":
                depth += 1
            elif tok.kind == "op" and tok.val == ")":
                depth -= 1
                if depth == 0:
                    return out
            out.append(tok)

    def done(self) -> bool:
        return self.peek().kind == "eof"


def split_commas(toks: list[Tok]) -> list[list[Tok]]:
    out, cur, depth = [], [], 0
    for tok in toks:
        if tok.kind == "op" and tok.val in "([":
            depth += 1
        elif tok.kind == "op" and tok.val in ")]":
            depth -= 1
        if tok.kind == "op" and tok.val == "," and depth == 0:
            out.append(cur); cur = []
        else:
            cur.append(tok)
    if cur:
        out.append(cur)
    return out


# ── types (R8, R9) ────────────────────────────────────────────────────────────────────────────────────────────────
TYPE_ALIASES = {
    "int": "integer", "int4": "integer", "integer": "integer", "int8": "bigint", "bigint": "bigint",
    "int2": "smallint", "smallint": "smallint", "bool": "boolean", "boolean": "boolean", "text": "text",
    "uuid": "uuid", "jsonb": "jsonb", "json": "json", "numeric": "numeric", "decimal": "numeric", "date": "date",
    "bytea": "bytea", "inet": "inet", "interval": "interval", "timestamptz": "timestamp with time zone",
    "timestamp with time zone": "timestamp with time zone", "timestamp": "timestamp without time zone",
    "timestamp without time zone": "timestamp without time zone", "varchar": "character varying",
    "character varying": "character varying", "float8": "double precision", "double precision": "double precision",
    "float4": "real", "real": "real", "trigger": "trigger", "void": "void", "record": "record",
    "regclass": "regclass", "regprocedure": "regprocedure", "regrole": "regrole", "oid": "oid", "name": "name",
    "citext": "citext", "tsvector": "tsvector", "time": "time without time zone", "timetz": "time with time zone",
    "anyelement": "anyelement", "anyarray": "anyarray", "xid8": "xid8", "pg_snapshot": "pg_snapshot",
    # format_type without a typmod (format_type_be / format_type(oid, NULL)) prints bpchar as "character"
    "character": "character", "char": "character", "bpchar": "character",
}
MULTIWORD = ("timestamp with time zone", "timestamp without time zone", "time with time zone",
             "time without time zone", "character varying", "double precision")
KNOWN_FIRST_WORDS = {"timestamp", "time", "character", "double"}


def type_words(toks: list[Tok]) -> str:
    """The type text without typmods: lower-cased words, '[]' kept, schema qualification dropped."""
    words, i, arr = [], 0, ""
    while i < len(toks):
        t = toks[i]
        if t.kind == "op" and t.val == "(":  # a typmod: numeric(12, 2), varchar(64)
            depth = 1
            i += 1
            while depth:
                if toks[i].kind == "op" and toks[i].val == "(":
                    depth += 1
                elif toks[i].kind == "op" and toks[i].val == ")":
                    depth -= 1
                i += 1
            continue
        if t.kind == "op" and t.val == "[":
            arr += "[]"
            i += 2 if i + 1 < len(toks) and toks[i + 1].val == "]" else 1
            continue
        if t.kind == "op" and t.val == ".":  # public.foo / pg_catalog.foo -> foo (visible in the search path)
            words = []
            i += 1
            continue
        if t.kind == "op" and t.val == "%":
            raise Unmodelled("%TYPE / %ROWTYPE argument types are not modelled")
        if t.kind in ("id", "qid"):
            words.append(t.val.lower() if t.kind == "id" else t.val)
        else:
            raise Unmodelled(f"unexpected token in a type: {t!r}")
        i += 1
    return " ".join(words) + arr


class Types:
    def __init__(self):
        self.custom = set()  # CREATE TYPE public.x: rendered bare (visible in the search path)

    def norm(self, text: str) -> str:
        arr = ""
        while text.endswith("[]"):
            arr += "[]"; text = text[:-2].strip()
        if text in TYPE_ALIASES:
            return TYPE_ALIASES[text] + arr
        if text in self.custom:
            return text + arr
        raise Unmodelled(f"unknown type {text!r}")

    def is_type_start(self, words: list[str]) -> bool:
        w = " ".join(words)
        return any(w == m or w.startswith(m) for m in MULTIWORD) or (
            len(words) == 1 and (words[0].rstrip("[]") in TYPE_ALIASES or words[0].rstrip("[]") in self.custom))


def parse_args(toks: list[Tok], types: Types) -> list[dict]:
    """A CREATE / DROP / GRANT argument list -> [{mode, name, type}] (defaults dropped)."""
    args = []
    for part in split_commas(toks):
        if not part:
            continue
        cut = len(part)
        for k, t in enumerate(part):
            if t.kw("DEFAULT") or (t.kind == "op" and t.val == "="):
                cut = k
                break
        part = part[:cut]
        mode = "IN"
        if part[0].kw("IN", "OUT", "INOUT", "VARIADIC") and len(part) > 1:
            mode = part[0].val.upper()
            part = part[1:]
        words = [t.val.lower() for t in part if t.kind in ("id", "qid")]
        name = None
        if not types.is_type_start(words) or (len(part) > 1 and part[1].kind in ("id", "qid")
                                               and not types.is_type_start(words)):
            name = part[0].val if part[0].kind == "qid" else part[0].val.lower()
            part = part[1:]
        args.append({"mode": mode, "name": name, "type": types.norm(type_words(part))})
    return args


def identity_args(args: list[dict]) -> str:  # R8
    out = []
    for a in args:
        if a["mode"] == "TABLE":
            continue
        pieces = ([] if a["mode"] == "IN" else [a["mode"]]) + ([a["name"]] if a["name"] else []) + [a["type"]]
        out.append(" ".join(pieces))
    return ", ".join(out)


def input_types(args: list[dict]) -> tuple:
    return tuple(a["type"] for a in args if a["mode"] in ("IN", "INOUT", "VARIADIC"))


# ── proconfig (R10) ───────────────────────────────────────────────────────────────────────────────────────────────
def quote_ident(s: str) -> str:
    if re.fullmatch(r"[a-z_][a-z0-9_$]*", s) and s.upper() not in RESERVED:
        return s
    return '"' + s.replace('"', '""') + '"'


RESERVED = {"ALL", "AND", "ANY", "AS", "ASC", "BOTH", "CASE", "CHECK", "COLUMN", "CONSTRAINT", "CREATE", "DEFAULT",
            "DESC", "DO", "ELSE", "END", "FOR", "FROM", "GRANT", "GROUP", "IN", "INTO", "NOT", "NULL", "ON", "OR",
            "ORDER", "SELECT", "TABLE", "THEN", "TO", "UNION", "UNIQUE", "USER", "USING", "WHEN", "WHERE", "WITH"}


def parse_set(p: P) -> tuple[str, str]:
    """After SET: name {TO|=} value[, ...] -> (name, rendered value)."""
    name = p.ident()
    while p.accept_op("."):
        name += "." + p.ident()
    if not (p.accept("TO") or p.accept_op("=")):
        raise Unmodelled("SET ... FROM CURRENT is not modelled")
    vals = []
    while True:
        tok = p.next()
        if tok.kind == "str":
            v = tok.val
            vals.append(quote_ident(v) if name == "search_path" else v)
        elif tok.kind == "id":
            vals.append(quote_ident(tok.val.lower()) if name == "search_path" else tok.val.lower())
        elif tok.kind == "qid":
            vals.append(quote_ident(tok.val))
        elif tok.kind == "num":
            vals.append(tok.val)
        else:
            raise Unmodelled(f"SET value {tok!r}")
        if not p.accept_op(","):
            break
    return name, ", ".join(vals)


def config_set(config: list[str], name: str, value: str) -> list[str]:
    out, done = [], False
    for e in config:
        if e.split("=", 1)[0] == name:
            out.append(f"{name}={value}"); done = True
        else:
            out.append(e)
    return out if done else out + [f"{name}={value}"]


# ── the model ─────────────────────────────────────────────────────────────────────────────────────────────────────
def acl_add(acl: dict, grantee: str, privs, grantable=False):
    g = acl.setdefault(grantee, {})
    for pr in privs:
        g[pr] = g.get(pr, False) or grantable


def acl_remove(acl: dict, grantee: str, privs, grant_option_only=False):
    g = acl.get(grantee, {})
    for pr in privs:
        if pr in g:
            if grant_option_only:
                g[pr] = False
            else:
                del g[pr]
    if not g:
        acl.pop(grantee, None)


def acl_rows(acl: dict) -> list:
    return sorted([g, pr, gr] for g, ps in acl.items() for pr, gr in ps.items())


class Model:
    def __init__(self):
        self.types = Types()
        self.tables = {}     # name -> {kind, owner, acl, cols: [names], col_acl: {col: acl}}
        self.functions = {}  # (name, input types) -> {...}
        self.triggers = {}   # (table, name) -> {...}
        self.schema = {"owner": DBOWNER_ROLE, "acl": {}}  # R1
        acl_add(self.schema["acl"], DBOWNER_ROLE, ("USAGE", "CREATE"))
        acl_add(self.schema["acl"], "PUBLIC", ("USAGE",))
        self.defaults = {"r": {}, "f": {}, "S": {}}  # per-schema (public, FOR ROLE hyperchat_owner) default ACLs
        self.role = None  # the role migrations run as (env.py)
        self.scope_fns = frozenset()  # I10's function names: never an extension's
        # pgcrypto / citext (0001: CREATE EXTENSION) install functions in public that no migration defines; only
        # these names may be granted without a CREATE FUNCTION in the stream, and none of them is in I10's scope
        self.extension_fns = frozenset({"digest", "hmac", "gen_random_bytes", "crypt", "gen_salt", "encrypt",
                                        "decrypt", "pgp_sym_encrypt", "pgp_sym_decrypt", "armor", "dearmor"})
        self.log = []      # per-statement classification notes (counts only in the output)

    # ── tables ──
    def new_table(self, name, kind, cols):
        if name in self.tables:
            raise Unmodelled(f"table {name} created twice")
        acl = {}
        acl_add(acl, self.role, TABLE_ALL)  # R2
        for g, ps in self.defaults["r"].items():
            acl_add(acl, g, ps)
        self.tables[name] = {"kind": kind, "owner": self.role, "acl": acl, "cols": list(cols), "col_acl": {}}

    def table(self, name):
        if name not in self.tables:
            raise Unmodelled(f"unknown table {name}")
        return self.tables[name]

    # ── functions ──
    def lookup(self, name, types_):
        key = (name, tuple(types_))
        if key not in self.functions:
            raise Unmodelled(f"unknown function {name}{types_}")
        return key

    def by_name(self, name):
        keys = [k for k in self.functions if k[0] == name]
        if len(keys) != 1:
            raise Unmodelled(f"function {name} is not unique ({len(keys)})")
        return keys[0]


def parse_privs(p: P) -> tuple[list[str], dict]:
    """GRANT/REVOKE privilege list up to ON -> (privileges, {privilege: [columns]} for column privileges)."""
    privs, cols = [], {}
    while True:
        if p.accept("ALL"):
            p.accept("PRIVILEGES")
            privs.append("ALL")
        else:
            word = p.ident().upper()
            privs.append(word)
            if p.peek().kind == "op" and p.peek().val == "(":
                cols[word] = [t.val.lower() if t.kind == "id" else t.val for t in p.balanced()
                              if t.kind in ("id", "qid")]
        if not p.accept_op(","):
            break
    return privs, cols


def parse_grantees(p: P) -> list[str]:
    out = []
    while True:
        if p.accept("PUBLIC"):
            out.append("PUBLIC")
        else:
            p.accept("GROUP")
            out.append(p.ident())
        if not p.accept_op(","):
            return out


def apply_grant(m: Model, stmt: str, toks: list[Tok]):
    p = P(toks)
    grant = p.next().val.upper() == "GRANT"
    option_only = False
    if not grant and p.at("GRANT") and p.peek(1).kw("OPTION"):
        p.i += 3  # GRANT OPTION FOR
        option_only = True
    if p.peek().kind in ("id", "qid") and p.peek(1).kw("TO", "FROM") and not p.at("ALL", "SELECT", "INSERT",
                                                                                   "UPDATE", "DELETE", "EXECUTE"):
        raise Unmodelled("role membership GRANT / REVOKE inside a migration")
    privs, cols = parse_privs(p)
    p.expect("ON")
    target = []
    if p.accept("ALL"):
        what = p.ident().upper()
        p.expect("IN"); p.expect("SCHEMA")
        if p.ident() != "public":
            raise Unmodelled("ALL ... IN SCHEMA other than public")
        kind = {"TABLES": "table_all", "FUNCTIONS": "function_all", "SEQUENCES": "sequence_all",
                "ROUTINES": "function_all"}[what]
    elif p.accept("SCHEMA"):
        kind = "schema"
        target = [p.ident()]
        while p.accept_op(","):
            target.append(p.ident())
    elif p.at("FUNCTION", "ROUTINE", "PROCEDURE"):
        p.next()
        kind = "function"
        while True:
            _, name = p.qname()
            args = parse_args(p.balanced(), m.types)
            if (name, input_types(args)) in m.functions or name in m.scope_fns:
                target.append((name, input_types(args)))
            elif name in m.extension_fns:  # pgcrypto's own functions (0001's CREATE EXTENSION): outside I10
                m.log.append(("grant", f"extension function {name}: outside I10"))
            else:
                raise Unmodelled(f"unknown function {name}")
            if not p.accept_op(","):
                break
    elif p.accept("SEQUENCE"):
        return  # sequences are outside I10
    elif p.accept("TYPE", "DOMAIN", "DATABASE", "LANGUAGE", "TABLESPACE"):
        raise Unmodelled("GRANT on a type / domain / database / language / tablespace")
    else:
        p.accept("TABLE")
        kind = "table"
        while True:
            schema, name = p.qname()
            if schema != "public":
                raise Unmodelled(f"GRANT on {schema}.{name}")
            target.append(name)
            if not p.accept_op(","):
                break
    p.expect("TO" if grant else "FROM")
    grantees = parse_grantees(p)
    grantable = False
    if grant and p.accept("WITH"):
        p.expect("GRANT"); p.expect("OPTION")
        grantable = True
    if p.accept("GRANTED"):
        raise Unmodelled("GRANTED BY")
    if not grant:
        p.accept("RESTRICT")
        if p.accept("CASCADE"):
            raise Unmodelled("REVOKE ... CASCADE")
    if not p.done():
        raise Unmodelled(f"trailing tokens in GRANT/REVOKE: {p.peek()!r}")

    def change(acl, ps):
        for g in grantees:
            (acl_add(acl, g, ps, grantable) if grant else acl_remove(acl, g, ps, option_only))

    if kind == "sequence_all":
        return
    if kind == "schema":
        for s in target:
            if s != "public":
                raise Unmodelled(f"schema {s}")
            change(m.schema["acl"], ["USAGE", "CREATE"] if privs == ["ALL"] else privs)
        return
    if kind in ("function", "function_all"):
        keys = list(m.functions) if kind == "function_all" else [m.lookup(n, t) for n, t in target]
        if privs not in (["EXECUTE"], ["ALL"]):
            raise Unmodelled(f"function privileges {privs}")
        for k in keys:
            change(m.functions[k]["acl"], ["EXECUTE"])
        return
    tables = list(m.tables) if kind == "table_all" else target
    if kind == "table_all":  # views and tables alike (pg_class relkind r, v, m, f, p)
        pass
    for t in tables:
        tab = m.table(t)
        table_privs = [x for x in privs if x not in cols]
        if "ALL" in table_privs:
            table_privs = [x for x in table_privs if x != "ALL"] + list(TABLE_ALL)
        if table_privs:
            change(tab["acl"], table_privs)
            if not grant:  # R7: the same privilege on every column goes too
                for c, acl in tab["col_acl"].items():
                    for g in grantees:
                        acl_remove(acl, g, table_privs, option_only)
        for pr, cs in cols.items():
            for c in cs:
                if c not in tab["cols"]:
                    raise Unmodelled(f"column {t}.{c} is unknown")
                change(tab["col_acl"].setdefault(c, {}), [pr])
        tab["col_acl"] = {c: a for c, a in tab["col_acl"].items() if a}


def apply_default_privileges(m: Model, toks: list[Tok]):
    p = P(toks)
    p.expect("ALTER"); p.expect("DEFAULT"); p.expect("PRIVILEGES")
    p.expect("FOR"); p.accept("ROLE", "USER")
    if p.ident() != OWNER:
        raise Unmodelled("default privileges for another role")
    p.expect("IN"); p.expect("SCHEMA")
    if p.ident() != "public":
        raise Unmodelled("default privileges in another schema")
    grant = p.next().val.upper() == "GRANT"
    privs, cols = parse_privs(p)
    if cols:
        raise Unmodelled("column default privileges")
    p.expect("ON")
    objtype = {"TABLES": "r", "FUNCTIONS": "f", "ROUTINES": "f", "SEQUENCES": "S"}[p.next().val.upper()]
    p.expect("TO" if grant else "FROM")
    grantees = parse_grantees(p)
    if not p.done():
        raise Unmodelled("trailing tokens in ALTER DEFAULT PRIVILEGES")
    if "ALL" in privs:
        raise Unmodelled("ALL in default privileges")
    acl = m.defaults[objtype]
    for g in grantees:  # R4: a per-schema REVOKE only removes what an earlier per-schema GRANT added
        (acl_add(acl, g, privs) if grant else acl_remove(acl, g, privs))


def parse_columns(body: list[Tok]) -> list[str]:
    cols = []
    for part in split_commas(body):
        if not part:
            continue
        if part[0].kw("CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN", "EXCLUDE", "LIKE"):
            if part[0].kw("LIKE"):
                raise Unmodelled("CREATE TABLE ... LIKE")
            continue
        cols.append(part[0].val if part[0].kind == "qid" else part[0].val.lower())
    return cols


def apply_create_table(m: Model, toks: list[Tok]):
    p = P(toks)
    p.expect("CREATE")
    if p.accept("TEMP", "TEMPORARY", "UNLOGGED"):
        raise Unmodelled("TEMP / UNLOGGED table at top level")
    p.expect("TABLE")
    if p.accept("IF"):
        raise Unmodelled("CREATE TABLE IF NOT EXISTS")
    schema, name = p.qname()
    if schema != "public":
        raise Unmodelled(f"table in schema {schema}")
    if p.at("PARTITION", "OF"):
        raise Unmodelled("partitioned / typed table")
    cols = parse_columns(p.balanced())
    rest = " ".join(t.val.upper() for t in p.t[p.i:])
    if any(w in rest for w in ("INHERITS", "PARTITION", " AS ")):
        raise Unmodelled(f"CREATE TABLE {name} {rest[:40]}")
    m.new_table(name, "r", cols)


def apply_create_view(m: Model, toks: list[Tok]):
    p = P(toks)
    p.expect("CREATE")
    replace = p.accept("OR") and (p.expect("REPLACE") or True)
    if p.accept("MATERIALIZED", "TEMP", "TEMPORARY", "RECURSIVE"):
        raise Unmodelled("materialized / temp / recursive view")
    p.expect("VIEW")
    schema, name = p.qname()
    if schema != "public":
        raise Unmodelled(f"view in schema {schema}")
    if p.peek().kind == "op" and p.peek().val == "(":
        raise Unmodelled("view column list")
    if replace and name in m.tables:
        if m.tables[name]["kind"] != "v":
            raise Unmodelled(f"CREATE OR REPLACE VIEW over a {m.tables[name]['kind']}")
        return  # owner, ACL and triggers are kept (CREATE VIEW, Description)
    m.new_table(name, "v", [])  # the view's columns are never granted per column in scope (checked by GRANT)


def apply_alter_table(m: Model, toks: list[Tok]):
    p = P(toks)
    p.expect("ALTER"); p.expect("TABLE")
    p.accept("ONLY")
    if p.accept("IF"):
        p.expect("EXISTS")
    schema, name = p.qname()
    if schema != "public":
        raise Unmodelled(f"ALTER TABLE {schema}.{name}")
    tab = m.table(name)
    for part in split_commas(p.t[p.i:]):
        q = P(part)
        if q.accept("ADD"):
            if q.at("CONSTRAINT", "CHECK", "PRIMARY", "UNIQUE", "FOREIGN", "EXCLUDE"):
                continue
            q.accept("COLUMN")
            if q.accept("IF"):
                q.expect("NOT"); q.expect("EXISTS")
                raise Unmodelled("ADD COLUMN IF NOT EXISTS")
            tab["cols"].append(q.ident())
        elif q.accept("DROP"):
            if q.accept("CONSTRAINT"):
                continue
            q.accept("COLUMN")
            if q.accept("IF"):
                q.expect("EXISTS")
            col = q.ident()
            tab["cols"].remove(col)
            tab["col_acl"].pop(col, None)
        elif q.accept("ALTER", "VALIDATE"):
            if q.peek().kw("COLUMN") or q.peek().kind in ("id", "qid") or q.peek().kw("CONSTRAINT"):
                continue
            raise Unmodelled(f"ALTER TABLE {name} ALTER {q.peek()!r}")
        elif q.accept("DISABLE", "ENABLE"):
            on = part[0].val.upper() == "ENABLE"
            if q.accept("REPLICA", "ALWAYS"):
                raise Unmodelled("ENABLE REPLICA / ALWAYS TRIGGER")
            if q.accept("ROW"):
                raise Unmodelled(f"ROW LEVEL SECURITY on {name}")
            q.expect("TRIGGER")
            tg = q.ident()
            if tg in ("all", "user"):
                raise Unmodelled("DISABLE TRIGGER ALL / USER")
            m.triggers[(name, tg)]["enabled"] = "O" if on else "D"
        elif q.accept("OWNER", "RENAME", "SET", "RESET", "FORCE", "NO", "INHERIT", "CLUSTER", "REPLICA", "OF",
                      "ATTACH", "DETACH"):
            raise Unmodelled(f"ALTER TABLE {name} {part[0].val.upper()}")
        else:
            raise Unmodelled(f"ALTER TABLE {name}: {part[0]!r}")


def apply_function(m: Model, stmt: str, toks: list[Tok]):
    p = P(toks)
    p.expect("CREATE")
    replace = False
    if p.accept("OR"):
        p.expect("REPLACE")
        replace = True
    if p.accept("PROCEDURE"):
        raise Unmodelled("CREATE PROCEDURE")
    p.expect("FUNCTION")
    schema, name = p.qname()
    if schema != "public":
        raise Unmodelled(f"function in schema {schema}")
    args = parse_args(p.balanced(), m.types)
    h = {"lanname": None, "provolatile": "v", "proisstrict": False, "prosecdef": False, "proleakproof": False,
         "proparallel": "u", "proconfig": [], "src": None, "returns": None, "retset": False}
    while not p.done():
        if p.accept("RETURNS"):
            if p.accept("SETOF"):
                h["retset"] = True
            if p.accept("TABLE"):
                cols = parse_args(p.balanced(), m.types)
                args.extend({**col, "mode": "TABLE"} for col in cols)
                # TABLE columns are OUT parameters: one column -> its own type (still SETOF), else record
                h["returns"], h["retset"] = (cols[0]["type"] if len(cols) == 1 else "record"), True
            else:
                start = p.i
                while not p.peek().kw("LANGUAGE", "AS", "IMMUTABLE", "STABLE", "VOLATILE", "STRICT", "CALLED",
                                       "SECURITY", "SET", "PARALLEL", "COST", "ROWS", "LEAKPROOF", "NOT", "RETURNS",
                                       "EXTERNAL", "WINDOW", "SUPPORT", "TRANSFORM") and not p.done():
                    if p.peek().kind == "op" and p.peek().val == "(":
                        p.balanced()
                        continue
                    p.next()
                h["returns"] = m.types.norm(type_words(p.t[start:p.i]))
        elif p.accept("LANGUAGE"):
            h["lanname"] = p.ident()
        elif p.at("IMMUTABLE", "STABLE", "VOLATILE"):
            h["provolatile"] = p.next().val[0].lower()
        elif p.accept("STRICT"):
            h["proisstrict"] = True
        elif p.accept("CALLED"):
            p.expect("ON"); p.expect("NULL"); p.expect("INPUT")
        elif p.at("RETURNS") and False:
            pass
        elif p.accept("SECURITY"):
            h["prosecdef"] = p.ident() == "definer"
        elif p.accept("EXTERNAL"):
            p.expect("SECURITY")
            h["prosecdef"] = p.ident() == "definer"
        elif p.accept("LEAKPROOF"):
            h["proleakproof"] = True
        elif p.accept("NOT"):
            p.expect("LEAKPROOF")
        elif p.accept("PARALLEL"):
            h["proparallel"] = {"unsafe": "u", "restricted": "r", "safe": "s"}[p.ident()]
        elif p.accept("COST", "ROWS"):
            p.next()
        elif p.accept("SET"):
            k, v = parse_set(p)
            h["proconfig"] = config_set(h["proconfig"], k, v)
        elif p.accept("AS"):
            tok = p.next()
            if tok.kind != "str" or p.accept_op(","):
                raise Unmodelled("a function body that is not one string")
            h["src"] = tok.val
        elif p.accept_op(";"):
            continue
        else:
            raise Unmodelled(f"function {name} header: {p.peek()!r}")
    if p.peek().kind != "eof":
        raise Unmodelled("trailing tokens")
    if h["src"] is None or h["lanname"] is None:
        raise Unmodelled(f"function {name} without a body or a language")
    outs = [a for a in args if a["mode"] in ("OUT", "INOUT")]
    if h["returns"] is None:  # R9
        if not outs:
            raise Unmodelled(f"function {name} without RETURNS")
        h["returns"] = outs[0]["type"] if len(outs) == 1 else "record"
    h["args"] = identity_args(args)
    key = (name, input_types(args))
    if key in m.functions:
        if not replace:
            raise Unmodelled(f"function {name} created twice")
        old = m.functions[key]
        h["owner"], h["acl"] = old["owner"], old["acl"]  # R5
    else:
        acl = {}
        acl_add(acl, m.role, ("EXECUTE",))      # R3
        acl_add(acl, "PUBLIC", ("EXECUTE",))
        for g, ps in m.defaults["f"].items():    # R4: per-schema grants only (none at any head)
            acl_add(acl, g, ps)
        h["owner"], h["acl"] = m.role, acl
    m.functions[key] = h


def apply_alter_function(m: Model, toks: list[Tok]):
    p = P(toks)
    p.expect("ALTER"); p.expect("FUNCTION")
    _, name = p.qname()
    key = m.lookup(name, input_types(parse_args(p.balanced(), m.types)))
    f = m.functions[key]
    while not p.done():
        if p.accept("SET"):
            if p.at("SCHEMA"):
                raise Unmodelled("ALTER FUNCTION SET SCHEMA")
            k, v = parse_set(p)
            f["proconfig"] = config_set(f["proconfig"], k, v)
        elif p.accept("RESET"):
            if p.accept("ALL"):
                f["proconfig"] = []
            else:
                k = p.ident()
                f["proconfig"] = [e for e in f["proconfig"] if e.split("=", 1)[0] != k]
        elif p.accept("SECURITY"):
            f["prosecdef"] = p.ident() == "definer"
        elif p.at("IMMUTABLE", "STABLE", "VOLATILE"):
            f["provolatile"] = p.next().val[0].lower()
        elif p.accept("OWNER"):
            p.expect("TO")
            f["owner"] = p.ident()
            raise Unmodelled("ALTER FUNCTION OWNER (ACL owner rewrite is not modelled)")
        else:
            raise Unmodelled(f"ALTER FUNCTION {name}: {p.peek()!r}")


def apply_drop_function(m: Model, toks: list[Tok]):
    p = P(toks)
    p.expect("DROP"); p.expect("FUNCTION")
    if_exists = p.accept("IF") and (p.expect("EXISTS") or True)
    while True:
        _, name = p.qname()
        key = (name, input_types(parse_args(p.balanced(), m.types)))
        if key in m.functions:
            if any(t["fn"] == key for t in m.triggers.values()):
                raise Unmodelled(f"DROP FUNCTION {name}: a trigger still uses it")
            del m.functions[key]
        elif not if_exists:
            raise Unmodelled(f"DROP FUNCTION {name}: unknown")
        if not p.accept_op(","):
            break
    p.accept("RESTRICT")
    if p.accept("CASCADE"):
        raise Unmodelled("DROP FUNCTION ... CASCADE")
    if not p.done():
        raise Unmodelled("trailing tokens in DROP FUNCTION")


def apply_trigger(m: Model, toks: list[Tok]):
    p = P(toks)
    p.expect("CREATE")
    if p.accept("OR"):
        raise Unmodelled("CREATE OR REPLACE TRIGGER")
    constraint = p.accept("CONSTRAINT")
    p.expect("TRIGGER")
    name = p.ident()
    tgtype = 0
    if p.accept("BEFORE"):
        tgtype |= 2
    elif p.accept("INSTEAD"):
        p.expect("OF")
        tgtype |= 64
    else:
        p.expect("AFTER")
    cols = []
    while True:
        ev = p.ident().upper()
        tgtype |= {"INSERT": 4, "DELETE": 8, "UPDATE": 16, "TRUNCATE": 32}[ev]
        if ev == "UPDATE" and p.accept("OF"):
            while True:
                cols.append(p.ident())
                if not p.accept_op(","):
                    break
        if not p.accept("OR"):
            break
    p.expect("ON")
    schema, table = p.qname()
    if schema != "public":
        raise Unmodelled(f"trigger on {schema}.{table}")
    deferrable = initdeferred = False
    row, when = constraint, False
    while not p.at("EXECUTE"):
        if p.accept("FROM"):
            p.qname()
        elif p.accept("NOT"):
            p.expect("DEFERRABLE")
        elif p.accept("DEFERRABLE"):
            deferrable = True
        elif p.accept("INITIALLY"):
            initdeferred = p.ident() == "deferred"
        elif p.accept("FOR"):
            p.accept("EACH")
            row = p.ident() == "row"
        elif p.accept("WHEN"):
            p.balanced()
            when = True
        elif p.accept("REFERENCING"):
            raise Unmodelled("transition tables")
        else:
            raise Unmodelled(f"trigger {name}: {p.peek()!r}")
    p.expect("EXECUTE")
    p.accept("FUNCTION") or p.expect("PROCEDURE")
    _, fn = p.qname()
    targs = []
    for part in split_commas(p.balanced()):
        if len(part) != 1:
            raise Unmodelled("trigger argument expression")
        targs.append(part[0].val)
    if not p.done():
        raise Unmodelled("trailing tokens in CREATE TRIGGER")
    if row:
        tgtype |= 1
    key = (table, name)
    if key in m.triggers:
        raise Unmodelled(f"trigger {key} created twice")
    tab = m.table(table)
    for c in cols:
        if c not in tab["cols"]:
            raise Unmodelled(f"UPDATE OF unknown column {table}.{c}")
    m.triggers[key] = {
        "fn": m.lookup(fn, ()), "tgtype": tgtype, "enabled": "O", "tgnargs": len(targs),
        "tgargs": b"".join(a.encode() + b"\x00" for a in targs).hex(), "deferrable": deferrable,
        "initdeferred": initdeferred, "is_constraint": constraint, "no_qual": not when,
        "update_cols": sorted(cols, key=tab["cols"].index)}


def apply_drop_trigger(m: Model, toks: list[Tok]):
    p = P(toks)
    p.expect("DROP"); p.expect("TRIGGER")
    if_exists = p.accept("IF") and (p.expect("EXISTS") or True)
    name = p.ident()
    p.expect("ON")
    _, table = p.qname()
    p.accept("RESTRICT")
    if p.accept("CASCADE") or not p.done():
        raise Unmodelled("DROP TRIGGER ... CASCADE / trailing tokens")
    if (table, name) in m.triggers:
        del m.triggers[(table, name)]
    elif not if_exists:
        raise Unmodelled(f"DROP TRIGGER {name}: unknown")


def apply_create_type(m: Model, toks: list[Tok]):
    p = P(toks)
    p.expect("CREATE"); p.expect("TYPE")
    schema, name = p.qname()
    if schema != "public":
        raise Unmodelled(f"type in {schema}")
    m.types.custom.add(name)


# ── DO blocks ─────────────────────────────────────────────────────────────────────────────────────────────────────
_DDL_IN_DO = re.compile(r"(?:^|;|\bTHEN|\bLOOP|\bELSE|\bBEGIN)\s*(EXECUTE|GRANT|REVOKE|ALTER|CREATE|DROP|COMMENT|"
                        r"SECURITY|SET\s+ROLE|RESET)\b", re.I)


def _do_0043(m: Model, stmt: str):
    """0043: EXECUTE format('ALTER FUNCTION %s SET search_path = <path>', f) for every SECURITY DEFINER function in
    public whose name is in the migration's list, exactly the listed count (else the block raises)."""
    names = re.findall(r"'([a-z_]+)'", re.search(r"p\.proname IN \(([^)]*)\)", stmt).group(1))
    path = re.search(r"SET search_path = ([^']*)'", stmt).group(1).strip()
    expected = int(re.search(r"IF n <> (\d+) THEN", stmt).group(1))
    hits = [k for k, f in m.functions.items() if f["prosecdef"] and k[0] in names]
    if len(hits) != expected:
        raise Unmodelled(f"0043 would raise: {len(hits)} definers, {expected} expected")
    value = ", ".join(quote_ident(x.strip()) for x in path.split(","))
    for k in hits:
        m.functions[k]["proconfig"] = config_set(m.functions[k]["proconfig"], "search_path", value)


DO_BLOCKS = {  # revision -> (classification, handler or None); every DO block with dynamic or static DDL is listed
    "0043": ("dynamic ALTER FUNCTION ... SET search_path over a named list of SECURITY DEFINER functions (in scope)",
             _do_0043),
    "0046": ("EXECUTE format('ALTER TABLE public.donations ADD CONSTRAINT ...'): a CHECK constraint, outside I10",
             None),
    "0081": ("UPDATE agency_commission_policy, ALTER TABLE ... ADD CONSTRAINT and EXECUTE format('COMMENT ON "
             "CONSTRAINT ...'): data, a CHECK and a comment, outside I10", None),
}

IGNORED = ("CREATE INDEX", "CREATE UNIQUE INDEX", "DROP INDEX", "INSERT INTO", "UPDATE ", "DELETE FROM", "COMMENT ON",
           "CREATE EXTENSION", "SELECT ", "ANALYZE", "SET LOCAL", "LOCK TABLE")


def apply_statement(m: Model, rev: str, stmt: str, do_seen: dict):
    u = " ".join(stmt.split()).upper()
    if u.startswith("DO "):
        body = re.sub(r"'(?:[^']|'')*'", "''", stmt)
        if not _DDL_IN_DO.search(body):
            m.log.append((rev, "DO guard/data block (no DDL)"))
            return
        if rev not in DO_BLOCKS:
            raise Unmodelled(f"{rev}: a DO block with DDL is not classified")
        do_seen[rev] = do_seen.get(rev, 0) + 1
        what, handler = DO_BLOCKS[rev]
        m.log.append((rev, "DO " + what))
        if handler:
            handler(m, stmt)
        return
    if u.startswith(IGNORED):
        return
    toks = tokenize(stmt)
    if u.startswith(("GRANT ", "REVOKE ")):
        apply_grant(m, stmt, toks)
    elif u.startswith("ALTER DEFAULT PRIVILEGES"):
        apply_default_privileges(m, toks)
    elif u.startswith("CREATE TABLE") or u.startswith(("CREATE TEMP", "CREATE UNLOGGED")):
        apply_create_table(m, toks)
    elif u.startswith(("CREATE VIEW", "CREATE OR REPLACE VIEW", "CREATE MATERIALIZED")):
        apply_create_view(m, toks)
    elif u.startswith("ALTER TABLE"):
        apply_alter_table(m, toks)
    elif u.startswith(("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", "CREATE PROCEDURE")):
        apply_function(m, stmt, toks)
    elif u.startswith("ALTER FUNCTION"):
        apply_alter_function(m, toks)
    elif u.startswith("DROP FUNCTION"):
        apply_drop_function(m, toks)
    elif u.startswith(("CREATE TRIGGER", "CREATE CONSTRAINT TRIGGER", "CREATE OR REPLACE TRIGGER")):
        apply_trigger(m, toks)
    elif u.startswith("DROP TRIGGER"):
        apply_drop_trigger(m, toks)
    elif u.startswith("CREATE TYPE"):
        apply_create_type(m, toks)
    else:
        raise Unmodelled(f"statement kind not modelled: {u[:80]}")


# ── inputs ────────────────────────────────────────────────────────────────────────────────────────────────────────
class RecordingOp:
    def __init__(self):
        self.sql = []

    def execute(self, sql, *args, **kwargs):
        if args or kwargs:
            raise Unmodelled("op.execute with execution options")
        self.sql.append(str(sql))

    def __getattr__(self, name):
        raise Unmodelled(f"op.{name} is not recorded (only op.execute)")


def migrations() -> list[tuple[str, list[str]]]:
    """(revision, [statements]) in the down_revision chain order, each upgrade() run on a recording op."""
    mods = {}
    for f in sorted(VERSIONS.glob("[0-9][0-9][0-9][0-9]_*.py")):
        spec = importlib.util.spec_from_file_location(f"phase2b_rev_{f.stem}", f)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mods[mod.revision] = mod
    order, nxt = [], {m.down_revision: r for r, m in mods.items()}
    cur = nxt.get(None)
    while cur:
        order.append(cur)
        cur = nxt.get(cur)
    if len(order) != len(mods):
        raise Unmodelled("the revision chain is not linear")
    out = []
    for rev in order:
        rec = RecordingOp()
        mods[rev].op = rec
        mods[rev].upgrade()
        out.append((rev, [s for sql in rec.sql for s in split_statements(sql)]))
    return out


def migration_role() -> str:
    """env.py: SET ROLE "<OWNER_ROLE>" (default hyperchat_owner) before run_migrations, so alembic_version and every
    object is created by that role."""
    text = (ROOT / "database" / "migrations" / "env.py").read_text(encoding="utf-8")
    m = re.search(r'OWNER_ROLE = os\.environ\.get\("HYPERCHAT_SCHEMA_OWNER", "([a-z_]+)"\)', text)
    online = text[text.index("def run_migrations_online"):]
    if not m or online.index("SET ROLE") > online.index("run_migrations()"):
        raise Unmodelled("env.py: the migration role is not established before run_migrations")
    return m.group(1)


def roles_edge() -> dict:
    """roles.sql: the migrator -> owner membership options as granted (R12)."""
    text = (ROOT / "deploy" / "postgres" / "roles.sql").read_text(encoding="utf-8")
    plain = text[:text.index("-- Re-assert")]
    noinherit = plain.index("ALTER ROLE hyperchat_migrator NOINHERIT;")
    grant = plain.index("GRANT hyperchat_owner TO hyperchat_migrator;")
    if noinherit > grant:
        raise Unmodelled("roles.sql grants the membership before NOINHERIT")
    if re.search(r"GRANT hyperchat_owner TO hyperchat_migrator WITH (ADMIN|INHERIT TRUE)", text):
        raise Unmodelled("roles.sql grants ADMIN or INHERIT TRUE")
    return {"admin_option": False, "inherit_option": False, "set_option": True}


def database_owner() -> str:
    text = (ROOT / "deploy" / "postgres" / "setup_cluster.sh").read_text(encoding="utf-8")
    m = re.search(r'CREATE DATABASE \\"\$DB\\" OWNER ([a-z_]+)"', text)
    if not m:
        raise Unmodelled("setup_cluster.sh: CREATE DATABASE ... OWNER not found")
    return m.group(1)


def scope():
    """I10's scope names (never values) from the verifier registry: the union over every head, as load() reads it."""
    sys.path.insert(0, str(ROOT / "backend"))
    from app.payments import verify  # noqa: E402
    u = verify.all_heads()
    return (list(verify.EXPECTED_HEADS), sorted(u.functions), sorted(set(u.read_relations) | set(u.rights_relations)),
            sorted(u.rights_relations), sorted(u.trigger_relations))


# ── emission ──────────────────────────────────────────────────────────────────────────────────────────────────────
def snapshot(m: Model, fn_names, rels, rights, trig_rels, edge, dbowner) -> dict:
    fns = {}
    for (name, _), f in sorted(m.functions.items()):
        if name not in fn_names:
            continue
        if name in fns:
            raise Unmodelled(f"{name} is overloaded")
        fns[name] = {"args": f["args"], "returns": f["returns"], "retset": f["retset"], "lanname": f["lanname"],
                     "provolatile": f["provolatile"], "proisstrict": f["proisstrict"], "prosecdef": f["prosecdef"],
                     "proleakproof": f["proleakproof"], "proparallel": f["proparallel"],
                     "proconfig": f["proconfig"] or None, "owner": f["owner"],
                     "src_md5": hashlib.md5(f["src"].encode("utf-8")).hexdigest(), "acl": acl_rows(f["acl"])}
    relations = {}
    for name in rels:
        t = m.tables.get(name)
        if t is None:
            continue
        r = {"kind": t["kind"], "owner": t["owner"]}
        if name in rights:
            r["acl"] = acl_rows(t["acl"])
            r["column_acl"] = sorted([c, *row] for c, a in t["col_acl"].items() for row in acl_rows(a))
        relations[name] = r
    triggers = {}
    for (table, name), t in sorted(m.triggers.items()):
        if table not in trig_rels:
            continue
        f = m.functions[t["fn"]]
        triggers[f"{table}.{name}"] = {"fn": t["fn"][0], "fn_args": f["args"], "tgtype": t["tgtype"],
                                       "enabled": t["enabled"], "tgnargs": t["tgnargs"], "tgargs": t["tgargs"],
                                       "deferrable": t["deferrable"], "initdeferred": t["initdeferred"],
                                       "is_constraint": t["is_constraint"], "no_qual": t["no_qual"],
                                       "update_cols": t["update_cols"]}
    return {"functions": fns, "relations": relations, "triggers": triggers,
            "schema_public": {"owner": m.schema["owner"], "acl": acl_rows(m.schema["acl"])},
            "migrator_edge": edge, "database_owner": dbowner}


def derive() -> dict:
    heads, fn_names, rels, rights, trig_rels = scope()
    m = Model()
    m.role = migration_role()
    m.scope_fns = frozenset(fn_names)
    assert not m.scope_fns & m.extension_fns
    edge, dbowner = roles_edge(), database_owner()
    m.new_table("alembic_version", "r", ["version_num"])  # created by alembic as m.role before 0001 (env.py)
    out, do_seen = {}, {}
    for rev, stmts in migrations():
        for i, s in enumerate(stmts):
            try:
                apply_statement(m, rev, s, do_seen)
            except Unmodelled as e:
                raise Unmodelled(f"{rev} statement {i}: {e}\n{s[:400]}") from None
            except (KeyError, ValueError, IndexError) as e:
                raise Unmodelled(f"{rev} statement {i}: {type(e).__name__} {e}\n{s[:400]}") from None
        if rev in heads:
            out[rev] = snapshot(m, set(fn_names), rels, set(rights), set(trig_rels), edge, dbowner)
    missing = set(heads) - set(out)
    if missing or set(DO_BLOCKS) - set(do_seen):
        raise Unmodelled(f"heads not reached {sorted(missing)} / DO blocks not seen {set(DO_BLOCKS) - set(do_seen)}")
    return {"derivation": DERIVATION_VERSION, "server_major": 17, "heads": out,
            "scope": {"functions": fn_names, "relations": rels, "rights_relations": rights,
                      "trigger_relations": trig_rels}}


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=str(ROOT / "database" / "phase2b" / "derived" / "i10-derivation-pg17.json"))
    ap.add_argument("--check", action="store_true", help="re-derive and fail unless it equals the committed file")
    a = ap.parse_args(argv)
    text = canonical(derive()) + "\n"
    digest = hashlib.sha256(text.encode()).hexdigest()
    out = pathlib.Path(a.out)
    if a.check:
        committed = out.read_text(encoding="utf-8")
        sha = out.with_suffix(".json.sha256").read_text(encoding="utf-8").split()[0]
        if committed != text or sha != digest:
            print(f"derivation differs from the committed {out} (sha256 now {digest}, committed {sha})")
            return 1
        print(f"derivation equals the committed file: sha256 {digest}")
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8", newline="\n")
    out.with_suffix(".json.sha256").write_text(f"{digest}  {out.name}\n", encoding="utf-8", newline="\n")
    print(f"wrote {out} sha256 {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
