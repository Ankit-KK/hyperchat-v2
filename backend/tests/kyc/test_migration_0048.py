"""Migration 0048 renders from 0045's own text with exactly its insertions (no database)."""
from importlib import util
from pathlib import Path

VERSIONS = Path(__file__).parents[3] / "database/migrations/versions"


def _module():
    spec = util.spec_from_file_location("m_0048", VERSIONS / "0048_kyc_revoked_account_declines.py")
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_revoked_account_reaches_the_recording_path_only_with_an_adverse_status():
    m = _module()
    before, hook = m.original(), m.function()
    assert hook.startswith(before[:before.index("AS $$")])  # same signature, definer, search_path
    assert "SET search_path = pg_catalog, public, pg_temp" in hook
    assert "0045: a revoked account's receipts are never recorded" not in hook
    # the signature is checked first, the refusal comes after the status is parsed and before anything is written
    assert hook.index("RETURN 'bad_signature'") < hook.index("v_status := CASE") < hook.index(
        "RETURN 'account_revoked'") < hook.index("INSERT INTO public.kyc_webhook_events")
    assert "v_status IS NULL OR v_status NOT IN ('Declined', 'Kyc Expired')" in hook
    clamp = hook.index("            IF v_at > clock_timestamp() + interval '5 minutes' THEN")  # top level: every account, not only revoked
    assert hook.index("RETURN 'account_revoked'") < clamp < hook.index("INSERT INTO public.kyc_webhook_events")
    assert "                IF v_at > clock_timestamp()" not in hook  # not nested in the revoked branch
    assert m.SKEW == "5 minutes"  # = the 300 s the signed timestamps may be off: near-now events keep their order
    assert m.revision == "0048" and m.down_revision == "0047"
