"""Legal acceptance L-C (owner launch requirement 2026-12-08): the donor's explicit confirmation of the current Viewer
Interaction Terms, recorded with the donation intent for Razorpay and Stripe alike.

Revision ID: 0092
Revises: 0091

  * donation_intents gains viewer_terms_document_id (a foreign key to the 0091 registry row), viewer_terms_version,
    viewer_terms_sha256 and viewer_terms_accepted_at: all set or all NULL.
  * The trigger donation_intents_viewer_terms_guard (BEFORE INSERT OR UPDATE) is the rule:
      - a new intent that names a version and hash must name exactly the current effective viewer_terms version
        (SQLSTATE HCL03 otherwise); the trigger then writes the registry row's id and the server's time itself, so the
        client never chooses either;
      - a new intent without one is refused (HCL02) only while the operator switch is on; while it is off (the default)
        such an intent is created as before, with no record;
      - the four columns never change afterwards (no runtime role may UPDATE the table at all; this also holds for the
        owner's definers, such as donation_intents_purge_ip).
    Only a NEW intent is checked: a payment already started, and every later attempt of an intent (migration 0076:
    the same intent, a new donations row), keeps the intent's record, or its absence, as it was. Nothing here reads or
    changes a donation, a webhook, accounting, the ledger or a payout. No existing function is re-created.
  * legal_viewer_terms_switch: the operator switch, one append-only row per change (the newest row is the state; no row
    = off). Written only by legal_set_viewer_terms_required(on, operator, approval_reference) as the owner; it refuses to
    switch on while no viewer_terms version is effective. The API reads it (hyperchat_app SELECT). Production checkout
    also requires it on (app.launch_gate), so a launch cannot open donations without the confirmation; DEV and every
    other environment keep donating unchanged until the operator switches it on.

Nothing is backfilled: no existing intent gets a record. PAY-15 registers the trigger on donation_intents (a 0076
relation) in HEAD_DELTAS. Downgrade refuses while any intent holds a record or any switch change exists.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0092"
down_revision = "0091"
branch_labels = None
depends_on = None

RUNTIME = "hyperchat_app, hyperchat_worker"


def _load(name: str) -> types.ModuleType:
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0092", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# every application role (the verifier derives the ACL from the whole list), as 0091
EVERYONE = ", ".join((*_load("0088_stripe_monitor_recovery_reconciler.py").RUNTIME, "PUBLIC"))
GUARD = "public.donation_intents_viewer_terms_guard()"
SETTER = "public.legal_set_viewer_terms_required(boolean, text, text)"
COLUMNS = ("viewer_terms_document_id", "viewer_terms_version", "viewer_terms_sha256", "viewer_terms_accepted_at")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.legal_viewer_terms_switch (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            required boolean NOT NULL,
            changed_by text NOT NULL CHECK (char_length(btrim(changed_by)) BETWEEN 1 AND 100),
            approval_reference text NOT NULL CHECK (char_length(btrim(approval_reference)) BETWEEN 1 AND 200),
            changed_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE TRIGGER legal_viewer_terms_switch_append_only BEFORE UPDATE OR DELETE "
               "ON public.legal_viewer_terms_switch FOR EACH ROW EXECUTE FUNCTION public.legal_append_only()")
    op.execute("CREATE TRIGGER legal_viewer_terms_switch_append_only_truncate BEFORE TRUNCATE "
               "ON public.legal_viewer_terms_switch FOR EACH STATEMENT EXECUTE FUNCTION public.legal_append_only()")
    op.execute(f"""
        CREATE FUNCTION {SETTER.replace("(boolean, text, text)", "(p_on boolean, p_operator text, p_reference text)")}
        RETURNS boolean LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF p_on AND NOT EXISTS (SELECT 1 FROM public.legal_documents d
                                    WHERE d.document_key = 'viewer_terms' AND d.effective_at <= now()) THEN
                RAISE EXCEPTION 'no Viewer Interaction Terms version is effective: publish one first'
                    USING ERRCODE = 'check_violation';
            END IF;
            INSERT INTO public.legal_viewer_terms_switch (required, changed_by, approval_reference)
            VALUES (p_on, p_operator, p_reference);
            RETURN p_on;
        END $$
    """)

    op.execute("""
        ALTER TABLE public.donation_intents
            ADD COLUMN viewer_terms_document_id bigint REFERENCES public.legal_documents(id) ON DELETE RESTRICT,
            ADD COLUMN viewer_terms_version text,
            ADD COLUMN viewer_terms_sha256 text,
            ADD COLUMN viewer_terms_accepted_at timestamptz,
            ADD CONSTRAINT donation_intents_viewer_terms_complete CHECK (
                num_nulls(viewer_terms_document_id, viewer_terms_version, viewer_terms_sha256,
                          viewer_terms_accepted_at) IN (0, 4))
    """)
    op.execute(f"""
        CREATE FUNCTION {GUARD} RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        DECLARE doc record; required boolean;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF (NEW.viewer_terms_document_id, NEW.viewer_terms_version, NEW.viewer_terms_sha256,
                    NEW.viewer_terms_accepted_at) IS DISTINCT FROM (OLD.viewer_terms_document_id,
                    OLD.viewer_terms_version, OLD.viewer_terms_sha256, OLD.viewer_terms_accepted_at) THEN
                    RAISE EXCEPTION 'a donation intent''s Viewer Interaction Terms record never changes'
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.viewer_terms_version IS NULL AND NEW.viewer_terms_sha256 IS NULL THEN
                required := COALESCE((SELECT s.required FROM public.legal_viewer_terms_switch s
                                      ORDER BY s.id DESC LIMIT 1), false);
                IF required THEN
                    RAISE EXCEPTION 'the donor must confirm the current Viewer Interaction Terms'
                        USING ERRCODE = 'HCL02';
                END IF;
                NEW.viewer_terms_document_id := NULL;
                NEW.viewer_terms_accepted_at := NULL;
                RETURN NEW;
            END IF;
            SELECT d.id, d.version, d.sha256 INTO doc FROM public.legal_documents d
            WHERE d.document_key = 'viewer_terms' AND d.effective_at <= now()
            ORDER BY d.effective_at DESC LIMIT 1;
            IF NOT FOUND OR NEW.viewer_terms_version IS DISTINCT FROM doc.version
               OR NEW.viewer_terms_sha256 IS DISTINCT FROM doc.sha256 THEN
                RAISE EXCEPTION 'not the current Viewer Interaction Terms version' USING ERRCODE = 'HCL03';
            END IF;
            NEW.viewer_terms_document_id := doc.id;  -- the registry row and the server's time, never the client's
            NEW.viewer_terms_accepted_at := now();
            RETURN NEW;
        END $$
    """)
    op.execute("CREATE TRIGGER donation_intents_viewer_terms_guard BEFORE INSERT OR UPDATE ON public.donation_intents "
               f"FOR EACH ROW EXECUTE FUNCTION {GUARD}")

    op.execute(f"REVOKE ALL ON public.legal_viewer_terms_switch FROM {RUNTIME}")  # 0007's defaults
    op.execute("GRANT SELECT ON public.legal_viewer_terms_switch TO hyperchat_app")
    op.execute(f"REVOKE ALL ON FUNCTION {GUARD}, {SETTER} FROM {EVERYONE}")


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.donation_intents WHERE viewer_terms_document_id IS NOT NULL)
               OR EXISTS (SELECT 1 FROM public.legal_viewer_terms_switch) THEN
                RAISE EXCEPTION 'downgrade of 0092 stopped: a donor''s Viewer Interaction Terms record or a switch '
                                'change exists (nothing was changed); the operational rollback is the previous release';
            END IF;
        END $$
    """)
    op.execute("DROP TRIGGER donation_intents_viewer_terms_guard ON public.donation_intents")
    op.execute(f"DROP FUNCTION {GUARD}, {SETTER}")
    op.execute("ALTER TABLE public.donation_intents DROP CONSTRAINT donation_intents_viewer_terms_complete, "
               + ", ".join(f"DROP COLUMN {c}" for c in COLUMNS))
    op.execute("DROP TABLE public.legal_viewer_terms_switch")
