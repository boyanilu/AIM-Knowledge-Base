"use client";

import * as React from "react";

export type DemoStage = { title: string; detail: string };
export type DemoProcessStatus = "idle" | "running" | "paused" | "complete";
export type DemoProcess = {
  status: DemoProcessStatus;
  progress: number;
  stageIndex: number;
  elapsedSeconds: number;
  start: () => void;
  pause: () => void;
  resume: () => void;
  reset: () => void;
};

const DEFAULT_DURATION_MS = 20_000;
const UPDATE_INTERVAL_MS = 100;

/** A local presentation clock; it never starts a model or document request. */
export function useDemoProcess({
  stages,
  durationMs = DEFAULT_DURATION_MS,
}: {
  stages: readonly DemoStage[];
  durationMs?: number;
}): DemoProcess {
  const [snapshot, setSnapshot] = React.useState({
    status: "idle" as DemoProcessStatus,
    elapsedMs: 0,
    durationMs: DEFAULT_DURATION_MS,
    stageCount: stages.length,
  });
  const statusRef = React.useRef<DemoProcessStatus>("idle");
  const timerRef = React.useRef<ReturnType<typeof setInterval> | null>(null);
  const startedAtRef = React.useRef(0);
  const priorElapsedRef = React.useRef(0);
  const optionsRef = React.useRef({ durationMs, stageCount: stages.length });
  optionsRef.current = { durationMs, stageCount: stages.length };
  const runRef = React.useRef({ durationMs: DEFAULT_DURATION_MS, stageCount: stages.length });

  const stopTimer = React.useCallback(() => {
    if (timerRef.current !== null) {
      clearInterval(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const publish = React.useCallback((status: DemoProcessStatus, elapsedMs: number) => {
    statusRef.current = status;
    setSnapshot({ status, elapsedMs, ...runRef.current });
  }, []);

  const elapsedNow = React.useCallback(
    () =>
      Math.min(
        runRef.current.durationMs,
        priorElapsedRef.current + Math.max(0, performance.now() - startedAtRef.current),
      ),
    [],
  );

  const tick = React.useCallback(() => {
    if (statusRef.current !== "running") return;
    const elapsedMs = elapsedNow();
    if (elapsedMs >= runRef.current.durationMs) {
      stopTimer();
      publish("complete", runRef.current.durationMs);
      return;
    }
    publish("running", elapsedMs);
  }, [elapsedNow, publish, stopTimer]);

  const start = React.useCallback(() => {
    // A second click in the same event batch must not restart the clock.
    if (statusRef.current === "running" || statusRef.current === "paused") return;
    const options = optionsRef.current;
    if (options.stageCount === 0) return;
    runRef.current = {
      durationMs:
        Number.isFinite(options.durationMs) && options.durationMs > 0 ? options.durationMs : DEFAULT_DURATION_MS,
      stageCount: options.stageCount,
    };
    stopTimer();
    priorElapsedRef.current = 0;
    startedAtRef.current = performance.now();
    publish("running", 0);
    timerRef.current = setInterval(tick, UPDATE_INTERVAL_MS);
  }, [publish, stopTimer, tick]);

  const pause = React.useCallback(() => {
    if (statusRef.current !== "running") return;
    const elapsedMs = elapsedNow();
    priorElapsedRef.current = elapsedMs;
    stopTimer();
    publish(elapsedMs >= runRef.current.durationMs ? "complete" : "paused", elapsedMs);
  }, [elapsedNow, publish, stopTimer]);

  const resume = React.useCallback(() => {
    if (statusRef.current !== "paused") return;
    startedAtRef.current = performance.now();
    publish("running", priorElapsedRef.current);
    timerRef.current = setInterval(tick, UPDATE_INTERVAL_MS);
  }, [publish, tick]);

  const reset = React.useCallback(() => {
    stopTimer();
    priorElapsedRef.current = 0;
    publish("idle", 0);
  }, [publish, stopTimer]);

  React.useEffect(
    () => () => {
      statusRef.current = "idle";
      stopTimer();
    },
    [stopTimer],
  );

  const progress = Math.min(100, (snapshot.elapsedMs / snapshot.durationMs) * 100);
  const stageCount = snapshot.status === "idle" ? stages.length : snapshot.stageCount;
  const stageIndex = stageCount > 0 ? Math.min(stageCount - 1, Math.floor((progress / 100) * stageCount)) : -1;

  return {
    status: snapshot.status,
    progress,
    stageIndex,
    elapsedSeconds: Math.floor(snapshot.elapsedMs / 1000),
    start,
    pause,
    resume,
    reset,
  };
}
