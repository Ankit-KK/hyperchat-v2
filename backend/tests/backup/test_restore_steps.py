"""The steps after a restore as a whole (app.backup.sessions, links, obs_links, rights): what they must not change, a failure
in the middle, a second run, an older or a wrong database, and the rights of a copy compared with the original."""

import json
import os
import secrets
from contextlib import contextmanager

import psycopg
import pytest

from app.backup import links, obs_links, rights, sessions
from app.payments import verify
from tests.backup.test_restore_databases import only
from tests.backup.test_restore_links import disposable, one, one_open_link_of_each_kind, people, restored, token  # noqa: F401
from tests.integration import FIXTURE_ROLE, PG_HOST, requires_db, target

pytestmark = requires_db
STEPS = {"sessions": (sessions, {"sessions", "agency_sessions"}),
         "links": (links, {*links.LINKS, "partner_api_keys"}),
         "obs_links": (obs_links, {"obs_tokens"})}
MONEY = {"donations", "streamer_donator_totals", "donation_credit_events", "payment_accounting_events", "ledger_entries",
         "ledger_payout_instructions", "payout_accounts"}
IN = "now() + interval '1 hour'"


def everything(conn) -> dict:
    """{table: (rows, digest of every column of every row)} of the whole database; the digests are made in PostgreSQL."""
    tables = [r[0] for r in conn.execute("SELECT tablename::text FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")]
    return {t: conn.execute("SELECT count(*), md5(coalesce(string_agg(r, E'\\n' ORDER BY r COLLATE \"C\"), '')) "
                            f"FROM (SELECT to_jsonb(t)::text AS r FROM public.\"{t}\" t) x").fetchone() for t in tables}


def changed(before: dict, after: dict) -> set:
    assert before.keys() == after.keys() and {t: n for t, (n, _) in before.items()} == {t: n for t, (n, _) in after.items()}
    return {t for t in before if before[t] != after[t]}


def something_to_end(conn) -> str:
    """One open session of both kinds, link of every kind and OBS link; the id of a working partner key."""
    one_open_link_of_each_kind(conn)
    p = people(conn)
    one(conn, "INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, absolute_expires_at) "
              f"VALUES (%s, %s, %s, {IN}, {IN})", p["admin"], token(), token())
    one(conn, "INSERT INTO public.agency_sessions (id, account_id, token_hash, csrf_token_hash, idle_expires_at, "
              f"absolute_expires_at) VALUES (gen_random_uuid(), %s, %s, %s, {IN}, {IN})", p["account"], token(), token())
    one(conn, "INSERT INTO public.obs_tokens (streamer_id, token_hash) VALUES (%s, %s)", p["creator"], token())
    return one(conn, "INSERT INTO public.partner_api_keys (partner_slug, key_hash, key_prefix) VALUES ('p', %s, 'p')", token())


def money(name: str, conn) -> None:
    """A paid donation with its ledger entries, a payout instruction, bank details and an accounting change, all invented;
    written as the migrator acting for the owner, with every trigger on (as tests.integration.fixture_db)."""
    p, tag = people(conn), secrets.token_hex(6)
    with psycopg.connect(host=PG_HOST, port=target()[1], user=FIXTURE_ROLE, dbname=name, autocommit=True) as owner:
        owner.execute("SET ROLE hyperchat_owner")
        donation = one(owner, "INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr, "
                              "payment_status, moderation_status) VALUES (%s, %s, 'Donor', 100, 'INR', 100, 'success', 'approved')",
                       p["creator"], f"restore-{tag}")
        for kind, component, paise in (("gross_recognized", "gross", 10000), ("platform_allocation", "platform", 500),
                                       ("creator_entitlement", "creator", 9500), ("tds_withheld", "tds", 0)):
            one(owner, "INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, amount_minor, "
                       "amount_inr_paise, provider, account, provider_payment_id, source_version, fee_bp, tds_bp, rule_digest) "
                       "VALUES (%s, %s, %s, %s, 'INR', %s, %s, 'razorpay', 'primary', %s, 0, 500, 0, md5('invented'))",
                donation, p["creator"], kind, component, paise, paise, f"pay_{tag}")
        one(owner, "INSERT INTO public.ledger_payout_instructions (streamer_id, as_of, outcome, block_reason) "
                   "VALUES (%s, now(), 'blocked', 'evaluation_failed')", p["creator"])
        one(owner, "INSERT INTO public.payout_accounts (user_id, streamer_id, account_holder_name, bank_name, ifsc_code, "
                   "account_number_encrypted, account_number_last4, account_type) "
                   "VALUES (%s, %s, 'Test Holder', 'Test Bank', 'TEST0000001', 'invented', '0000', 'savings')", p["user"], p["creator"])
        one(owner, "INSERT INTO public.payment_accounting_events (from_state, to_state, from_mode, to_mode, operator, reason, db_user) "
                   "VALUES ('off', 'active', 'hold', 'hold', 'test', 'invented for this test', 'nobody')")


@contextmanager
def failing(conn, event: str, table: str):
    """Every INSERT or UPDATE of a row of this table fails as it would on a full disk."""
    conn.execute("CREATE FUNCTION public.restore_test_stops() RETURNS trigger LANGUAGE plpgsql AS "
                 "$$ BEGIN RAISE EXCEPTION 'stopped in the middle' USING ERRCODE = 'disk_full'; END $$")
    try:
        conn.execute(f"CREATE TRIGGER restore_test_stops BEFORE {event} ON public.{table} FOR EACH ROW "
                     "EXECUTE FUNCTION public.restore_test_stops()")
        yield
    finally:
        conn.execute("DROP FUNCTION public.restore_test_stops() CASCADE")


def connect(dsn: str) -> psycopg.Connection:
    return psycopg.connect(dsn, autocommit=True)


def arguments(made: tuple[str, str]) -> list[str]:
    return ["--dsn", made[1], "--confirm-database", made[0]]


@pytest.mark.parametrize("step", STEPS)
def test_a_step_changes_its_own_tables_alone_and_no_record_of_money(restored, step, monkeypatch, capsys):  # noqa: F811
    module, own = STEPS[step]
    only(monkeypatch)
    with connect(restored[1]) as conn:
        key = something_to_end(conn)
        money(restored[0], conn)
        args = [*arguments(restored), *(["--partner-key", key] if module is links else [])]
        before = everything(conn)
        assert all(before[t][0] for t in MONEY)  # there is something to protect
        assert module.main([*args, "--check-only"]) == 1 and changed(before, everything(conn)) == set()
        assert module.main(args) == 0
        after = everything(conn)
        assert changed(before, after) == own  # each of its own tables, and no other one of the database
        assert module.main(args) == 0 and changed(after, everything(conn)) == set()  # a second run changes nothing
    capsys.readouterr()


@pytest.mark.parametrize("step, table", [("sessions", "agency_sessions"), ("links", "agency_password_reset_tokens"),
                                         ("links", "partner_api_keys")])
def test_a_failure_in_the_middle_changes_nothing_and_the_next_run_completes(restored, step, table, monkeypatch, capsys):  # noqa: F811
    """The table that fails is a late one: the statements before it have already run and must be undone."""
    module, own = STEPS[step]
    only(monkeypatch)
    with connect(restored[1]) as conn:
        key = something_to_end(conn)
        args = [*arguments(restored), *(["--partner-key", key] if module is links else [])]
        before = everything(conn)
        with failing(conn, "UPDATE", table):
            assert module.main(args) == 2
        assert capsys.readouterr() == ("", "not completed: DiskFull; run it again\n") and changed(before, everything(conn)) == set()
        assert module.main([*args, "--check-only"]) == 1  # and it is still reported as not finished
        assert module.main(args) == 0 and changed(before, everything(conn)) == own
    capsys.readouterr()


@pytest.mark.parametrize("step", STEPS)
def test_a_connection_lost_after_the_ending_is_not_called_a_refusal(restored, step, monkeypatch, capsys):  # noqa: F811
    """The ending is saved, then the count fails: the answer must not say that nothing was changed."""
    class Lost(psycopg.Connection):
        def execute(self, query, *args, **kwargs):
            if str(query).startswith("SELECT count(*) FROM public."):
                raise psycopg.OperationalError("the connection is lost")
            return super().execute(query, *args, **kwargs)

    module, own = STEPS[step]
    only(monkeypatch)
    with connect(restored[1]) as conn:
        key = something_to_end(conn)
        args = [*arguments(restored), *(["--partner-key", key] if module is links else [])]
        before = everything(conn)
        with monkeypatch.context() as patch:
            patch.setattr(psycopg, "connect", Lost.connect)
            assert module.main(args) == 2
        assert capsys.readouterr() == ("", "not completed: OperationalError; run it again\n")
        assert changed(before, everything(conn)) == own  # already ended, and it stays so
        assert module.main(args) == 0
    capsys.readouterr()


def test_a_copy_is_not_verified_for_obs_links_until_the_step_completes(restored, monkeypatch, capsys):  # noqa: F811
    """A copy has another number than the original, as a restored database has. A failure between ending the links and
    recording the check leaves them ended and the check open; the next run completes it."""
    with connect(restored[1]) as conn:
        something_to_end(conn)
    only(monkeypatch)
    with disposable(copy_of=restored[0]) as copy, connect(copy[1]) as conn:
        gate = conn.execute("SELECT to_regclass('public.obs_link_restore_checks') IS NOT NULL").fetchone()[0]

        def verified() -> bool:
            return gate and conn.execute("SELECT EXISTS (SELECT FROM public.obs_link_restore_checks "
                                         "WHERE home = public.obs_link_home())").fetchone()[0]

        def usable() -> int:
            return conn.execute(f"SELECT count(*) FROM public.obs_tokens WHERE {obs_links.USABLE}").fetchone()[0]

        assert usable() >= 1 and not verified()
        if gate:
            with failing(conn, "INSERT", "obs_link_restore_checks"):
                assert obs_links.main(arguments(copy)) == 2
            assert capsys.readouterr() == ("", "not completed: DiskFull; run it again\n") and usable() == 0 and not verified()
        assert obs_links.main(arguments(copy)) == 0 and usable() == 0 and verified() == gate
        assert json.loads(capsys.readouterr().out)["reveal_verified"] == gate


def test_the_rights_of_a_copy_differ_from_the_original_in_what_changed_since_and_in_nothing_else(restored, capsys):  # noqa: F811
    def read(made) -> list[str]:
        assert rights.main(arguments(made)) == 0
        return capsys.readouterr().out.splitlines()

    def differences(copy) -> list[str]:
        """The rows of the copy that the original has otherwise, without the line that names the database."""
        pairs = zip(read(restored), read(copy), strict=True)
        return [new for old, new in pairs if old != new and not new.startswith(' "database"')]

    with connect(restored[1]) as conn:
        p = people(conn)
        new_owner = one(conn, "INSERT INTO public.users (email, role) VALUES (%s, 'streamer')", f"n-{p['tag']}@links.invalid")
        key = one(conn, "INSERT INTO public.partner_api_keys (partner_slug, key_hash, key_prefix) VALUES ('p', %s, 'p')", token())
    with disposable(copy_of=restored[0]) as copy:
        assert differences(copy) == []
        since = ((p["admin"], f"UPDATE public.users SET is_active = false WHERE id = '{p['admin']}'"),
                 (p["creator"], f"UPDATE public.streamers SET user_id = '{new_owner}' WHERE id = '{p['creator']}'"),
                 (p["account"], f"UPDATE public.agency_accounts SET is_active = false WHERE id = '{p['account']}'"),
                 (key, f"UPDATE public.partner_api_keys SET revoked = true WHERE id = '{key}'"))
        with connect(restored[1]) as conn:  # what happened after the backup
            for _, sql in since:
                conn.execute(sql)
        found = differences(copy)
        assert len(found) == len(since) and all(sum(f'"id": "{row}"' in line for line in found) == 1 for row, _ in since)
        with connect(copy[1]) as conn:  # brought back in the restored database, one after the other
            for row, sql in since:
                conn.execute(sql)
                assert not any(f'"id": "{row}"' in line for line in differences(copy))
        assert differences(copy) == []


def test_a_copy_without_one_of_the_payment_guards_is_reported(restored):  # noqa: F811
    """app.payments.verify, read only, names a missing guard trigger and a missing function."""
    def missing(copy) -> set:
        with psycopg.connect(host=PG_HOST, port=target()[1], user=verify.READONLY_ROLE, dbname=copy[0], autocommit=True) as conn:
            report = verify.verify(conn, max_seconds=60)
        assert report["status"] != "refused", report
        return {f["detail"]["problem"] for f in report["findings"]
                if f["invariant"] == "I10" and f["detail"].get("problem", "").endswith("missing")}

    with disposable(copy_of=restored[0]) as copy:
        assert missing(copy) == set()
        with connect(copy[1]) as conn:
            conn.execute("DROP TRIGGER donations_credit_writer ON public.donations")
            assert missing(copy) == {"trigger_binding:missing"}
            conn.execute("DROP FUNCTION public.donations_credit_writer()")
        assert missing(copy) == {"missing", "trigger_binding:missing"}


def test_a_really_older_database_is_refused_or_says_what_it_does_not_have(monkeypatch, capsys):
    """0045: before the approval settings (0046) and before every agency table."""
    only(monkeypatch)
    with disposable("0045") as old, connect(old[1]) as conn:
        user = one(conn, "INSERT INTO public.users (email, role) VALUES ('old@links.invalid', 'streamer')")
        one(conn, f"INSERT INTO public.password_reset_tokens (user_id, token_hash, expires_at) VALUES (%s, %s, {IN})", user, token())
        one(conn, "INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, absolute_expires_at) "
                  f"VALUES (%s, %s, %s, {IN}, {IN})", user, token(), token())
        before = everything(conn)
        assert rights.main(arguments(old)) == 2 and sessions.main(arguments(old)) == 2
        out, err = capsys.readouterr()
        assert out == "" and "UndefinedColumn" in err and "no table public.agency_sessions" in err

        conn.execute("UPDATE public.alembic_version SET version_num = '0096'")  # a number that its tables do not bear out
        assert links.main(arguments(old)) == 2 and rights.main(arguments(old)) == 2
        assert sessions.main([*arguments(old), "--set-before-0063"]) == 2
        out, err = capsys.readouterr()
        assert out == "" and "refused: this database has migration 0096, but no table public.agencies, " in err
        conn.execute("UPDATE public.alembic_version SET version_num = '0045'")
        assert changed(before, everything(conn)) == set()

        assert links.main(arguments(old)) == 0
        assert json.loads(capsys.readouterr().out)["absent"] == {t: m for t, (m, *_) in links.LINKS.items() if m > "0045"}
        assert sessions.main([*arguments(old), "--set-before-0063"]) == 0
        assert changed(before, everything(conn)) == {"password_reset_tokens", "sessions"}


@pytest.mark.parametrize("module", [sessions, links, obs_links, rights])
def test_a_database_without_hyperchats_tables_is_refused(module, monkeypatch, capsys):
    only(monkeypatch)
    with disposable() as empty:
        assert module.main(arguments(empty)) == 2
        out, err = capsys.readouterr()
        assert out == "" and err.startswith("refused: ")
        with connect(empty[1]) as conn:
            assert everything(conn) == {}
