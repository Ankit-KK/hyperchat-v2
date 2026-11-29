"""Security audit run-5, finding 4.3: the per-account sign-in buckets and the per-address reset bucket key on a
locale-independent fold of the email, so every spelling the database can match to one account (citext lowercases
under the cluster ctype: on DEV libc C.UTF-8 maps U+0130 to plain 'i') shares one bucket. No database: in-memory
limiter, synthetic addresses only."""

import asyncio
import unicodedata

import pytest

from app.auth import service as svc_mod
from app.auth.service import AuthError, AuthService
from app.auth.tokens import email_throttle_key, sha256_hex
from app.core.config import Settings

IP = "203.0.113.90"
VICTIM = "victim.icon@example.test"

# Spellings of VICTIM that a database collation may resolve to the same row, plus compatibility forms.
VARIANTS = [
    "VICTIM.ICON@EXAMPLE.TEST",                             # ASCII case
    "vİctim.icon@example.test",                         # U+0130 LATIN CAPITAL LETTER I WITH DOT ABOVE
    "vİctİm.İcon@example.test",              # every 'i' replaced (2^n spellings collapse to one)
    "vi̇ctim.icon@example.test",                        # 'i' + U+0307 COMBINING DOT ABOVE (casefold of U+0130)
    "ｖictim.icon@example.test",                         # U+FF56 FULLWIDTH LATIN SMALL LETTER V
    "  Victim.Icon@Example.Test  ",                          # surrounding spaces
]


@pytest.mark.parametrize("spelling", VARIANTS)
def test_every_spelling_folds_to_the_plain_ascii_address(spelling):
    assert email_throttle_key(spelling) == VICTIM


def test_other_case_mappings_fold_too():
    assert email_throttle_key("Kate@example.test") == "kate@example.test"      # U+212A KELVIN SIGN
    assert email_throttle_key("STRAßE@example.test") == "strasse@example.test"  # sharp s casefolds to ss
    assert email_throttle_key("Élise@example.test") == "elise@example.test"     # precomposed E acute
    assert email_throttle_key("Élise@example.test") == "elise@example.test"    # decomposed E + acute
    assert email_throttle_key("ΣΙΣ@example.test") == email_throttle_key("σις@example.test")


def test_ascii_addresses_keep_the_key_they_had():
    for address in ("victim@example.test", "Some.One+tag@Example.Test", "a_b-c@x.example"):
        assert sha256_hex(email_throttle_key(address)) == sha256_hex(address.strip().lower())


def test_the_key_has_no_combining_marks_and_is_stable():
    key = email_throttle_key("vİctim@example.test")
    assert not any(unicodedata.combining(c) for c in key)
    assert email_throttle_key(key) == key


class LimitRepo:
    """Counts every bucket; the per-account sign-in and per-address reset buckets are what this test is about."""

    def __init__(self) -> None:
        self.counts: dict[tuple[str, str], int] = {}

    async def hit_rate_limit(self, key, bucket, limit, window) -> bool:
        self.counts[(key, bucket)] = self.counts.get((key, bucket), 0) + 1
        return self.counts[(key, bucket)] <= limit

    async def user_by_email(self, email):
        return None  # unknown account: the throttle is decided before the lookup

    async def clear_rate_limits(self, *args):
        return None


def _service(repo) -> AuthService:
    return AuthService(Settings(db_enabled=False, auth_secret="test-only-" + "x" * 32), repo, None, None)


def test_u0130_spellings_share_the_per_account_sign_in_budget(monkeypatch):
    async def fast_verify(password, stored):
        return False
    monkeypatch.setattr(svc_mod, "_verify", fast_verify)
    repo = LimitRepo()
    s = _service(repo)

    def attempt(spelling: str) -> str:
        with pytest.raises(AuthError) as err:
            asyncio.run(s.login(spelling, "wrong-password", IP, None))
        return err.value.reason

    first = [attempt(VICTIM) for _ in range(5)]  # auth:login-account allows 5 per 15 minutes per account and IP
    assert first == ["bad_credentials"] * 5
    for spelling in VARIANTS:  # before the fix each of these got a fresh bucket
        assert attempt(spelling) == "rate_limited", spelling
    account_keys = {k for (k, b) in repo.counts if b == "auth:login-account"}
    assert len(account_keys) == 1


def test_u0130_spellings_share_the_per_address_reset_budget():
    repo = LimitRepo()
    s = _service(repo)
    deferred = []
    for spelling in [VICTIM] * 3 + VARIANTS[1:3]:  # auth:reset allows 3 per hour per address
        asyncio.run(s.request_reset(spelling, IP, lambda fn, *a: deferred.append(a[0])))
    assert deferred == [VICTIM] * 3  # the U+0130 spellings are counted against the same address and send nothing
    email_keys = {k for (k, b) in repo.counts if b == "auth:reset" and k.startswith("email:")}
    assert email_keys == {f"email:{sha256_hex(VICTIM)}"}


def test_a_new_address_per_guess_still_hits_the_account_wide_budget(monkeypatch):
    """Security audit run-5, NV5-2: a client that chooses its address (a forged X-Forwarded-For, or many real
    addresses) gets at most 20 guesses per account per 15 minutes, keyed on the same fold as above. The 21st, even
    with the right password, is the generic refusal: a locked account looks exactly like a wrong password."""
    verified = []

    async def fake_verify(password, stored):
        verified.append(password)
        return False
    monkeypatch.setattr(svc_mod, "_verify", fake_verify)
    repo = LimitRepo()
    s = _service(repo)

    def attempt(spelling: str, ip: str) -> tuple[int, str, str]:
        with pytest.raises(AuthError) as err:
            asyncio.run(s.login(spelling, "wrong-password", ip, None))
        return err.value.status, err.value.error, err.value.reason  # error = the public message

    guesses = [attempt(VARIANTS[i % len(VARIANTS)], f"198.51.100.{i}") for i in range(20)]
    assert [g[2] for g in guesses] == ["bad_credentials"] * 20
    locked = attempt(VICTIM, "203.0.113.200")  # a fresh address, any spelling
    assert locked[2] == "rate_limited" and locked[:2] == guesses[0][:2]  # same status and message as a wrong password
    assert {k for (k, b) in repo.counts if b == "auth:login-account-all"} == {f"acct:{sha256_hex(VICTIM)}"}
    assert len(verified) == 21  # the throttled attempt still costs one password verification (no timing tell)
    assert attempt("someone.else@example.test", "203.0.113.200")[2] == "bad_credentials"  # other accounts unaffected
