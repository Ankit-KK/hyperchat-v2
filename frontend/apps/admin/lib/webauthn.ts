import { b64url } from "./canonical";

/**
 * WebAuthn's JSON form, as py_webauthn writes the options (options_to_json) and reads the credential: binary fields are
 * base64url. Converted here by hand so it works in every browser that has passkeys, without the newer
 * PublicKeyCredential.parse*FromJSON helpers.
 */
type Json = Record<string, unknown>;

export function fromB64url(text: string): Uint8Array<ArrayBuffer> {
  const padded = text
    .replace(/-/g, "+")
    .replace(/_/g, "/")
    .padEnd(Math.ceil(text.length / 4) * 4, "=");
  const binary = atob(padded);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) out[i] = binary.charCodeAt(i);
  return out;
}

const descriptors = (list: unknown) =>
  Array.isArray(list)
    ? list.map(
        (d: Json) => ({ ...d, id: fromB64url(String(d.id)) }) as unknown as PublicKeyCredentialDescriptor,
      )
    : undefined;

export function creationOptions(json: Json): PublicKeyCredentialCreationOptions {
  const user = json.user as Json;
  return {
    ...(json as object),
    challenge: fromB64url(String(json.challenge)),
    user: { ...(user as object), id: fromB64url(String(user.id)) },
    excludeCredentials: descriptors(json.excludeCredentials),
  } as unknown as PublicKeyCredentialCreationOptions;
}

export function requestOptions(json: Json): PublicKeyCredentialRequestOptions {
  return {
    ...(json as object),
    challenge: fromB64url(String(json.challenge)),
    allowCredentials: descriptors(json.allowCredentials),
  } as unknown as PublicKeyCredentialRequestOptions;
}

const enc = (buffer: ArrayBuffer | null | undefined) => (buffer ? b64url(new Uint8Array(buffer)) : undefined);

/** The credential as the verifier reads it (registration or assertion). */
export function credentialJson(credential: PublicKeyCredential): Json {
  const r = credential.response as AuthenticatorAttestationResponse & AuthenticatorAssertionResponse;
  const response: Json = { clientDataJSON: enc(r.clientDataJSON) };
  if ("attestationObject" in r && r.attestationObject) {
    response.attestationObject = enc(r.attestationObject);
    if (typeof r.getTransports === "function") response.transports = r.getTransports();
  } else {
    response.authenticatorData = enc(r.authenticatorData);
    response.signature = enc(r.signature);
    if (r.userHandle) response.userHandle = enc(r.userHandle);
  }
  return {
    id: credential.id,
    rawId: enc(credential.rawId),
    type: credential.type,
    response,
    clientExtensionResults: credential.getClientExtensionResults?.() ?? {},
    ...(credential.authenticatorAttachment
      ? { authenticatorAttachment: credential.authenticatorAttachment }
      : {}),
  };
}
