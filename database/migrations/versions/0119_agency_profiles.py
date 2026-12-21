"""Partner Program 11.14: the agency's private profile and contacts (PDP v2.0 section 2 "Partner branding", section 4.2
"Organization settings": private organisation name and logo, profile, contacts; no public directory; an agency owner
sees only its own organisation).

Revision ID: 0119  (assigned by the owner 2026-12-21)
Revises: 0118

* agency_profiles: one row per agency, seeded from the approved application (website, social links, description; the
  contact starts as the application's representative and contact address). The owner may change the website, social
  links, description and one contact (name, address, optional phone) and set a logo; nothing else. Not here, by design:
  the organisation name, country, type and the representative, which agencies, creators' consent and the future
  verification rely on (a name change stays with an administrator, outside this migration). The contact address never
  touches agency_accounts.email (the sign-in address) or the application's address (the owner invitation's).
* agency_profile_events (append-only): who and when and the NAMES of the fields that changed, never a value.
* agency_profile_update(account, patch) and agency_profile_logo_set(account, variants) (SECURITY DEFINER, EXECUTE
  hyperchat_app only): the account must be an active agency owner account and the agency's portal access (0080) must be
  'full' (an active or suspended agency; a restricted or locked-out one is refused). The agency row is locked FOR SHARE
  first (a closure holds it FOR UPDATE), then the profile row FOR UPDATE. A patch that changes nothing writes nothing.
  The logo variants must be keys of this agency's own agency-assets/<agency uuid>/logo/<sha256>.webp objects.
* A trigger on agency_applications seeds the profile when approval links the agency (0062's definer is not redrawn);
  the migration backfills every existing agency.

No runtime role writes either table directly. Downgrade refuses (changing nothing) while any profile event exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0119"
down_revision = "0118"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem}_for_0119", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_ROLES = _load(pathlib.Path(__file__).parent.parent / "runtime_roles.py")  # the one role register (L-R1)
RUNTIME = _ROLES.ALL_RUNTIME
EVERYONE = _ROLES.everyone()
PROFILES, EVENTS = "agency_profiles", "agency_profile_events"
UPDATE = "public.agency_profile_update(uuid, jsonb)"
LOGO = "public.agency_profile_logo_set(uuid, jsonb)"
UPDATE_DEF = "public.agency_profile_update(p_account uuid, p_patch jsonb)"
LOGO_DEF = "public.agency_profile_logo_set(p_account uuid, p_variants jsonb)"
SEED_FN = "agency_profile_seed"
FIELDS = ("website", "social_links", "description", "contact_name", "contact_email", "contact_phone", "logo")
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731

TABLES_SQL = rf"""
    CREATE TABLE public.{PROFILES} (
        agency_id uuid PRIMARY KEY REFERENCES public.agencies(id) ON DELETE RESTRICT,
        website text CHECK (website ~ '^https://[^\s]+$' AND char_length(website) <= 300),
        social_links text[] NOT NULL DEFAULT '{{}}' CHECK (cardinality(social_links) <= 5
            AND array_position(social_links, NULL) IS NULL),
        description text NOT NULL CHECK (char_length(btrim(description)) BETWEEN 1 AND 2000
            AND description = btrim(description)),
        contact_name text NOT NULL CHECK (char_length(btrim(contact_name)) BETWEEN 1 AND 200
            AND contact_name = btrim(contact_name)),
        contact_email text NOT NULL CHECK (contact_email = lower(btrim(contact_email))
            AND char_length(contact_email) BETWEEN 3 AND 254 AND contact_email ~ '^[^@\s]+@[^@\s]+$'),
        contact_phone text CHECK (contact_phone ~ '^[+(]?[0-9][0-9 ()-]{{3,30}}[0-9]$'),
        logo_variants jsonb CHECK (jsonb_typeof(logo_variants) = 'array'),
        logo_updated_at timestamptz,
        updated_at timestamptz NOT NULL DEFAULT now(),
        CHECK ((logo_variants IS NULL) = (logo_updated_at IS NULL))
    );
    CREATE TABLE public.{EVENTS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
        actor_account_id uuid NOT NULL REFERENCES public.agency_accounts(id) ON DELETE RESTRICT,
        fields text[] NOT NULL CHECK (cardinality(fields) BETWEEN 1 AND {len(FIELDS)}
            AND fields <@ ARRAY[{_Q(FIELDS)}]::text[]),
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX {EVENTS}_agency_idx ON public.{EVENTS} (agency_id, created_at DESC)
"""

SEED_SQL = f"""
    CREATE FUNCTION public.{SEED_FN}() RETURNS trigger LANGUAGE plpgsql {DEFINER} AS $$
    BEGIN
        IF NEW.agency_id IS NOT NULL AND OLD.agency_id IS NULL THEN
            INSERT INTO public.{PROFILES} (agency_id, website, social_links, description, contact_name, contact_email)
            VALUES (NEW.agency_id, NEW.website, NEW.social_links, NEW.description, NEW.representative_name,
                    NEW.contact_email)
            ON CONFLICT (agency_id) DO NOTHING;
        END IF;
        RETURN NULL;
    END $$
"""

# The account and the agency, then the two locks (agency FOR SHARE, profile FOR UPDATE). Shared by both definers.
GATE_SQL = f"""
        SELECT * INTO acct FROM public.agency_accounts WHERE id = p_account;
        IF NOT FOUND OR NOT acct.is_active THEN
            RETURN QUERY SELECT 'not_authorized'::text, {{null}}; RETURN;
        END IF;
        PERFORM 1 FROM public.agencies WHERE id = acct.agency_id FOR SHARE;
        IF public.agency_portal_access(acct.agency_id) IS DISTINCT FROM 'full' THEN
            RETURN QUERY SELECT 'not_full'::text, {{null}}; RETURN;
        END IF;
        SELECT * INTO cur FROM public.{PROFILES} WHERE agency_id = acct.agency_id FOR UPDATE;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, {{null}}; RETURN;
        END IF;
"""

GATE_UPDATE = GATE_SQL.format(null="'{}'::text[]")
GATE_LOGO = GATE_SQL.format(null="NULL::jsonb")

UPDATE_SQL = rf"""
    CREATE FUNCTION {UPDATE_DEF}
    RETURNS TABLE (o_result text, o_changed text[]) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE acct public.agency_accounts%ROWTYPE; cur public.{PROFILES}%ROWTYPE; k text;
            changed text[] := '{{}}'; n_website text; n_links text[]; n_desc text; n_cname text; n_cemail text;
            n_cphone text;
    BEGIN
        IF p_patch IS NULL OR jsonb_typeof(p_patch) <> 'object' THEN
            RETURN QUERY SELECT 'bad_request'::text, '{{}}'::text[]; RETURN;
        END IF;
        FOR k IN SELECT jsonb_object_keys(p_patch) LOOP
            IF k NOT IN ('website', 'social_links', 'description', 'contact_name', 'contact_email', 'contact_phone') THEN
                RETURN QUERY SELECT 'bad_request'::text, '{{}}'::text[]; RETURN;
            END IF;
        END LOOP;
        {GATE_UPDATE}
        n_website := cur.website; n_links := cur.social_links; n_desc := cur.description;
        n_cname := cur.contact_name; n_cemail := cur.contact_email; n_cphone := cur.contact_phone;
        IF jsonb_exists(p_patch, 'website') THEN
            IF jsonb_typeof(p_patch->'website') NOT IN ('string', 'null') THEN
                RETURN QUERY SELECT 'bad_request'::text, '{{}}'::text[]; RETURN;
            END IF;
            n_website := nullif(p_patch->>'website', '');
        END IF;
        IF jsonb_exists(p_patch, 'social_links') THEN
            IF jsonb_typeof(p_patch->'social_links') <> 'array' OR EXISTS (
                   SELECT 1 FROM jsonb_array_elements(p_patch->'social_links') e WHERE jsonb_typeof(e) <> 'string') THEN
                RETURN QUERY SELECT 'bad_request'::text, '{{}}'::text[]; RETURN;
            END IF;
            n_links := ARRAY(SELECT x.t FROM jsonb_array_elements_text(p_patch->'social_links')
                             WITH ORDINALITY AS x(t, i) ORDER BY x.i);
        END IF;
        IF jsonb_exists(p_patch, 'description') THEN
            IF jsonb_typeof(p_patch->'description') <> 'string' THEN
                RETURN QUERY SELECT 'bad_request'::text, '{{}}'::text[]; RETURN;
            END IF;
            n_desc := p_patch->>'description';
        END IF;
        IF jsonb_exists(p_patch, 'contact_name') THEN
            IF jsonb_typeof(p_patch->'contact_name') <> 'string' THEN
                RETURN QUERY SELECT 'bad_request'::text, '{{}}'::text[]; RETURN;
            END IF;
            n_cname := p_patch->>'contact_name';
        END IF;
        IF jsonb_exists(p_patch, 'contact_email') THEN
            IF jsonb_typeof(p_patch->'contact_email') <> 'string' THEN
                RETURN QUERY SELECT 'bad_request'::text, '{{}}'::text[]; RETURN;
            END IF;
            n_cemail := p_patch->>'contact_email';
        END IF;
        IF jsonb_exists(p_patch, 'contact_phone') THEN
            IF jsonb_typeof(p_patch->'contact_phone') NOT IN ('string', 'null') THEN
                RETURN QUERY SELECT 'bad_request'::text, '{{}}'::text[]; RETURN;
            END IF;
            n_cphone := nullif(p_patch->>'contact_phone', '');
        END IF;
        IF n_website IS DISTINCT FROM cur.website THEN changed := changed || 'website'::text; END IF;
        IF n_links IS DISTINCT FROM cur.social_links THEN changed := changed || 'social_links'::text; END IF;
        IF n_desc IS DISTINCT FROM cur.description THEN changed := changed || 'description'::text; END IF;
        IF n_cname IS DISTINCT FROM cur.contact_name THEN changed := changed || 'contact_name'::text; END IF;
        IF n_cemail IS DISTINCT FROM cur.contact_email THEN changed := changed || 'contact_email'::text; END IF;
        IF n_cphone IS DISTINCT FROM cur.contact_phone THEN changed := changed || 'contact_phone'::text; END IF;
        IF cardinality(changed) = 0 THEN
            RETURN QUERY SELECT 'unchanged'::text, changed; RETURN;
        END IF;
        BEGIN
            UPDATE public.{PROFILES} SET website = n_website, social_links = n_links, description = n_desc,
                contact_name = n_cname, contact_email = n_cemail, contact_phone = n_cphone, updated_at = now()
            WHERE agency_id = acct.agency_id;
        EXCEPTION WHEN check_violation THEN
            RETURN QUERY SELECT 'bad_request'::text, '{{}}'::text[]; RETURN;
        END;
        INSERT INTO public.{EVENTS} (agency_id, actor_account_id, fields) VALUES (acct.agency_id, p_account, changed);
        RETURN QUERY SELECT 'updated'::text, changed;
    END $$
"""

LOGO_SQL = rf"""
    CREATE FUNCTION {LOGO_DEF}
    RETURNS TABLE (o_result text, o_previous jsonb) LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE acct public.agency_accounts%ROWTYPE; cur public.{PROFILES}%ROWTYPE;
    BEGIN
        {GATE_LOGO}
        IF p_variants IS NULL OR jsonb_typeof(p_variants) <> 'array' OR jsonb_array_length(p_variants) NOT BETWEEN 1 AND 2
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(p_variants) v
                      WHERE NOT (jsonb_typeof(v) = 'object'
                                 AND (v->>'key') ~ ('^agency-assets/' || acct.agency_id::text || '/logo/[0-9a-f]{{64}}[.]webp$')
                                 AND (v->>'width') ~ '^[0-9]{{1,5}}$' AND (v->>'height') ~ '^[0-9]{{1,5}}$'
                                 AND (v->>'bytes') ~ '^[0-9]{{1,9}}$')) THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::jsonb; RETURN;
        END IF;
        UPDATE public.{PROFILES} SET logo_variants = p_variants, logo_updated_at = now(), updated_at = now()
        WHERE agency_id = acct.agency_id;
        INSERT INTO public.{EVENTS} (agency_id, actor_account_id, fields)
        VALUES (acct.agency_id, p_account, ARRAY['logo']::text[]);
        RETURN QUERY SELECT 'set'::text, cur.logo_variants;
    END $$
"""

# After the grants: exactly SELECT on both tables for app and readonly; EXECUTE on the two definers for app only; the
# seeding trigger function for no one. Any other privilege of a runtime role or PUBLIC stops the migration.
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; t text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_Q(RUNTIME)}, 'public'] LOOP
            FOREACH t IN ARRAY ARRAY['{PROFILES}', '{EVENTS}'] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p)
                       <> (g IN ('hyperchat_app', 'hyperchat_readonly') AND p = 'SELECT') THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY['{UPDATE}', '{LOGO}', 'public.{SEED_FN}()'] LOOP
                IF has_function_privilege(g, f, 'EXECUTE')
                   <> (g = 'hyperchat_app' AND f IN ('{UPDATE}', '{LOGO}')) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0119 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(TABLES_SQL)
    op.execute(f"CREATE TRIGGER {EVENTS}_append_only BEFORE UPDATE OR DELETE ON public.{EVENTS} "
               "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(f"CREATE TRIGGER {EVENTS}_append_only_truncate BEFORE TRUNCATE ON public.{EVENTS} "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(f"""
        INSERT INTO public.{PROFILES} (agency_id, website, social_links, description, contact_name, contact_email)
        SELECT a.agency_id, a.website, a.social_links, a.description, a.representative_name, a.contact_email
        FROM public.agency_applications a WHERE a.agency_id IS NOT NULL
    """)
    op.execute(SEED_SQL)
    op.execute(f"CREATE TRIGGER {SEED_FN} AFTER UPDATE OF agency_id ON public.agency_applications "
               f"FOR EACH ROW EXECUTE FUNCTION public.{SEED_FN}()")
    op.execute(UPDATE_SQL)
    op.execute(LOGO_SQL)
    op.execute(f"REVOKE ALL ON public.{PROFILES}, public.{EVENTS} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON public.{PROFILES}, public.{EVENTS} TO hyperchat_app, hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {UPDATE}, {LOGO}, public.{SEED_FN}() FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {UPDATE}, {LOGO} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT count(*) INTO n FROM public.{EVENTS};
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0119 stopped: % profile change record(s) exist (nothing was changed); '
                                'the operational rollback is a restore', n;
            END IF;
        END $$
    """)
    op.execute(f"DROP TRIGGER {SEED_FN} ON public.agency_applications")
    op.execute(f"DROP FUNCTION public.{SEED_FN}()")
    op.execute(f"DROP FUNCTION {LOGO}")
    op.execute(f"DROP FUNCTION {UPDATE}")
    op.execute(f"DROP TABLE public.{EVENTS}")
    op.execute(f"DROP TABLE public.{PROFILES}")
