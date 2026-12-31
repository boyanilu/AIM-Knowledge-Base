/** @vitest-environment jsdom */
import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useDemoProcess, type DemoProcess, type DemoStage } from "./use-demo-process";

const stages: readonly DemoStage[] = Array.from({ length: 5 }, (_, index) => ({
  title: `Stage ${index + 1}`,
  detail: `Details ${index + 1}`,
}));

let container: HTMLDivElement;
let root: Root | null;
let process: DemoProcess;

function Harness({ durationMs, inputStages = stages }: { durationMs?: number; inputStages?: readonly DemoStage[] }) {
  process = useDemoProcess({ stages: inputStages, durationMs });
  return <span>{process.status}</span>;
}

async function mount(durationMs?: number, inputStages = stages) {
  await act(async () => {
    root!.render(<Harness durationMs={durationMs} inputStages={inputStages} />);
  });
}

async function advance(milliseconds: number) {
  await act(async () => {
    vi.advanceTimersByTime(milliseconds);
  });
}

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "performance"] });
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  if (root)
    await act(async () => {
      root!.unmount();
    });
  root = null;
  container.remove();
  vi.useRealTimers();
});

describe("local demo process clock", () => {
  it("advances through five stages, completes at 100%, and releases its interval", async () => {
    await mount();
    expect(process.status).toBe("idle");
    expect(process.progress).toBe(0);
    expect(vi.getTimerCount()).toBe(0);

    await act(async () => {
      process.start();
    });
    expect(process.status).toBe("running");
    expect(process.stageIndex).toBe(0);
    await advance(4_000);
    expect(process.progress).toBe(20);
    expect(process.stageIndex).toBe(1);
    await advance(12_000);
    expect(process.stageIndex).toBe(4);
    expect(process.elapsedSeconds).toBe(16);
    await advance(4_000);
    expect(process.status).toBe("complete");
    expect(process.progress).toBe(100);
    expect(process.stageIndex).toBe(4);
    expect(vi.getTimerCount()).toBe(0);
    await advance(30_000);
    expect(process.elapsedSeconds).toBe(20);
  });

  it("pauses without consuming time and resumes the exact remaining duration", async () => {
    await mount();
    await act(async () => {
      process.start();
    });
    await advance(4_500);
    await act(async () => {
      process.pause();
    });
    expect(process.status).toBe("paused");
    expect(process.progress).toBe(22.5);
    expect(vi.getTimerCount()).toBe(0);
    await advance(60_000);
    expect(process.progress).toBe(22.5);
    await act(async () => {
      process.resume();
      process.resume();
    });
    expect(vi.getTimerCount()).toBe(1);
    await advance(15_400);
    expect(process.status).toBe("running");
    await advance(100);
    expect(process.status).toBe("complete");
    expect(process.elapsedSeconds).toBe(20);
  });

  it("ignores duplicate starts and preserves stable action callbacks across renders", async () => {
    await mount();
    const { start, pause, resume, reset } = process;
    await act(async () => {
      start();
      start();
    });
    expect(vi.getTimerCount()).toBe(1);
    await advance(2_000);
    await act(async () => {
      process.start();
    });
    expect(process.elapsedSeconds).toBe(2);
    expect([process.start, process.pause, process.resume, process.reset]).toEqual([start, pause, resume, reset]);
    await act(async () => {
      process.pause();
      process.start();
    });
    expect(process.status).toBe("paused");
    expect(process.elapsedSeconds).toBe(2);
  });

  it("resets a running or paused process without leaving stale ticks", async () => {
    await mount();
    await act(async () => {
      process.start();
    });
    await advance(6_000);
    await act(async () => {
      process.reset();
    });
    expect(vi.getTimerCount()).toBe(0);
    await advance(30_000);
    expect(process.status).toBe("idle");
    expect(process.progress).toBe(0);
    expect(process.elapsedSeconds).toBe(0);

    await act(async () => {
      process.start();
    });
    await advance(2_000);
    await act(async () => {
      process.pause();
      process.reset();
      process.resume();
    });
    expect(process.status).toBe("idle");
    expect(vi.getTimerCount()).toBe(0);
    await act(async () => {
      process.start();
    });
    await advance(20_000);
    expect(process.status).toBe("complete");
  });

  it("keeps each run's duration frozen while accepting new settings for a replay", async () => {
    await mount(20_000);
    await act(async () => {
      process.start();
    });
    await advance(2_000);
    await mount(5_000);
    await advance(3_000);
    expect(process.status).toBe("running");
    expect(process.progress).toBe(25);
    await advance(15_000);
    expect(process.status).toBe("complete");
    await act(async () => {
      process.start();
    });
    expect(process.progress).toBe(0);
    await advance(5_000);
    expect(process.status).toBe("complete");
    expect(process.elapsedSeconds).toBe(5);
  });

  it("cleans up on unmount", async () => {
    await mount();
    await act(async () => {
      process.start();
    });
    expect(vi.getTimerCount()).toBe(1);
    await act(async () => {
      root!.unmount();
    });
    root = null;
    expect(vi.getTimerCount()).toBe(0);
    await advance(30_000);
  });

  it.each([0, -100, Number.NaN, Number.POSITIVE_INFINITY])(
    "uses a finite default for invalid duration %s",
    async (duration) => {
      await mount(duration);
      await act(async () => {
        process.start();
      });
      await advance(10_000);
      expect(process.progress).toBe(50);
      await advance(10_000);
      expect(process.status).toBe("complete");
    },
  );

  it("does not start an empty stage list", async () => {
    await mount(undefined, []);
    await act(async () => {
      process.start();
      process.pause();
      process.resume();
    });
    expect(process.status).toBe("idle");
    expect(process.stageIndex).toBe(-1);
    expect(Number.isFinite(process.progress)).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
  });
});
