// @vitest-environment jsdom
import { cleanup, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, describe, expect, it } from "vitest";
import { DEFAULT_HOST_MAP, parseHostMap, publicOriginFor } from "../lib/hosts";
import { isMarketingPath } from "../lib/marketing";
import { FOOTER_GROUPS, MENU, SiteFooter, SiteHeader } from "./site-shell";

afterEach(cleanup);

describe("the website's frame", () => {
  it("links only to website pages V2 forwards", () => {
    const targets = [
      ...MENU.map((l) => l.href),
      ...FOOTER_GROUPS.flatMap((g) => g.links.map(([, href]) => href)),
    ];
    for (const href of targets) expect(isMarketingPath(href), href).toBe(true);
  });

  it("on the public host: logo and menu as plain paths, footer groups, and no accessibility violations", async () => {
    render(
      <>
        <SiteHeader home="" menu />
        <main />
        <SiteFooter home="">
          <p>contact</p>
        </SiteFooter>
      </>,
    );
    expect(screen.getByRole("link", { name: "HyperChat home" }).getAttribute("href")).toBe("/");
    // One landmark at every width: the phone list (behind Menu) and the row list, each exactly the website's menu.
    const menu = screen.getByRole("navigation", { name: "Main navigation" });
    const lists = within(menu).getAllByRole("list");
    expect(lists).toHaveLength(2);
    for (const list of lists) {
      expect(
        within(list)
          .getAllByRole("link")
          .map((a) => a.textContent),
      ).toEqual(MENU.map((l) => l.text));
      expect(within(list).getByRole("link", { name: "Support" }).getAttribute("href")).toBe("/support");
    }
    const policies = screen.getByRole("navigation", { name: "Footer Policies" });
    expect(within(policies).getByRole("link", { name: "Refunds" }).getAttribute("href")).toBe(
      "/cancellation-refunds",
    );
    expect(screen.getByText("HyperChat is a product of Streamheart Private Limited.")).toBeTruthy();
    expect(screen.getByText("contact")).toBeTruthy();
    const { violations } = await axe.run(document.body);
    expect(violations).toEqual([]);
  });

  it("on another host: the logo links to the public host's full address, and there is no menu", () => {
    render(<SiteHeader home="https://quicktestspace.site" />);
    expect(screen.getByRole("link", { name: "HyperChat home" }).getAttribute("href")).toBe(
      "https://quicktestspace.site/",
    );
    expect(screen.queryByRole("navigation")).toBeNull();
  });

  it("with no known website address: the logo is shown but links nowhere", () => {
    render(<SiteHeader home={null} menu />);
    expect(screen.getByRole("img", { name: "HyperChat" })).toBeTruthy();
    expect(screen.queryByRole("link")).toBeNull();
  });
});

describe("publicOriginFor", () => {
  const map = parseHostMap(DEFAULT_HOST_MAP);

  it("drops the auth. or dashboard. label when the rest is a public host", () => {
    expect(publicOriginFor("auth.quicktestspace.site", map)).toBe("https://quicktestspace.site");
    expect(publicOriginFor("dashboard.hyperchat.space", map)).toBe("https://hyperchat.space");
    expect(publicOriginFor("dashboard.localhost:3000", map)).toBe("http://localhost:3000");
  });

  it("gives nothing for any other host", () => {
    expect(publicOriginFor(null, map)).toBeNull();
    expect(publicOriginFor("quicktestspace.site", map)).toBeNull();
    expect(publicOriginFor("overlay.quicktestspace.site", map)).toBeNull();
    expect(publicOriginFor("auth.evil.example", map)).toBeNull();
    expect(publicOriginFor("auth.my-app.vercel.app", map)).toBeNull();
  });
});
