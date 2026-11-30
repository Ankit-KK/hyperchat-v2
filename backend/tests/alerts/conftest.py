import pytest

from tests.integration import fixture_db


@pytest.fixture
def alerts_clean(env, strict_scratch_db):
    """An empty system_alerts table before and after the test (alert rows carry no synthetic marker and the delivery
    loop takes the oldest undelivered row, so a test starts from none). Scratch database only, never hyperchat_dev."""
    with fixture_db() as conn:  # migration 0054: no runtime role writes system_alerts
        conn.execute("DELETE FROM public.system_alerts")
    yield
    with fixture_db() as conn:  # migration 0054: no runtime role writes system_alerts
        conn.execute("DELETE FROM public.system_alerts")
