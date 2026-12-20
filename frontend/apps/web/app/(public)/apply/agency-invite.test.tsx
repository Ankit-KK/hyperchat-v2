// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { path: string; body?: unknown; opts?: unknown }[] = [];
const answers: Record<string, () => Result | Promise<Result>> = {};
vi.mock("../../../lib/browser-api", () => ({
  browserApi: {
    post: async (path: string, body?: unknown, opts?: unknown) => {
      calls.push({ path, body, opts });
      return answers[path]!();
    },
  },
}));
const { ApplyForm } = await import("./apply-form");
const { sha256Hex, agreementText, AGREEMENTS } = await import("../../../lib/agency-agreements");

const LOOKUP = "/api/v1/public/signups/agency-invitation";
const SIGNUP = "/api/v1/public/signups";
const TOKEN = "ab".repeat(32);
// A fixture, not agreement text: edge whitespace, Markdown and HTML must reach the page exactly as hashed.
const TEXT = "  Fixture clause one.\n\n**not bold** <b>not html</b>\tünïcode\r\nlast line \n";
const TEXTS = { "2026-12": TEXT };
let hash: string;
const offer = (sha256 = hash): Result => ({
  ok: true,
  status: 200,
  data: { agency_name: "Northstar Talent", agreement_version: "2026-12", agreement_sha256: sha256 },
});
const http = (status: number, error: string, code: string | null): Result => ({
  ok: false,
  error: { kind: "http", status, error, code },
});

beforeEach(async () => {
  hash = await sha256Hex(TEXT);
  calls.length = 0;
  answers[LOOKUP] = () => offer();
  answers[SIGNUP] = () => ({ ok: true, status: 201, data: { status: "received" } });
  window.history.replaceState(null, "", `/apply?agency_invite=${TOKEN}&utm=x#top`);
});
afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", "/");
});

// The lookup and the hash (crypto.subtle) resolve after a few turns: wait until nothing is being checked.
const settle = () => waitFor(() => expect(screen.queryByText("Checking your agency invitation…")).toBeNull());
const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
function fill() {
  type("Name", "Tsukii");
  type("Email", "tsukii@example.com");
  type("Mobile number", "+91 98765 43210");
}
const send = () =>
  act(async () => {
    fireEvent.submit(screen.getByRole("button", { name: "Send my application" }).closest("form")!);
  });
const PLAIN = {
  name: "Tsukii",
  email: "tsukii@example.com",
  mobile_number: "+91 98765 43210",
  youtube_channel: null,
  instagram_handle: null,
};

describe("/apply from an agency link", () => {
  it("takes the token out of the address at once, keeping the rest", async () => {
    render(<ApplyForm agreements={TEXTS} />);
    expect(window.location.pathname + window.location.search + window.location.hash).toBe("/apply?utm=x#top");
    await settle();
    expect(calls).toEqual([{ path: LOOKUP, body: { agency_invite: TOKEN }, opts: { credentials: "omit" } }]);
  });

  it("names the agency, shows the agreement, and sends the four agency fields only once it is accepted", async () => {
    render(<ApplyForm agreements={TEXTS} />);
    await settle();
    expect(screen.getByText("Northstar Talent invited you to apply to HyperChat.")).toBeTruthy();
    expect(screen.getByRole("region", { name: "Creator agreement (version 2026-12)" }).textContent).toBe(
      TEXT,
    );
    fill();
    await send(); // not accepted: nothing is sent
    expect(calls.filter((c) => c.path === SIGNUP)).toEqual([]);
    expect(screen.getByText("Accept the creator agreement to apply through this invitation.")).toBeTruthy();
    fireEvent.click(screen.getByLabelText(/I have read and accept the creator agreement/));
    await send();
    expect(calls.filter((c) => c.path === SIGNUP)).toEqual([
      {
        path: SIGNUP,
        body: {
          ...PLAIN,
          agency_invite: TOKEN,
          agreement_version: "2026-12",
          agreement_sha256: hash,
          accept_agreement: true,
        },
        opts: { credentials: "omit" },
      },
    ]);
    expect(screen.getByText(/Check your email for a link to confirm your application/)).toBeTruthy();
  });

  it("has no accessibility violations with the agreement shown", async () => {
    render(<ApplyForm agreements={TEXTS} />);
    await settle();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("never carries a tick over to an agreement that arrives while the box is shown", async () => {
    const NEW = "Fixture clause, second version.";
    const texts = { ...TEXTS, "2027-01": NEW };
    answers[SIGNUP] = () => http(400, "Accept the current creator agreement", "agreement_not_accepted");
    render(<ApplyForm agreements={texts} />);
    await settle();
    fill();
    fireEvent.click(screen.getByLabelText(/I have read and accept the creator agreement/));
    let release!: (r: Result) => void;
    answers[LOOKUP] = () => new Promise<Result>((resolve) => (release = resolve));
    await send(); // refused: the prefill is asked for again and held
    await waitFor(() => expect(calls.map((c) => c.path)).toEqual([LOOKUP, SIGNUP, LOOKUP]));
    fireEvent.click(screen.getByLabelText(/I have read and accept the creator agreement/)); // tick while held
    await send(); // nothing goes out while the agreement is being checked again
    expect(calls.filter((c) => c.path === SIGNUP)).toHaveLength(1);
    expect(
      (screen.getByLabelText(/I have read and accept the creator agreement/) as HTMLInputElement).disabled,
    ).toBe(true);
    expect(
      screen.getByText("The creator agreement is being checked again. Read it once it is shown."),
    ).toBeTruthy();
    const newHash = await sha256Hex(NEW);
    await act(async () =>
      release({
        ok: true,
        status: 200,
        data: { agency_name: "Northstar Talent", agreement_version: "2027-01", agreement_sha256: newHash },
      }),
    );
    // the hash of the new text resolves after a few turns
    expect(
      (await screen.findByRole("region", { name: "Creator agreement (version 2027-01)" })).textContent,
    ).toBe(NEW);
    const box = screen.getByLabelText(/I have read and accept the creator agreement/) as HTMLInputElement;
    expect(box.checked).toBe(false);
    await send();
    expect(calls.filter((c) => c.path === SIGNUP)).toHaveLength(1);
  });

  it("ties the invited-address hint to Email, and says how to tell the application is linked", async () => {
    render(<ApplyForm agreements={TEXTS} />);
    await settle();
    const hint = document.getElementById(screen.getByLabelText("Email").getAttribute("aria-describedby")!);
    expect(hint?.textContent).toBe(
      "Use the email address the agency invited. The invitation works only with that address.",
    );
    fill();
    fireEvent.click(screen.getByLabelText(/I have read and accept the creator agreement/));
    await send();
    expect(
      screen.getByText(/If it does not name Northstar Talent, the application is not linked to the agency/),
    ).toBeTruthy();
  });

  it("asks for a new acceptance of a fresh prefill when the API answers agreement_not_accepted", async () => {
    answers[SIGNUP] = () => http(400, "Accept the current creator agreement", "agreement_not_accepted");
    render(<ApplyForm agreements={TEXTS} />);
    await settle();
    fill();
    const accept = () =>
      screen.getByLabelText(/I have read and accept the creator agreement/) as HTMLInputElement;
    const ticked = accept();
    fireEvent.click(ticked);
    await send();
    await waitFor(() => expect(calls.map((c) => c.path)).toEqual([LOOKUP, SIGNUP, LOOKUP])); // fetched again, never resent
    // the ticked box stays, disabled, until the fresh answer is hashed (crypto.subtle, a few turns after the call)
    await waitFor(() => expect(accept()).not.toBe(ticked));
    expect(accept().checked).toBe(false);
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Tsukii"); // typed answers kept
    await send(); // without the new acceptance: nothing more is sent
    expect(calls.filter((c) => c.path === SIGNUP)).toHaveLength(1);
  });

  it("says an invalid or expired link is one, and applies without it only when asked", async () => {
    answers[LOOKUP] = () =>
      http(404, "This invitation link is invalid or has expired.", "invalid_invitation");
    render(<ApplyForm agreements={TEXTS} />);
    await settle();
    expect(screen.getByText(/This agency invitation link is invalid or has expired/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Send my application" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Apply without the agency" }));
    fill();
    await send();
    expect(calls.at(-1)).toEqual({ path: SIGNUP, body: PLAIN, opts: { credentials: "omit" } });
  });

  it("never sends a malformed token anywhere", async () => {
    window.history.replaceState(null, "", "/apply?agency_invite=not-a-token");
    render(<ApplyForm agreements={TEXTS} />);
    await settle();
    expect(window.location.search).toBe("");
    expect(calls).toEqual([]);
    expect(screen.getByText(/This agency invitation link is invalid or has expired/)).toBeTruthy();
  });

  it("says unavailable on 503, and tries the same link again when asked", async () => {
    answers[LOOKUP] = () =>
      http(503, "Agency invitations are unavailable.", "agency_invitations_unavailable");
    render(<ApplyForm agreements={TEXTS} />);
    await settle();
    expect(screen.getByText(/not available right now/)).toBeTruthy();
    answers[LOOKUP] = () => offer();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await settle();
    expect(calls.map((c) => c.body)).toEqual([{ agency_invite: TOKEN }, { agency_invite: TOKEN }]);
    expect(screen.getByText("Northstar Talent invited you to apply to HyperChat.")).toBeTruthy();
  });

  it("says unavailable when no text here has the configured hash (none is shipped yet)", async () => {
    render(<ApplyForm />); // the shipped AGREEMENTS
    await settle();
    expect(AGREEMENTS).toEqual({}); // empty until the owner supplies the text
    expect(screen.getByText(/not available right now/)).toBeTruthy();
    cleanup();
    calls.length = 0;
    window.history.replaceState(null, "", `/apply?agency_invite=${TOKEN}`);
    answers[LOOKUP] = () => offer("0".repeat(64)); // a different text was configured
    render(<ApplyForm agreements={TEXTS} />);
    await settle();
    expect(screen.getByText(/not available right now/)).toBeTruthy();
    expect(screen.queryByLabelText(/accept the creator agreement/)).toBeNull();
  });

  it("says unavailable when the answer's version has no text here", async () => {
    render(<ApplyForm agreements={{ "2025-01": TEXT }} />);
    await settle();
    expect(screen.getByText(/not available right now/)).toBeTruthy();
  });

  it("says unavailable where the browser has no crypto.subtle", async () => {
    vi.stubGlobal("crypto", {});
    try {
      render(<ApplyForm agreements={TEXTS} />);
      await settle();
      expect(screen.getByText(/not available right now/)).toBeTruthy();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("shows any other refusal in the API's words", async () => {
    answers[LOOKUP] = () => http(429, "Too many signups. Please try again later.", "rate_limited");
    render(<ApplyForm agreements={TEXTS} />);
    await settle();
    expect(screen.getByText("Too many signups. Please try again later.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
  });

  it("keeps the invitation when the application is answered 503", async () => {
    answers[SIGNUP] = () =>
      http(503, "Agency invitations are unavailable.", "agency_invitations_unavailable");
    render(<ApplyForm agreements={TEXTS} />);
    await settle();
    fill();
    fireEvent.click(screen.getByLabelText(/I have read and accept the creator agreement/));
    await send();
    expect(screen.getByText(/not available right now/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Apply without the agency" })).toBeTruthy();
  });

  it("leaves an ordinary application unchanged and asks nothing about agencies", async () => {
    window.history.replaceState(null, "", "/apply");
    render(<ApplyForm agreements={TEXTS} />);
    await settle();
    expect(screen.queryByText(/invited you/)).toBeNull();
    expect(screen.getByLabelText("Email").getAttribute("aria-describedby")).toBeNull();
    fill();
    await send();
    expect(calls).toEqual([{ path: SIGNUP, body: PLAIN, opts: { credentials: "omit" } }]);
  });

  it("hashes the exact UTF-8 bytes (the value the API's agreement SHA-256 must have)", async () => {
    expect(await sha256Hex("abc")).toBe("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
    expect(await agreementText("2026-12", hash, TEXTS)).toBe(TEXT);
    expect(await agreementText("2026-12", await sha256Hex(`${TEXT}\n`), TEXTS)).toBeNull();
    expect(await agreementText("toString", hash, TEXTS)).toBeNull();
  });
});
