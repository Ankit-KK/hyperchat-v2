"""Named to run last in this folder, after every test that uses tests.payments.receipt_standin or safeguard_standin: the
database has the migration's own text of the verified-receipt rule and of the two lists of safeguards again."""

from tests.integration import fixture_db, requires_db
from tests.payments import safeguard_standin
from tests.payments.receipt_standin import FUNCTION, MARK, installed, pinned

pytestmark = requires_db


def test_the_verified_receipt_rule_has_its_pinned_text_after_the_suite():
    assert installed() == pinned()
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM pg_proc WHERE prosrc LIKE %s", (f"%{MARK}%",)).fetchone() == (0,)
        assert conn.execute(f"SELECT public.{FUNCTION}(1)").fetchone() == (False,)


def test_the_lists_of_safeguards_have_their_pinned_text_after_the_suite():
    for fn in (safeguard_standin.PAYOUT, safeguard_standin.AGENCY):
        assert safeguard_standin.installed(fn) == safeguard_standin.pinned(fn)
