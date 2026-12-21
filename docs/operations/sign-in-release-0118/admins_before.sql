-- Before the change, services stopped: remember every administrator, inside this session only. Keep this psql session
-- open and run admins_compare.sql in it afterwards. Nothing is printed: only SHA-256 digests, in a temporary table.
SET ROLE hyperchat_owner;
DROP TABLE IF EXISTS pg_temp.admins_before;
CREATE TEMPORARY TABLE admins_before AS
SELECT 'account' AS kind, u.id, sha256(convert_to(to_jsonb(u)::text, 'UTF8')) AS row_digest
  FROM public.users u WHERE u.role = 'admin'
UNION ALL
SELECT 'identity', i.id, sha256(convert_to(to_jsonb(i)::text, 'UTF8'))
  FROM public.user_identities i JOIN public.users u ON u.id = i.user_id WHERE u.role = 'admin'
UNION ALL
SELECT 'session', s.id, sha256(convert_to(to_jsonb(s)::text, 'UTF8'))
  FROM public.sessions s JOIN public.users u ON u.id = s.user_id WHERE u.role = 'admin';
