"""The gate (app.legal.access.require_legal_acceptance) without a database: it fails closed on an empty or unreadable
registry, on a kind with no effective version, and on any outstanding document; an administrator passes without a read."""

import asyncio
from types import SimpleNamespace

import psycopg
import pytest

from app.auth.service import AuthError
from app.legal import access


def doc(key, satisfied, version="v1"):
    return {"document_key": key, "action": "accepted" if key == "creator_terms" else "acknowledged",
            "version": version, "sha256": "0" * 64 if version else None, "public_path": "/x" if version else None,
            "published_at": None, "effective_at": None, "satisfied": satisfied}


class Repo:
    def __init__(self, rows=None, error=None):
        self.rows, self.error, self.calls = rows, error, 0

    async def status(self, user_id, audience="creator"):
        self.calls += 1
        if self.error:
            raise self.error
        return self.rows


def gate(repo, role="streamer"):
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(**({} if repo is None else {"legal": repo}))))
    return asyncio.run(access.require_legal_acceptance(request, SimpleNamespace(id="u1", role=role)))


def refused(repo, role="streamer") -> AuthError:
    with pytest.raises(AuthError) as exc:
        gate(repo, role)
    return exc.value


ALL = ("creator_terms", "privacy_policy", "refund_policy")


def test_every_document_recorded_passes():
    assert gate(Repo([doc(k, True) for k in ALL])) is None


@pytest.mark.parametrize("rows", [
    [doc(k, False, version=None) for k in ALL],  # the empty registry: every kind has no version
    [doc("creator_terms", True), doc("privacy_policy", True), doc("refund_policy", False, version=None)],  # one missing
    [doc("creator_terms", False), doc("privacy_policy", True), doc("refund_policy", True)],  # one outstanding
])
def test_anything_outstanding_is_403_with_the_list(rows):
    err = refused(Repo(rows))
    body = err.body()
    assert err.status == 403 and body["code"] == "legal_acceptance_required"
    assert [d["document_key"] for d in body["outstanding"]] == [r["document_key"] for r in rows if not r["satisfied"]]


@pytest.mark.parametrize("repo", [None, Repo([]), Repo(error=psycopg.OperationalError("down"))])
def test_no_registry_refuses_with_503(repo):
    err = refused(repo)
    assert (err.status, err.body()["code"]) == (503, "legal_registry_unavailable")


def test_an_administrator_passes_without_reading():
    repo = Repo(error=AssertionError("must not be read"))
    assert gate(repo, role="admin") is None and repo.calls == 0
