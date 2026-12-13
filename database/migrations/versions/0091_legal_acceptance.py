"""Legal acceptance L-A (owner launch requirement 2026-12-08; coordinator design rules 1-10): the append-only registry of
published legal documents, the append-only acceptance records, and the activation rule for new creators.

Revision ID: 0091
Revises: 0090

  * public.legal_document_kinds: one row per kind of document (the four rows below, written here: they are kinds, not
    documents): its file in hyperchat-frontend (src/data/legal/<file_name>), its audience and the action it needs:
    'accepted' (terms) or 'acknowledged' (a notice: Privacy Policy, Refund Policy; never consent).
  * public.legal_documents: one row per published version, added only by the operator command
    (python -m app.legal publish, as hyperchat_owner, through legal_document_publish). Version, the SHA-256 of the exact
    file bytes, the website page, the website commit, published / effective times, and whether this version needs a new
    acceptance. The insert guard keeps history in order: an effective time after every earlier one of the kind, and the
    first version of a kind needs acceptance. UNIQUE (kind, version) only: a later version may repeat an earlier text.
  * public.legal_acceptances: one row per (account, document version): the account, the document, its key, version and
    hash as the registry holds them (a composite foreign key: never a client's copy), the action, the session that
    recorded it (an audit id, no foreign key: it outlives the session), the user agent and the server's time. Written only
    by legal_record. The account's foreign key is ON DELETE RESTRICT (as KYC evidence, 0022 / 0041): an account with
    records cannot be deleted.
  * Every row of the three tables is append-only for every role (UPDATE, DELETE and TRUNCATE are refused by trigger;
    only the owner can disable one, as test cleanup does). The runtime roles may only read them.
  * public.legal_status(user, audience): one row per kind of the audience: the current version (the newest one already
    effective; a future version counts only once effective) and whether the account holds a valid record: a record,
    with the kind's action, of the newest effective version that needs acceptance or of any later effective version. A
    kind with no effective version is never satisfied (fail closed per document). A correction (needs no acceptance)
    keeps earlier records valid.
  * public.legal_record(user, session, key, version, sha256, action, user agent): DEFINER, EXECUTE for hyperchat_app
    only. Refuses unless the session is a live session of that active account, the action is the kind's, and version and
    hash are exactly the current version's. Idempotent. Returns 'ok', 'already' or the refusal code.
  * public.legal_activation_block(streamer) and the trigger streamers_legal_activation: a creator leaves 'pending' for
    'active' (its first activation; suspend needs 'active', reactivate needs 'suspended') only when its owner holds every
    creator record; an ownerless creator is refused. It fires for the admin path (kyc_change_creator_status) and the
    automatic path (onboarding_auto_activate) alike, with SQLSTATE HCL01. Inserts, reactivations and active creators
    are untouched. onboarding_activation_block (0042) is re-rendered with one added clause, last, so the checklist and the
    worker see 'legal_acceptance_required' before they try.
  * public.terms_acceptances (legacy history, imported by the cutover as hyperchat_owner): kept unchanged as data; it
    never counts as acceptance of a registry version. The runtime roles lose INSERT, UPDATE and DELETE (the previous
    release's accept route fails once this is applied) and its user foreign key becomes RESTRICT instead of CASCADE.

Nothing here inserts a document or an acceptance. No payment object changes: PAY-15 registers this head as
no_payment_delta. Downgrade refuses while any document or acceptance exists.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0091"
down_revision = "0090"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
RUNTIME = "hyperchat_app, hyperchat_worker"  # the two roles 0007's default privileges give DML
TABLES = ("legal_document_kinds", "legal_documents", "legal_acceptances")
APP_FUNCTIONS = ("public.legal_status(uuid, text)", "public.legal_record(uuid, uuid, text, text, text, text, text)",
                 "public.legal_activation_block(uuid)")
OWNER_FUNCTIONS = ("public.legal_document_publish(text, text, text, text, text, timestamptz, timestamptz, boolean, "
                   "text)",)
INTERNAL_FUNCTIONS = ("public.legal_append_only()", "public.legal_documents_guard()",
                      "public.streamers_legal_activation()")
KINDS = (  # (key, website file, audience, action)
    ("creator_terms", "terms-and-conditions.json", "creator", "accepted"),
    ("privacy_policy", "privacy-policy.json", "creator", "acknowledged"),
    ("refund_policy", "cancellation-refunds.json", "creator", "acknowledged"),
    ("viewer_terms", "viewer-terms.json", "viewer", "accepted"),
)
LEGAL_CLAUSE = ("                WHEN public.legal_activation_block(s.id) IS NOT NULL "
                "THEN public.legal_activation_block(s.id)\n")
_BLOCK_ANCHOR = "                WHEN NOT {READY} THEN 'background_missing'\n"


def _load(name: str) -> types.ModuleType:
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0091", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# every LOGIN runtime role at this head, from the chain (0087 added the ledger poster)
EVERYONE = ", ".join((*_load("0088_stripe_monitor_recovery_reconciler.py").RUNTIME, "PUBLIC"))


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.legal_document_kinds (
            document_key text PRIMARY KEY CHECK (document_key ~ '^[a-z][a-z_]{1,39}$'),
            file_name text NOT NULL UNIQUE CHECK (file_name ~ '^[a-z0-9][a-z0-9-]{0,79}\\.json$'),
            audience text NOT NULL CHECK (audience IN ('creator', 'viewer', 'partner')),
            action text NOT NULL CHECK (action IN ('accepted', 'acknowledged'))
        )
    """)
    op.execute("INSERT INTO public.legal_document_kinds (document_key, file_name, audience, action) VALUES "
               + ", ".join("('%s', '%s', '%s', '%s')" % k for k in KINDS))
    op.execute("""
        CREATE TABLE public.legal_documents (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            document_key text NOT NULL REFERENCES public.legal_document_kinds(document_key) ON DELETE RESTRICT,
            version text NOT NULL CHECK (version ~ '^[0-9A-Za-z][0-9A-Za-z._-]{0,39}$'),
            sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            public_path text NOT NULL CHECK (public_path ~ '^/[a-z0-9][a-z0-9/-]{0,119}$'),
            website_commit text NOT NULL CHECK (website_commit ~ '^[0-9a-f]{40}$'),
            published_at timestamptz NOT NULL,
            effective_at timestamptz NOT NULL CHECK (effective_at >= published_at),
            requires_acceptance boolean NOT NULL,
            recorded_by text NOT NULL CHECK (char_length(btrim(recorded_by)) BETWEEN 1 AND 100),
            recorded_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (document_key, version),
            UNIQUE (id, document_key, version, sha256)  -- the records' composite foreign key
        )
    """)
    op.execute("CREATE INDEX legal_documents_key_effective_idx ON public.legal_documents (document_key, effective_at)")
    op.execute("""
        CREATE TABLE public.legal_acceptances (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
            document_id bigint NOT NULL,
            document_key text NOT NULL,
            version text NOT NULL,
            sha256 text NOT NULL,
            action text NOT NULL CHECK (action IN ('accepted', 'acknowledged')),
            session_id uuid NOT NULL,          -- audit id, no foreign key: the record outlives the session
            user_agent text CHECK (char_length(user_agent) <= 512),
            recorded_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (user_id, document_id),
            FOREIGN KEY (document_id, document_key, version, sha256)
                REFERENCES public.legal_documents (id, document_key, version, sha256) ON DELETE RESTRICT
        )
    """)

    # ── append-only, and the registry's order ────────────────────────────────────────────────────────────────
    op.execute("""
        CREATE FUNCTION public.legal_append_only() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog AS $$
        BEGIN
            RAISE EXCEPTION 'public.% is append-only (%): legal records are never changed or removed',
                TG_TABLE_NAME, TG_OP USING ERRCODE = 'insufficient_privilege';
        END $$
    """)
    for table in TABLES:
        op.execute(f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON public.{table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.legal_append_only()")
        op.execute(f"CREATE TRIGGER {table}_append_only_truncate BEFORE TRUNCATE ON public.{table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.legal_append_only()")
    op.execute("""
        CREATE FUNCTION public.legal_documents_guard() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog, public, pg_temp AS $$
        DECLARE newest timestamptz;
        BEGIN
            PERFORM 1 FROM public.legal_document_kinds WHERE document_key = NEW.document_key FOR UPDATE;  -- one at a time
            SELECT max(effective_at) INTO newest FROM public.legal_documents WHERE document_key = NEW.document_key;
            IF newest IS NULL AND NOT NEW.requires_acceptance THEN
                RAISE EXCEPTION 'the first version of % must require acceptance', NEW.document_key
                    USING ERRCODE = 'check_violation';
            END IF;
            IF NEW.effective_at <= newest THEN
                RAISE EXCEPTION 'a new version of % must take effect after % (history is never reordered)',
                    NEW.document_key, newest USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("CREATE TRIGGER legal_documents_guard BEFORE INSERT ON public.legal_documents "
               "FOR EACH ROW EXECUTE FUNCTION public.legal_documents_guard()")

    # ── readers and writers ──────────────────────────────────────────────────────────────────────────────────
    op.execute(f"""
        CREATE FUNCTION public.legal_status(p_user uuid, p_audience text)
        RETURNS TABLE (document_key text, action text, version text, sha256 text, public_path text,
                       published_at timestamptz, effective_at timestamptz, satisfied boolean)
        LANGUAGE sql STABLE {DEFINER} AS $$
            SELECT k.document_key, k.action, cur.version, cur.sha256, cur.public_path, cur.published_at,
                   cur.effective_at,
                   cur.id IS NOT NULL AND EXISTS (
                       SELECT 1 FROM public.legal_acceptances a JOIN public.legal_documents d ON d.id = a.document_id
                       WHERE a.user_id = p_user AND d.document_key = k.document_key AND a.action = k.action
                         AND d.effective_at <= now()
                         AND d.effective_at >= (SELECT max(b.effective_at) FROM public.legal_documents b
                                                WHERE b.document_key = k.document_key AND b.requires_acceptance
                                                  AND b.effective_at <= now()))
            FROM public.legal_document_kinds k
            LEFT JOIN LATERAL (SELECT d.* FROM public.legal_documents d
                               WHERE d.document_key = k.document_key AND d.effective_at <= now()
                               ORDER BY d.effective_at DESC LIMIT 1) cur ON true
            WHERE k.audience = p_audience
            ORDER BY k.document_key
        $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.legal_record(p_user uuid, p_session uuid, p_key text, p_version text, p_sha256 text,
                                            p_action text, p_user_agent text) RETURNS text
        LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE k public.legal_document_kinds%ROWTYPE; d public.legal_documents%ROWTYPE;
        BEGIN
            SELECT * INTO k FROM public.legal_document_kinds WHERE document_key = p_key;
            IF NOT FOUND THEN
                RETURN 'unknown_document';
            END IF;
            IF p_action IS DISTINCT FROM k.action THEN
                RETURN 'wrong_action';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM public.sessions s JOIN public.users u ON u.id = s.user_id
                           WHERE s.id = p_session AND s.user_id = p_user AND u.is_active AND s.revoked_at IS NULL
                             AND s.idle_expires_at > now() AND s.absolute_expires_at > now()) THEN
                RETURN 'no_session';  -- only a signed-in account records for itself
            END IF;
            SELECT * INTO d FROM public.legal_documents WHERE document_key = p_key AND effective_at <= now()
            ORDER BY effective_at DESC LIMIT 1;
            IF NOT FOUND THEN
                RETURN 'not_published';
            END IF;
            IF p_version IS DISTINCT FROM d.version OR p_sha256 IS DISTINCT FROM d.sha256 THEN
                RETURN 'version_mismatch';
            END IF;
            INSERT INTO public.legal_acceptances (user_id, document_id, document_key, version, sha256, action,
                                                  session_id, user_agent)
            VALUES (p_user, d.id, d.document_key, d.version, d.sha256, k.action, p_session, left(p_user_agent, 512))
            ON CONFLICT (user_id, document_id) DO NOTHING;
            RETURN CASE WHEN FOUND THEN 'ok' ELSE 'already' END;
        END $$
    """)
    op.execute("""
        CREATE FUNCTION public.legal_document_publish(p_key text, p_version text, p_sha256 text, p_public_path text,
                                                      p_commit text, p_published_at timestamptz,
                                                      p_effective_at timestamptz, p_requires_acceptance boolean,
                                                      p_operator text) RETURNS bigint
        LANGUAGE sql SET search_path = pg_catalog, public, pg_temp AS $$
            INSERT INTO public.legal_documents (document_key, version, sha256, public_path, website_commit, published_at,
                                                effective_at, requires_acceptance, recorded_by)
            VALUES (p_key, p_version, p_sha256, p_public_path, p_commit, p_published_at, p_effective_at,
                    p_requires_acceptance, p_operator)
            RETURNING id
        $$
    """)

    # ── the activation rule (first activation only) ──────────────────────────────────────────────────────────
    op.execute(f"""
        CREATE FUNCTION public.legal_activation_block(p_streamer_id uuid) RETURNS text
        LANGUAGE sql STABLE {DEFINER} AS $$
            SELECT CASE
                WHEN s.id IS NULL THEN 'not_found'
                WHEN s.user_id IS NULL THEN 'no_owner'
                WHEN NOT EXISTS (SELECT 1 FROM public.legal_status(s.user_id, 'creator'))
                     OR EXISTS (SELECT 1 FROM public.legal_status(s.user_id, 'creator') x WHERE NOT x.satisfied)
                    THEN 'legal_acceptance_required'
            END
            FROM (SELECT 1) AS one LEFT JOIN public.streamers s ON s.id = p_streamer_id
        $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.streamers_legal_activation() RETURNS trigger
        LANGUAGE plpgsql {DEFINER} AS $$
        BEGIN
            IF NEW.user_id IS NULL
               OR NOT EXISTS (SELECT 1 FROM public.legal_status(NEW.user_id, 'creator'))
               OR EXISTS (SELECT 1 FROM public.legal_status(NEW.user_id, 'creator') x WHERE NOT x.satisfied) THEN
                RAISE EXCEPTION 'a new creator is activated only after its owner accepted the current legal documents'
                    USING ERRCODE = 'HCL01';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("CREATE TRIGGER streamers_legal_activation BEFORE UPDATE OF status ON public.streamers FOR EACH ROW "
               "WHEN (OLD.status = 'pending' AND NEW.status = 'active') "
               "EXECUTE FUNCTION public.streamers_legal_activation()")
    op.execute(activation_block(with_legal=True))  # CREATE OR REPLACE keeps 0042's grants

    # ── privileges ───────────────────────────────────────────────────────────────────────────────────────────
    op.execute(f"REVOKE ALL ON {', '.join('public.' + t for t in TABLES)} FROM {RUNTIME}")  # 0007's defaults
    op.execute(f"GRANT SELECT ON {', '.join('public.' + t for t in TABLES)} TO hyperchat_app")
    functions = APP_FUNCTIONS + OWNER_FUNCTIONS + INTERNAL_FUNCTIONS
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(functions)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")

    # ── the legacy history: kept, read-only for the runtime roles, never deleted with an account ─────────────
    op.execute(f"REVOKE INSERT, UPDATE, DELETE ON public.terms_acceptances FROM {RUNTIME}")
    op.execute("ALTER TABLE public.terms_acceptances DROP CONSTRAINT terms_acceptances_user_id_fkey, "
               "ADD CONSTRAINT terms_acceptances_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) "
               "ON DELETE RESTRICT")


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.legal_documents) OR EXISTS (SELECT 1 FROM public.legal_acceptances) THEN
                RAISE EXCEPTION 'downgrade of 0091 stopped: legal documents or acceptance records exist (nothing was '
                                'changed); records are never dropped, the operational rollback is the previous release';
            END IF;
        END $$
    """)
    op.execute("ALTER TABLE public.terms_acceptances DROP CONSTRAINT terms_acceptances_user_id_fkey, "
               "ADD CONSTRAINT terms_acceptances_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) "
               "ON DELETE CASCADE")
    op.execute(f"GRANT INSERT, UPDATE, DELETE ON public.terms_acceptances TO {RUNTIME}")
    op.execute(activation_block(with_legal=False))
    op.execute("DROP TRIGGER streamers_legal_activation ON public.streamers")
    op.execute("DROP TABLE public.legal_acceptances, public.legal_documents, public.legal_document_kinds")
    op.execute(f"DROP FUNCTION {', '.join(APP_FUNCTIONS + OWNER_FUNCTIONS + INTERNAL_FUNCTIONS)}")


# ── onboarding_activation_block, rendered from 0042's text ───────────────────────────────────────────────────
def _render_0042() -> tuple[list[str], types.ModuleType]:
    """0042's upgrade() statements, rendered without a database (as 0042 renders 0027)."""
    path = pathlib.Path(__file__).with_name("0042_onboarding_auto_activation.py")
    spec = importlib.util.spec_from_file_location("_hyperchat_0042_for_0091", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    statements: list[str] = []
    module.op = types.SimpleNamespace(execute=statements.append)
    module.upgrade()
    return statements, module


def activation_block(with_legal: bool) -> str:
    statements, module = _render_0042()
    (sql,) = [s for s in statements if "CREATE FUNCTION public.onboarding_activation_block(" in s]
    sql = sql.replace("CREATE FUNCTION public.onboarding_activation_block(",
                      "CREATE OR REPLACE FUNCTION public.onboarding_activation_block(", 1)
    if not with_legal:
        return sql
    anchor = _BLOCK_ANCHOR.format(READY=module.READY.format(kind="background", column="background_url"))
    assert sql.count(anchor) == 1, "0042 text changed: the background clause"
    return sql.replace(anchor, anchor + LEGAL_CLAUSE)
