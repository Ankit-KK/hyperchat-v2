"""public.stripe_integrity_parse equals app.payments.stripe_integrity.parse on every corpus body (reversals plan 03 §3.1).

The bodies are written from Stripe's docs (UNCONFIRMED until the sandbox capture, OD-10)."""

import dataclasses

import pytest

from app.payments import stripe_integrity as si
from app.payments.razorpay import webhook_json
from tests.integration import fixture_db, requires_db
from tests.payments.stripe_integrity_corpus import corpus

pytestmark = requires_db
CORPUS = corpus()


def python_view(body: bytes) -> dict | None:
    try:
        payload = webhook_json(body)
    except (ValueError, UnicodeDecodeError):
        return None
    e = si.parse(payload)
    return None if e is None else dataclasses.asdict(e)


@pytest.mark.parametrize("name", sorted(CORPUS))
def test_sql_parser_equals_python(name):
    body = CORPUS[name]
    with fixture_db() as conn:
        (got,) = conn.execute("SELECT public.stripe_integrity_parse(%s)", (body,)).fetchone()
    assert got == python_view(body), name


def test_nobody_but_the_owner_may_execute_the_parser():
    with fixture_db() as conn:
        rows = conn.execute("""
            SELECT r.rolname FROM pg_roles r
            WHERE r.rolname LIKE 'hyperchat\\_%%' AND r.rolname <> 'hyperchat_owner'
              AND has_function_privilege(r.oid, 'public.stripe_integrity_parse(bytea)', 'EXECUTE')""").fetchall()
        public = conn.execute("""
            SELECT EXISTS (SELECT 1 FROM pg_proc p, aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                           WHERE p.oid = 'public.stripe_integrity_parse(bytea)'::regprocedure AND a.grantee = 0)
        """).fetchone()[0]
    assert {r for (r,) in rows} <= {"hyperchat_migrator"} and not public  # the migrator inherits nothing (NOINHERIT)
