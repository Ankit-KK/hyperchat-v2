// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SmokeyBackground } from "./smokey-background";

const observers: { disconnect: ReturnType<typeof vi.fn> }[] = [];
class Observer {
  disconnect = vi.fn();
  constructor() {
    observers.push(this);
  }
  observe() {}
}
const reduced = false;
const listeners = new Set<string>();

beforeEach(() => {
  observers.length = 0;
  vi.stubGlobal("IntersectionObserver", Observer);
  vi.stubGlobal("ResizeObserver", Observer);
  vi.stubGlobal(
    "requestAnimationFrame",
    vi.fn(() => 7),
  );
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  vi.stubGlobal("matchMedia", () => ({
    matches: reduced,
    addEventListener: (t: string) => listeners.add(`media:${t}`),
    removeEventListener: (t: string) => listeners.delete(`media:${t}`),
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** A WebGL stand-in: every method is a recorded no-op; links succeed. */
function fakeGl() {
  const calls: string[] = [];
  const loseContext = vi.fn();
  const gl = new Proxy({} as Record<string, unknown>, {
    get: (_, key: string) => {
      if (key === "getProgramParameter") return () => true;
      if (key === "getExtension") return () => ({ loseContext });
      if (/^[A-Z_]+$/.test(key)) return 1;
      return () => {
        calls.push(key);
        return {};
      };
    },
  });
  return { gl, calls, loseContext };
}

describe("the smoke background", () => {
  it("draws nothing without WebGL, stays hidden from assistive technology, and never throws", () => {
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    const { container } = render(<SmokeyBackground />);
    const canvas = container.querySelector("canvas")!;
    expect(canvas.getAttribute("aria-hidden")).toBe("true");
    expect(observers).toHaveLength(0); // nothing started
  });

  it("releases everything on unmount but keeps the context: frames, observers, listeners, GL objects", () => {
    const { gl, calls, loseContext } = fakeGl();
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(gl as unknown as RenderingContext);
    const removed = vi.spyOn(document, "removeEventListener");
    const view = render(<SmokeyBackground />);
    expect(observers).toHaveLength(2);
    view.unmount();
    expect(cancelAnimationFrame).toHaveBeenCalled();
    observers.forEach((o) => expect(o.disconnect).toHaveBeenCalled());
    expect(removed).toHaveBeenCalledWith("visibilitychange", expect.any(Function));
    expect(listeners.has("media:change")).toBe(false);
    expect(calls).toEqual(expect.arrayContaining(["deleteBuffer", "deleteShader", "deleteProgram"]));
    expect(loseContext).not.toHaveBeenCalled(); // a lost context would leave a re-run effect with nothing to draw
  });

  it("draws again when React runs the effect twice on the same canvas (Strict Mode)", () => {
    const { gl, calls } = fakeGl();
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(gl as unknown as RenderingContext);
    const view = render(
      <StrictMode>
        <SmokeyBackground />
      </StrictMode>,
    );
    expect(observers).toHaveLength(4); // set up, cleaned up, set up again
    expect(observers.slice(0, 2).every((o) => o.disconnect.mock.calls.length === 1)).toBe(true);
    expect(observers.slice(2).every((o) => o.disconnect.mock.calls.length === 0)).toBe(true);
    expect(calls.filter((c) => c === "useProgram")).toHaveLength(2);
    view.unmount();
  });
});
