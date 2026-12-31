"""Fixtures of the payment tests."""

from tests.agency.test_agency_classification_db import passkeys  # noqa: F401 (here: its module imports this layer's)
"""The tests that ask the batch check run twice: as installed, and with both ways to calculate it (batch_check_before.py)."""

import pytest

from tests.payments.batch_check_before import COMPARED, both_checks


def pytest_generate_tests(metafunc):
    if metafunc.function.__name__ in COMPARED.get(metafunc.module.__name__.rsplit(".", 1)[-1], ()):
        metafunc.fixturenames.append("batch_check")
        metafunc.parametrize("batch_check", ["as installed", "both checks"], indirect=True)


@pytest.fixture
def batch_check(request):
    if request.param == "as installed":
        yield
        return
    with both_checks():
        yield
