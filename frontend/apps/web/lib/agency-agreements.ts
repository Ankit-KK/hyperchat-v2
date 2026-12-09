/**
 * The creator agreement texts an agency invitation asks the applicant to accept, by version. The owner supplies each
 * text; none exists yet, so an agency link shows "unavailable" (the API also answers 503 until its version and hash
 * are configured).
 *
 * - The backend's `agency_creator_agreement_sha256` is the lowercase hex SHA-256 of the entry's string encoded as
 *   UTF-8, exactly as written here: no trimming and no line-ending change (`sha256Hex` below computes it).
 * - The form shows that same string as plain text, whitespace and line breaks kept: no Markdown or HTML.
 * - An entry is never edited once its version is configured in the backend: a changed text is a new version.
 */
export const AGREEMENTS: Readonly<Record<string, string>> = {};

/** Throws where the browser has no crypto.subtle (an insecure context); agreementText then gives null. */
export async function sha256Hex(text: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

/** The text of `version` only when its hash is exactly the one the API will check; otherwise null. */
export async function agreementText(
  version: string,
  sha256: string,
  texts: Readonly<Record<string, string>> = AGREEMENTS,
): Promise<string | null> {
  const text = Object.hasOwn(texts, version) ? texts[version] : undefined;
  if (text === undefined) return null;
  try {
    return (await sha256Hex(text)) === sha256 ? text : null;
  } catch {
    return null; // no crypto.subtle: the text cannot be checked, so it is not offered
  }
}
