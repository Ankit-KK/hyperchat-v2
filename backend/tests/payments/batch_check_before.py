"""TEST-ONLY. Migration 0150 calculates each creator of a batch once and takes three answers from it. Here is the check as it
would be with a calculation for every answer. tests/payments/conftest.py runs the tests in COMPARED a second time with both
in place: every call asks both, and an answer that differs is an error."""

from contextlib import contextmanager

from tests.integration import fixture_db

CHECK = "public.ledger_payout_batch_problem"
CALLS = "public.test_batch_checks"
SHORT = """\
        ELSIF EXISTS (
                SELECT 1 FROM public.ledger_payout_batch_lines l
                LEFT JOIN LATERAL public.ledger_payout_shares(l.streamer_id, now(), l.instruction_id, NULL) s ON true
                WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL
                GROUP BY l.instruction_id, l.amount_inr_paise
                HAVING COALESCE(max(s.o_free - s.o_by_rates - s.o_by_amount), 0) < l.amount_inr_paise) THEN
"""
GONE = """CASE WHEN EXISTS (
            SELECT 1 FROM public.ledger_payout_batch_lines l
            JOIN public.ledger_payout_instructions p ON p.id = l.instruction_id
            WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL
              AND (NOT p.donations_recorded
                   OR EXISTS (SELECT i.donation_id FROM public.ledger_payout_instruction_donations i WHERE i.instruction_id = p.id
                              EXCEPT
                              SELECT d.o_donation_id FROM public.ledger_payout_donations(l.streamer_id, now()) d
                              WHERE d.o_due AND NOT d.o_held))) THEN 'balance_changed' END"""
SMALLER = """CASE WHEN EXISTS (SELECT 1 FROM public.ledger_payout_batch_lines l
                              WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL
                                AND (SELECT COALESCE(max(s.o_by_amount), 0)
                                     FROM public.ledger_payout_shares(l.streamer_id, now(), NULL, NULL) s)
                                  < (SELECT COALESCE(max(s.o_by_amount), 0)
                                     FROM public.ledger_payout_shares(l.streamer_id, now(), l.instruction_id, NULL) s))
                 THEN 'reserve_smaller' END"""
START, END = "        END IF;\n        -- evaluated now, without", "        IF v_short THEN\n"

# every test that asks the check and does not itself read or change its text
COMPARED = {
    "test_creator_debt_courses_db": ("test_a_payout_has_the_time_after_everything_it_has_read",),
    "test_creator_debt_records_db": (
        "test_a_batch_whose_payment_would_shrink_the_fixed_amount_is_refused",
        "test_a_batch_with_a_voided_line_is_not_handed_out_again_and_says_that_it_is_stopped",
        "test_a_loss_after_a_step_refuses_the_next_one",
        "test_a_payout_for_a_past_period_is_not_approved_for_more_than_is_payable_today"),
    "test_creator_reserves_db": (
        "test_a_payout_action_waits_for_a_step_and_then_refuses",
        "test_a_step_after_the_batch_refuses_every_later_action_even_with_the_old_value_back",
        "test_a_step_waits_for_a_payout_action_and_then_names_the_exported_batch",
        "test_an_exported_batch_stays_as_it_is_and_is_named_to_the_owner",
        "test_every_payout_action_says_that_the_confirmation_is_missing",
        "test_the_confirmation_names_the_exports_and_the_voided_exported_lines"),
    "test_ledger_fx_shares_db": ("test_every_payout_stage_refuses_while_a_foreign_donation_is_not_reconciled",),
    "test_ledger_held_funds_db": (
        "test_a_batch_without_a_record_of_its_donations_is_refused",
        "test_a_dispute_a_hold_and_a_refund_that_other_earnings_cover",
        "test_a_rejection_and_an_export_exclude_each_other",
        "test_a_rejection_before_the_export_counts_as_unpaid_and_after_it_moves_nothing",
        "test_every_payout_stores_what_it_settled_and_only_that_record_makes_a_donation_paid",
        "test_no_payout_stage_passes_after_a_rejection",
        "test_one_rejected_donation_of_several_refuses_the_batch",
        "test_other_earnings_never_cover_a_rejected_donation",
        "test_without_a_rejection_other_earnings_change_nothing_and_no_payout_row_is_ever_edited"),
    "test_payout_batches_db": (
        "test_a_batch_whose_every_line_is_excluded_has_nothing_to_pay",
        "test_a_closed_gate_or_a_w4_block_refuses_every_step_and_writes_nothing",
        "test_a_manifested_batch_can_be_rejected_but_an_exported_one_cannot",
        "test_a_manifested_batch_expires_a_window_after_its_manifest_not_after_its_build",
        "test_a_refund_after_the_build_refuses_approval",
        "test_a_w4_block_refuses_approval_manifest_and_first_export",
        "test_an_inactive_owner_account_approves_nothing",
        "test_only_the_recorded_owner_approves_and_the_manifest_is_recorded",
        "test_rejection_voids_the_batch_and_a_changed_account_refuses_approval",
        "test_the_batch_check_has_one_overload_and_answers_per_purpose",
        "test_the_definers_refuse_without_a_grant_whatever_the_caller",
        "test_the_export_is_checksummed_chained_and_re_delivered_as_the_identical_bytes",
        "test_the_export_needs_a_manifest_and_the_recorded_owner",
        "test_the_export_repeats_the_live_recheck_and_refuses_an_owner_who_is_gone",
        "test_the_list_and_the_detail_answer_one_closed_as_for_a_manifested_batch",
        "test_the_manifest_needs_the_approval_of_the_owner_recorded_now"),
    "test_payout_fence_db": (
        "test_c1_the_build_excludes_a_blocked_creator_voids_once_and_never_manifests_it",
        "test_c4_a_block_written_while_the_close_holds_the_lock_waits_and_approval_then_refuses",
        "test_t1_writer_first_the_action_waits_and_then_refuses",
        "test_t2_action_first_the_writer_waits_and_every_later_step_refuses",
        "test_t3_a_gate_closing_fact_committed_during_an_export_is_not_missed"),
    "test_payout_safeguards_db": ("test_no_file_leaves_with_an_approver_recorded_before_the_lock",)}


def separate(text: str) -> str:
    """The check with a calculation for every answer, from the installed text."""
    assert text.count(START) == text.count(END) == 1
    text = text[:text.index(START)] + SHORT + text[text.index(END) + len(END):]
    for new, old in (("CASE WHEN v_gone THEN 'balance_changed' END", GONE),
                     ("CASE WHEN v_smaller THEN 'reserve_smaller' END", SMALLER)):
        assert text.count(new) == 1, new
        text = text.replace(new, old)
    return text


@contextmanager
def both_checks():
    """TEST-ONLY: every call of the check asks both, in the caller's own statement; the installed text is put back."""
    named = (f"{CHECK}(bigint, text)",)
    with fixture_db() as conn:
        original, = conn.execute("SELECT pg_get_functiondef(%s::regprocedure)", named).fetchone()
    assert original.count(f"{CHECK}(") == 1
    try:
        with fixture_db() as conn, conn.transaction():
            conn.execute(f"CREATE SEQUENCE {CALLS}")
            conn.execute(original.replace(f"{CHECK}(", "public.test_batch_check_once("))
            conn.execute(separate(original).replace(f"{CHECK}(", "public.test_batch_check_separate("))
            conn.execute(f"""
                CREATE OR REPLACE FUNCTION {CHECK}(p_batch bigint, p_for text) RETURNS text
                LANGUAGE plpgsql STABLE SET search_path = pg_catalog, pg_temp AS $$
                DECLARE v_once text; v_separate text;
                BEGIN
                    PERFORM nextval('{CALLS}');
                    v_once := public.test_batch_check_once(p_batch, p_for);
                    v_separate := public.test_batch_check_separate(p_batch, p_for);
                    IF v_once IS DISTINCT FROM v_separate THEN
                        RAISE EXCEPTION 'TEST-ONLY: the two checks differ: % and %', v_once, v_separate;
                    END IF;
                    RETURN v_once;
                END $$""")
        yield
        with fixture_db() as conn:
            assert conn.execute(f"SELECT is_called FROM {CALLS}").fetchone()[0], "this test never asked the check"
    finally:
        with fixture_db() as conn, conn.transaction():
            conn.execute(original)
            conn.execute("DROP FUNCTION IF EXISTS public.test_batch_check_once(bigint, text), "
                         "public.test_batch_check_separate(bigint, text)")
            conn.execute(f"DROP SEQUENCE IF EXISTS {CALLS}")
            assert conn.execute("SELECT pg_get_functiondef(%s::regprocedure)", named).fetchone()[0] == original
