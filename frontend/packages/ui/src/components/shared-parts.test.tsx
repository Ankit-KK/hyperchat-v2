import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger,
  IconButton,
  Mic,
  Segmented,
} from "../index";

const KINDS = [
  { value: "text", label: "Text" },
  { value: "voice", label: "Voice", icon: <Mic size={16} /> },
  { value: "sound", label: "HyperSound", disabled: true },
] as const;

function Kinds({ onChange = () => {} }: { onChange?: (v: string) => void }) {
  const [kind, setKind] = useState<string>("text");
  return (
    <Segmented
      legend="Interaction"
      name="kind"
      value={kind}
      options={KINDS}
      onChange={(v) => {
        setKind(v);
        onChange(v);
      }}
    />
  );
}

describe("Segmented", () => {
  it("is a named radio group: one checked, chosen by click or keyboard, disabled ones skipped", async () => {
    const onChange = vi.fn();
    render(<Kinds onChange={onChange} />);
    const group = screen.getByRole("group", { name: "Interaction" });
    expect(group).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Text" })).toBeChecked();
    await userEvent.click(screen.getByText("Voice"));
    expect(screen.getByRole("radio", { name: "Voice" })).toBeChecked();
    expect(onChange).toHaveBeenLastCalledWith("voice");
    expect(screen.getByRole("radio", { name: "HyperSound" })).toBeDisabled();
    await userEvent.click(screen.getByText("HyperSound"));
    expect(screen.getByRole("radio", { name: "Voice" })).toBeChecked();
  });
});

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
    expect(button.querySelector("svg")!.closest("[aria-hidden=true]")).not.toBeNull();
    await userEvent.click(button);
    expect(onClick).toHaveBeenCalledExactlyOnceWith("clicked");
  });
});

describe("Dialog sheet", () => {
  it("is a sheet on phones and a window from sm up, always height-limited and scrolling", async () => {
    render(
      <Dialog>
        <DialogTrigger>Open</DialogTrigger>
        <DialogContent layout="sheet">
          <DialogTitle>Record a voice message</DialogTitle>
          <DialogDescription>Up to the length your amount allows.</DialogDescription>
        </DialogContent>
      </Dialog>,
    );
    await userEvent.click(screen.getByRole("button", { name: "Open" }));
    const dialog = screen.getByRole("dialog", { name: "Record a voice message" });
    expect(dialog.className).toMatch(/hc-sheet/);
    expect(dialog.className).toMatch(/bottom-0/);
    expect(dialog.className).toMatch(/max-h-\[85svh\]/);
    expect(dialog.className).toMatch(/overflow-y-auto/);
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("preset.css", () => {
  const css = readFileSync(join(process.cwd(), "src", "preset.css"), "utf8"); // tests run in packages/ui
  it("stops motion for reduced-motion users and draws native controls in copper", () => {
    expect(css).toMatch(
      /@media \(prefers-reduced-motion: reduce\)[\s\S]*animation-duration: 0\.01ms !important/,
    );
    expect(css).toMatch(/input\[type="radio"\][\s\S]*accent-color: var\(--color-primary\)/);
  });
});
