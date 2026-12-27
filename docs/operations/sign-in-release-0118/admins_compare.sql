-- After the change, in the session of admins_before.sql. Every column of every administrator's account, linked
-- identities and sessions must be the same: `differences` must be 0. It prints two counts, never a hash or a digest.
WITH now AS (
    SELECT 'account' AS kind, u.id, sha256(convert_to(to_jsonb(u)::text, 'UTF8')) AS row_digest
      FROM public.users u WHERE u.role = 'admin'
    UNION ALL
    SELECT 'identity', i.id, sha256(convert_to(to_jsonb(i)::text, 'UTF8'))
      FROM public.user_identities i JOIN public.users u ON u.id = i.user_id WHERE u.role = 'admin'
    UNION ALL
    SELECT 'session', s.id, sha256(convert_to(to_jsonb(s)::text, 'UTF8'))
      FROM public.sessions s JOIN public.users u ON u.id = s.user_id WHERE u.role = 'admin'
)
SELECT count(*) FILTER (WHERE n.kind = 'account') AS administrators,
       count(*) FILTER (WHERE n.row_digest IS DISTINCT FROM b.row_digest) AS differences
FROM now n FULL JOIN pg_temp.admins_before b ON b.kind = n.kind AND b.id = n.id;
