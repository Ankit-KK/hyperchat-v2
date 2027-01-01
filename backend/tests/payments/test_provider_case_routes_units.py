"""9159's routes without a database: a report that is not "reported" rolls back, so the passkey is not spent (the
function says not_authorized only after it has claimed the approval)."""

import asyncio
import re
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from app.payments import provider_cases
from app.stepup.grants import Grant

GRANT = Grant("1", "2", "3", provider_cases.REPORT_ACTION, "provider-case:disp_1", "0" * 64)


class FakeRepo:
    def __init__(self, result: str) -> None:
        self.answers, self.ended = [{"r": "ok"}, {"r": {"result": result}}], None

    @asynccontextmanager
    async def _conn(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        try:
            yield
        except BaseException:
            self.ended = "rolled back"
            raise
        self.ended = "committed"

    @asynccontextmanager
    async def cursor(self, **_):
        yield self

    async def execute(self, *_):
        pass

    async def fetchone(self):
        return self.answers.pop(0)


def send(repo):
    return asyncio.run(provider_cases.report(repo, GRANT, "disp_1", "dispute_won", "0" * 64, "r" * 20, "ref", "a" * 64,
                                             False))


@pytest.mark.parametrize("result", ["not_authorized", "case_changed", "step_up_required"])
def test_a_refused_report_rolls_back(result):
    repo = FakeRepo(result)
    with pytest.raises(provider_cases.Refused, match=result):
        send(repo)
    assert repo.ended == "rolled back"


def test_a_report_that_is_kept_commits():
    repo = FakeRepo("reported")
    assert send(repo)["result"] == "reported" and repo.ended == "committed"


def test_every_refusal_of_the_database_has_an_answer():
    sql = (Path(__file__).parents[3] / "database/migrations/versions/9159_second_person.py").read_text("utf-8")
    named = set(re.findall(r'_answer\("([a-z_]+)"\)', sql)) - {"reported", "answered", "found"}
    named |= {"own_report", "same_person", "no_person_entry"}
    assert named <= set(provider_cases.REFUSALS), named - set(provider_cases.REFUSALS)
