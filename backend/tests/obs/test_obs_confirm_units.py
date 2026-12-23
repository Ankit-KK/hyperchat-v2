"""Q-126 (app.obs.confirm), without a database: auth_time must prove a Google sign-in within 5 minutes, and a
confirmation counts only for its own user, session and creator."""

import pytest

from app.obs import confirm

NOW = 1_800_000_000


@pytest.mark.parametrize("auth_time,reason", [
    (None, "auth_time_missing"),
    ("1800000000", "auth_time_invalid"),
    (True, "auth_time_invalid"),
    (1.8e9, "auth_time_invalid"),
    (0, "auth_time_invalid"),
    (-5, "auth_time_invalid"),
    (NOW + 61, "auth_time_in_future"),
    (NOW - 301, "auth_time_stale"),
    (NOW - 86400, "auth_time_stale"),
])
def test_missing_invalid_future_or_stale_auth_time_refuses(auth_time, reason):
    assert confirm.auth_time_problem(auth_time, NOW) == reason


@pytest.mark.parametrize("auth_time", [NOW, NOW - 300, NOW + 60, NOW - 1])
def test_a_sign_in_within_five_minutes_passes(auth_time):
    assert confirm.auth_time_problem(auth_time, NOW) is None


def test_the_window_is_five_minutes_and_the_clock_allowance_sixty_seconds():
    assert (confirm.AUTH_TIME_MAX_AGE, confirm.CLOCK_SKEW, confirm.CONFIRM_SECONDS) == (300, 60, 300)
    assert confirm.CLAIMS == {"id_token": {"auth_time": {"essential": True}}}


def test_a_confirmation_is_for_one_user_session_and_creator_and_only_while_fresh():
    conf = confirm.new_confirmation("u1", "s1", "c1", "google-sub", NOW - 10)
    assert conf["j"] and conf["j"] != confirm.new_confirmation("u1", "s1", "c1", "google-sub", NOW)["j"]
    assert confirm.confirmation_problem(conf, "u1", "s1", "c1", NOW) is None
    assert confirm.confirmation_problem(None, "u1", "s1", "c1", NOW) == "google_confirmation_required"
    for other in (("u2", "s1", "c1"), ("u1", "s2", "c1"), ("u1", "s1", "c2")):
        assert confirm.confirmation_problem(conf, *other, NOW) == "confirmation_not_yours"
    assert confirm.confirmation_problem(conf, "u1", "s1", "c1", NOW + 291) == "auth_time_stale"  # 301 s after
    for broken in ({**conf, "j": ""}, {**conf, "g": None}, {k: v for k, v in conf.items() if k != "x"}):
        assert confirm.confirmation_problem(broken, "u1", "s1", "c1", NOW) == "confirmation_invalid"
    assert confirm.confirmation_problem({**conf, "t": "x"}, "u1", "s1", "c1", NOW) == "auth_time_invalid"
