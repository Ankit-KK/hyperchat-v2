import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { IconButton, Mic } from "../index";

// Brought over unchanged from package 1a (244c1263, components/shared-parts.test.tsx): only the IconButton part.
describe("IconButton", () => {
  it("is named by its label, hides the icon and does not submit", async () => {
    const onClick = vi.fn();
    render(
      <form onSubmit={() => onClick("submitted")}>
        <IconButton label="Record" onClick={() => onClick("clicked")}>
          <Mic size={18} />
        </IconButton>
      </form>,
    );
    const button = screen.getByRole("button", { name: "Record" });
    expect(button).toHaveAttribute("type", "button");
    expect(button).toHaveAttribute("title", "Record"); // the same name on hover
    expect(button.querySelector("svg")!.closest("[aria-hidden=true]")).not.toBeNull();
    await userEvent.click(button);
    expect(onClick).toHaveBeenCalledExactlyOnceWith("clicked");
  });
});
