// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: never[]) => Result>;
vi.mock("../lib/api", () => ({
  agency: Object.fromEntries(
    ["profile", "logo", "saveProfile", "uploadLogo"].map((name) => [
      name,
      async (...args: never[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
}));
const { Profile } = await import("./profile");

const stored = {
  organization: { name: "Bright Talent", country_code: "IN", status: "active" },
  website: "https://bright.example",
  social_links: ["https://a.example", "https://b.example"],
  description: "Line one\nLine two",
  contact: { name: "Asha", email: "asha@bright.example", phone: null as string | null },
  logo: null as object | null,
  updated_at: "2026-12-01T10:00:00Z",
};
const signedOut = vi.fn();
const writes = () => calls.filter((c) => c.name !== "profile" && c.name !== "logo");
const type = (label: RegExp, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const save = () =>
  act(async () => {
    fireEvent.submit(screen.getByRole("button", { name: "Save changes" }).closest("form")!);
  });
const choose = (file: File) =>
  act(async () => {
    fireEvent.change(screen.getByLabelText(/logo/i), { target: { files: [file] } });
  });
async function open() {
  const view = render(<Profile signedOut={signedOut} />);
  await screen.findByText(/Bright Talent · IN/);
  return view;
}

beforeEach(() => {
  calls.length = 0;
  signedOut.mockReset();
  answers = { profile: () => ok({ profile: stored }) };
});
afterEach(cleanup);

describe("agency profile", () => {
  it("sends only the changed fields and shows the answered profile", async () => {
    const { container } = await open();
    expect(
      (await axe.run(container, { rules: { "color-contrast": { enabled: false } } })).violations,
    ).toEqual([]);
    answers.saveProfile = () =>
      ok({
        profile: { ...stored, website: null, updated_at: "2026-12-05T10:00:00Z" },
        changed: ["website"],
      });
    type(/Website/, " ");
    await save();
    expect(writes()).toEqual([{ name: "saveProfile", args: [{ website: null }] }]);
    expect(screen.getByText(/last changed 2026-12-05/)).toBeTruthy();
    expect(screen.getByText("Saved.")).toBeTruthy();
  });

  it("sends the contact whole and the links as a list", async () => {
    await open();
    answers.saveProfile = () => ok({ profile: stored, changed: [] });
    type(/Contact phone/, "+91 98765 43210");
    type(/Social links/, "https://a.example\n\n https://c.example ");
    await save();
    expect(writes()[0]!.args[0]).toEqual({
      social_links: ["https://a.example", "https://c.example"],
      contact: { name: "Asha", email: "asha@bright.example", phone: "+91 98765 43210" },
    });
  });

  it("sends nothing when nothing changed or a link is not https", async () => {
    await open();
    await save();
    expect(screen.getByText("Nothing to save.")).toBeTruthy();
    type(/Website/, "http://bright.example");
    await save();
    expect(screen.getByText(/must start with https/)).toBeTruthy();
    expect(writes()).toEqual([]);
  });

  it("keeps what was typed after a refusal, and says when the answer is not clear", async () => {
    await open();
    type(/Website/, "https://new.example");
    answers.saveProfile = () => ({
      ok: false,
      error: { kind: "http", status: 400, error: "The profile change is not valid", code: "bad_request" },
    });
    await save();
    expect(screen.getByText("The profile change is not valid")).toBeTruthy();
    expect((screen.getByLabelText(/Website/) as HTMLInputElement).value).toBe("https://new.example");
    answers.saveProfile = () => ({ ok: false, error: { kind: "timeout", error: "No answer" } });
    await save();
    expect(screen.getByText(/Reload the page to see what was saved/)).toBeTruthy();
  });

  it("uploads a logo, refuses a wrong file before sending it, and shows the picture without the signed link", async () => {
    await open();
    await choose(new File(["x"], "a.gif", { type: "image/gif" }));
    expect(screen.getByText(/Choose a JPG/)).toBeTruthy();
    expect(writes()).toEqual([]);
    const logo = { url: "https://store.example/l?sig=1", width: 512, height: 256, expires_in: 600 };
    answers.uploadLogo = () => ok({ profile: { ...stored, logo }, changed: ["logo"] });
    answers.logo = () => ok("data:image/webp;base64,AAAA");
    const file = new File(["x"], "a.png", { type: "image/png" });
    await choose(file);
    expect(writes()).toEqual([{ name: "uploadLogo", args: [file] }]);
    expect(screen.getByText("Logo saved.")).toBeTruthy();
    const picture = () => screen.getByRole("img", { name: "Logo of Bright Talent" }).getAttribute("src");
    expect(picture()).toBe("data:image/webp;base64,AAAA");
    expect(document.body.innerHTML).not.toContain("store.example");
    answers.logo = () => ok("data:image/webp;base64,BBBB"); // a replaced logo is read again
    answers.uploadLogo = () =>
      ok({ profile: { ...stored, logo, updated_at: "2026-12-02T10:00:00Z" }, changed: ["logo"] });
    await choose(file);
    expect(picture()).toBe("data:image/webp;base64,BBBB");
  });

  it("asks for no picture without a logo, and offers another try when it cannot be shown", async () => {
    const view = await open();
    expect(calls.map((c) => c.name)).toEqual(["profile"]);
    view.unmount();
    const logo = { url: "https://store.example/l?sig=1", width: 512, height: 256, expires_in: 600 };
    answers.profile = () => ok({ profile: { ...stored, logo } });
    answers.logo = () => ({ ok: false, error: { kind: "http", status: 503, error: "down", code: null } });
    await open();
    expect(await screen.findByText("The logo could not be shown.")).toBeTruthy();
    expect(screen.queryByRole("img")).toBeNull();
    answers.logo = () => ok("data:image/webp;base64,AAAA");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show the logo again" }));
    });
    expect(screen.getByRole("img")).toBeTruthy();
    expect(screen.queryByText("The logo could not be shown.")).toBeNull();
  });

  it("keeps unsaved text through a logo upload, and never sends back a field it did not change", async () => {
    await open();
    type(/Website/, "https://new.example");
    answers.uploadLogo = () =>
      ok({
        profile: { ...stored, description: "Changed elsewhere", updated_at: "2026-12-06T10:00:00Z" },
        changed: ["logo"],
      });
    await choose(new File(["x"], "a.png", { type: "image/png" }));
    answers.saveProfile = () => ok({ profile: stored, changed: ["website"] });
    await save();
    expect(calls.at(-1)).toEqual({ name: "saveProfile", args: [{ website: "https://new.example" }] });
  });

  it("hands over when the session ended", async () => {
    await open();
    answers.saveProfile = () => ({
      ok: false,
      error: { kind: "unauthorized", status: 401, error: "Not signed in", code: null },
    });
    type(/Website/, "https://new.example");
    await save();
    expect(signedOut).toHaveBeenCalled();
  });
});
