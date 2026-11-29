"""Every creator has a unique, prefix-free, immutable order prefix (owner decisions 2026-11-29: "V2 assigns it
automatically").

Revision ID: 0049
Revises: 0048

The payout system (a separate project reading Razorpay) attributes each payment to a creator by the order prefix that
starts its order id / receipt (app.payments.rules.new_order_id: <order_prefix><epoch ms>_<8 chars>). A creator without
one used to get "<slug>_" at checkout, which the payout system cannot match; checkout now refuses instead.

* public.streamer_new_order_prefix(slug, id): the deterministic prefix for a slug, in the admin format
  (app.admin.service.ORDER_PREFIX: 1-10 of a-z/0-9, then "_rp_"). The body is the slug's a-z/0-9 characters, cut to 10
  ("c" when none); when that prefix is taken (or overlaps one, below) the first letters plus 2, 3, ... ("ankit2_rp_"),
  still at most 10 characters. After 999 numbered variants (a short legacy prefix such as "a" overlaps all of them) the
  body is 10 hex characters of md5(body:n), and after 1000 of those the creation is refused (unique_violation).
* The upgrade stops before any change if two existing prefixes are equal ignoring case or one starts the other: an order
  id would then match two creators, which only the owner can resolve.
* "Free" means no other creator's prefix equals it ignoring case, and none is a prefix of it or has it as a prefix
  (public.streamer_order_prefix_free). The payout system's rule is "the order id starts with the prefix": in a
  prefix-free set at most one prefix starts any order id, so a payment is attributed to exactly one creator. Two
  prefixes in the "_rp_" format are prefix-free as soon as they differ (their bodies hold no "_"); the check matters for
  legacy prefixes in other shapes, which are kept as they are.
* The trigger streamers_order_prefix_guard (BEFORE INSERT OR UPDATE OF order_prefix, every creation path and every
  role): an INSERT without a prefix gets the assigned one; a new value (INSERT, or NULL -> value) must be in the format
  and free, else unique_violation on streamers_order_prefix_free (the API answers 409); a prefix once set never changes
  (there is no approved change path). It holds one transaction-scoped advisory lock, so two creations never pick
  overlapping prefixes. A unique index on lower(order_prefix) backs the case-insensitive rule.
* public.streamer_assign_order_prefixes(): gives every creator still without one its prefix, oldest first, and returns
  how many. The migration runs it (the backfill, reported as a NOTICE); the cutover ETL runs it after loading the
  legacy creators, whose own prefixes are copied as they are.
Every function is SECURITY DEFINER with no runtime grant (the trigger runs them as the owner). No PAY-15 table,
trigger or function is touched.

Downgrade drops the trigger, the index and the functions; assigned prefixes stay (they are the payout system's keys).
"""

from alembic import op

revision = "0049"
down_revision = "0048"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_readonly, "
            "hyperchat_stepup, PUBLIC")
FUNCTIONS = ("public.streamer_order_prefix_free(text, uuid)", "public.streamer_new_order_prefix(text, uuid)",
             "public.streamer_assign_order_prefixes()", "public.streamers_order_prefix_guard()")
FORMAT = "^[a-z0-9]{1,10}_rp_$"  # app.admin.service.ORDER_PREFIX
LOCK = "hashtext('public.streamers.order_prefix')"
# pairs of creators whose prefixes an order id could both start with (equal ignoring case, or one starts the other);
# the cutover ETL (etl.rehearsal) runs the same query after loading the legacy prefixes
OVERLAPS = ("SELECT count(*) FROM public.streamers a JOIN public.streamers b ON a.id < b.id "
            "WHERE a.order_prefix IS NOT NULL AND b.order_prefix IS NOT NULL "
            "AND (starts_with(lower(a.order_prefix), lower(b.order_prefix)) "
            "OR starts_with(lower(b.order_prefix), lower(a.order_prefix)))")


STOP = ("upgrade to 0049 stopped: % pair(s) of creators have order prefixes that are equal ignoring case or where one "
        "starts the other (an order id would match both); resolve them first")
VARIANTS = 999 # numbered variants ("first letters" + 2..999) before the hashed bodies
HASHED = 1000  # hashed bodies tried after them before a creation is refused


def upgrade() -> None:
    op.execute(f"""
        DO $$
        DECLARE pairs bigint := ({OVERLAPS});
        BEGIN
            IF pairs > 0 THEN
                RAISE EXCEPTION '{STOP}', pairs;
            END IF;
        END $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.streamer_order_prefix_free(p_prefix text, p_id uuid) RETURNS boolean
        LANGUAGE sql STABLE {DEFINER} AS $$
            SELECT NOT EXISTS (
                SELECT 1 FROM public.streamers s
                WHERE s.id IS DISTINCT FROM p_id AND s.order_prefix IS NOT NULL
                  AND (starts_with(lower(s.order_prefix), lower(p_prefix))
                       OR starts_with(lower(p_prefix), lower(s.order_prefix))))
        $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.streamer_new_order_prefix(p_slug text, p_id uuid) RETURNS text
        LANGUAGE plpgsql STABLE {DEFINER} AS $$
        DECLARE body text := left(regexp_replace(lower(coalesce(p_slug, '')), '[^a-z0-9]', '', 'g'), 10);
                n bigint := 2; candidate text;
        BEGIN
            IF body = '' THEN
                body := 'c';
            END IF;
            candidate := body || '_rp_';
            -- numbered variants keep the slug's first letters; a short legacy prefix (say "a") overlaps every one of
            -- them, so after {VARIANTS} the body is hashed (any first letter), and after {HASHED} more it stops
            WHILE NOT public.streamer_order_prefix_free(candidate, p_id) LOOP
                IF n > {VARIANTS + HASHED} THEN
                    RAISE EXCEPTION 'no free order prefix for creator slug %', p_slug
                        USING ERRCODE = 'unique_violation', CONSTRAINT = 'streamers_order_prefix_free';
                ELSIF n > {VARIANTS} THEN
                    candidate := left(md5(body || ':' || n), 10) || '_rp_';
                ELSE
                    candidate := left(body, 10 - length(n::text)) || n || '_rp_';
                END IF;
                n := n + 1;
            END LOOP;
            RETURN candidate;
        END $$
    """)
    op.execute(f"""
        CREATE FUNCTION public.streamers_order_prefix_guard() RETURNS trigger LANGUAGE plpgsql {DEFINER} AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND OLD.order_prefix IS NOT NULL THEN
                IF NEW.order_prefix IS DISTINCT FROM OLD.order_prefix THEN
                    RAISE EXCEPTION 'a creator''s order_prefix never changes once set (the payout system''s key)'
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                RETURN NEW;
            END IF;
            PERFORM pg_advisory_xact_lock({LOCK});  -- one assignment at a time: never two overlapping prefixes
            IF NEW.order_prefix IS NULL THEN
                IF TG_OP = 'INSERT' THEN
                    NEW.order_prefix := public.streamer_new_order_prefix(NEW.streamer_slug, NEW.id);
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.order_prefix !~ '{FORMAT}' THEN
                RAISE EXCEPTION 'order_prefix must look like ''abc_rp_'' (1-10 of a-z/0-9, then _rp_)'
                    USING ERRCODE = 'check_violation';
            END IF;
            IF NOT public.streamer_order_prefix_free(NEW.order_prefix, NEW.id) THEN
                RAISE EXCEPTION 'order_prefix % equals or overlaps another creator''s', NEW.order_prefix
                    USING ERRCODE = 'unique_violation', CONSTRAINT = 'streamers_order_prefix_free';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("CREATE TRIGGER streamers_order_prefix_guard BEFORE INSERT OR UPDATE OF order_prefix "
               "ON public.streamers FOR EACH ROW EXECUTE FUNCTION public.streamers_order_prefix_guard()")
    op.execute("CREATE UNIQUE INDEX streamers_order_prefix_lower_key ON public.streamers (lower(order_prefix))")
    op.execute(f"""
        CREATE FUNCTION public.streamer_assign_order_prefixes() RETURNS integer LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE r record; n integer := 0;
        BEGIN
            PERFORM pg_advisory_xact_lock({LOCK});
            FOR r IN SELECT id, streamer_slug FROM public.streamers WHERE order_prefix IS NULL
                     ORDER BY created_at, id LOOP
                UPDATE public.streamers SET order_prefix = public.streamer_new_order_prefix(r.streamer_slug, r.id)
                WHERE id = r.id;
                n := n + 1;
            END LOOP;
            RETURN n;
        END $$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(FUNCTIONS)} FROM {EVERYONE}")
    # the backfill: no creator's updated_at moves (as 0020's backfill)
    op.execute("ALTER TABLE public.streamers DISABLE TRIGGER streamers_set_updated_at")
    op.execute("""
        DO $$
        BEGIN
            RAISE NOTICE '0049: order prefixes assigned to % existing creator(s)', public.streamer_assign_order_prefixes();
        END $$
    """)
    op.execute("ALTER TABLE public.streamers ENABLE TRIGGER streamers_set_updated_at")


def downgrade() -> None:
    op.execute("DROP TRIGGER streamers_order_prefix_guard ON public.streamers")
    op.execute("DROP INDEX public.streamers_order_prefix_lower_key")
    op.execute(f"DROP FUNCTION {', '.join(reversed(FUNCTIONS))}")
