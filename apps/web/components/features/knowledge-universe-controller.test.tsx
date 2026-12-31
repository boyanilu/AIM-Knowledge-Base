// @vitest-environment jsdom
import * as React from "react";
import { createRoot, type Root } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api, ApiError } from "@/lib/api";
import type { UniverseGraphPatch, UniverseManifest, UniverseTimelineSlice } from "@/lib/types";
import { dispatchUniverseReset } from "@/lib/universe-events";
import { updateStoredUniverseViewPreferences } from "@/lib/universe-view-preferences";
import messages from "@/messages/zh-CN.json";
import { KnowledgeUniverse } from "./knowledge-universe";
import type { UniverseSceneHandle, UniverseSceneProps } from "./universe-scene-contract";

let root: Root;
let scene: UniverseSceneProps;
const focusOverview = vi.fn();
const unlock = vi.fn();

vi.mock("./universe-scene", async () => {
  const { forwardRef, useImperativeHandle } = await import("react");
  return {
    universeSourceAccent: () => "#5533ee",
    UniverseScene: forwardRef<UniverseSceneHandle, UniverseSceneProps>(function Scene(props, ref) {
      scene = props;
      useImperativeHandle(ref, () => ({
        focusOverview, unlockNode: unlock, focusResult: vi.fn(), focusSource: vi.fn(),
        lockNode: vi.fn(), clearSelection: vi.fn(), resetOverview: vi.fn(), focusNode: vi.fn(),
        prepareExplorationRestore: vi.fn(), captureExplorationView: () => null,
        restoreExplorationView: vi.fn(), returnToSourceOrigin: () => "moved" as const,
        moveTimeline: vi.fn(), pause: vi.fn(), resume: vi.fn(),
      }), []);
      return null;
    }),
  };
});

const snapshot = { source_id: "S", source_revision: "v1", snapshot_id: "snap1", as_of: "2026-01-01T00:00:00Z" };
const manifest: UniverseManifest = {
  status: "building", stale: true, version: "v1", as_of: snapshot.as_of, bounds: {}, counts: { events: 1 },
  partitions: [{
    kind: "source", id: "p", source_id: "S", parent_id: null, key: "S", label: "S",
    x: 0, y: 0, z: 0, radius: 100, density: 1, importance: 1,
    event_count: 1, entity_count: 1, relation_count: 1, node_count: 2, time_buckets: [],
  }],
  policy: {
    source_limit: 100, timeline_event_page_size: 20, event_entity_limit: 8,
    lod_orbit_px: 70, lod_near_px: 100, lod_deep_px: 150, lod_hysteresis_px: 4, lod_debounce_ms: 70,
    proxy_budget_desktop: 100, proxy_budget_mobile: 80, node_budget_desktop: 700, node_budget_mobile: 520,
    edge_budget_desktop: 1000, edge_budget_mobile: 720,
  },
};

function event(ordinal: number) {
  const id = `e${ordinal}`;
  return {
    id, label: id, kind: "event" as const, source_id: "S", category: "event", description: "",
    start_time: snapshot.as_of, state: "active" as const, chunk_id: null, importance: 1, related_count: 1,
  };
}

function page(request: Parameters<typeof api.universeTimeline>[0], total = 2): UniverseTimelineSlice {
  const start = Number(request.cursor?.slice(1) ?? 0);
  const count = Math.min(total - start, request.limit ?? 20);
  const bundles = Array.from({ length: count }, (_, i) => {
    const ordinal = start + i;
    return {
      ordinal, bundle_id: "b" + ordinal, event: event(ordinal), nodes: [], relations: [],
      neighbor_page: { total_unique: 1, returned_unique: 0, complete: false, next_cursor: "expand" },
      cursor_before: ordinal ? "N" + ordinal : null,
      cursor_after: ordinal + 1 < total ? "C" + (ordinal + 1) : null,
    };
  });
  const older = bundles.at(-1)!.cursor_after;
  const newer = bundles[0].cursor_before;
  const direction = request.direction ?? "older";
  return {
    ...snapshot, epoch: request.epoch, schema_version: 3, request_cursor: request.cursor ?? null,
    request_direction: direction, page_id: "p" + start, total_events: total, bundles,
    page: {
      direction, returned_bundles: count, returned_unique_nodes: count, returned_relations: 0,
      has_older: !!older, older_cursor: older, has_newer: !!newer, newer_cursor: newer,
      has_more: !!older, next_cursor: older,
    },
  };
}

const wheel = () => scene.onSourceWheel?.("S");
const node = (id: string) => scene.data.nodes.find((n) => n.rawId === id)!;
const tick = (ms: number) => React.act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const render = (interactive = true) => React.act(async () => root.render(
  <NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="UTC">
    <KnowledgeUniverse interactive={interactive} />
  </NextIntlClientProvider>,
));

beforeEach(async () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("WebGL2RenderingContext", class {});
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} unobserve() {} });
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(1280);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(800);
  vi.spyOn(api, "universeManifest").mockImplementation(async () => structuredClone(manifest));
  vi.spyOn(api, "universeTimeline").mockImplementation(async (request) => page(request));
  updateStoredUniverseViewPreferences({ temporalPageSize: 20, eventWindowSize: 20, temporalPrefetchPages: 0 });
  root = createRoot(document.body.appendChild(document.createElement("div")));
  await render();
  await tick(50);
});

afterEach(async () => {
  await React.act(async () => root.unmount());
  document.body.replaceChildren();
  localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it("keeps selection on a same-version poll and counts the loaded snapshot", async () => {
  await React.act(async () => wheel());
  await React.act(async () => scene.onViewChange({ mode: "detail", sourceId: "S", progress: 1 }));
  expect(document.querySelector('[data-tone="event"]')?.parentElement?.dataset).toMatchObject({
    loaded: "2", total: "2",
  });
  expect(document.body.textContent).toContain("共查询 2 个事件");
  await React.act(async () => scene.onNodeClick(node("e0")));
  focusOverview.mockClear();
  unlock.mockClear();
  await tick(1600);
  expect(api.universeManifest).toHaveBeenCalledTimes(2);
  expect(scene.selectedId).toBe("S:event:e0");
  expect(focusOverview).not.toHaveBeenCalled();
  expect(unlock).not.toHaveBeenCalled();
});

it.each(["timeout", "suspend"])("retries an empty session once after %s", async (cause) => {
  const timeline = vi.mocked(api.universeTimeline);
  if (cause === "timeout") {
    timeline.mockRejectedValueOnce(new ApiError(504, "timeout", "timeout"));
  } else {
    timeline.mockImplementationOnce((_, signal) => new Promise((_, reject) => {
      signal!.addEventListener("abort", () => reject(new ApiError(0, "aborted", "aborted")));
    }));
  }
  await React.act(async () => wheel());
  if (cause === "suspend") {
    await render(false);
    await React.act(async () => { dispatchUniverseReset("explore-home"); });
    await render();
  }
  await React.act(async () => { wheel(); wheel(); });
  expect(timeline).toHaveBeenCalledTimes(2);
  expect(node("e1")).toBeDefined();
  await React.act(async () => wheel());
  expect(timeline).toHaveBeenCalledTimes(2);
});

it.each(["page", "conflict"])("ignores late %s after returning to the origin and permits a retry", async (reply) => {
  const timeline = vi.mocked(api.universeTimeline);
  timeline.mockImplementation(async (request) => page(request, 40));
  await React.act(async () => wheel());
  const late = Promise.withResolvers<UniverseTimelineSlice>();
  timeline.mockReturnValueOnce(late.promise);
  const next = () => scene.onTimelineIntent("next");
  let result: ReturnType<typeof next> | undefined;
  await React.act(async () => { result = next(); });
  const loading = messages.KnowledgeUniverse.timeline.loading;
  expect(document.body.textContent).toContain(loading);
  await React.act(async () => scene.onBackRequest?.());
  expect(document.body.textContent).not.toContain(loading);
  const [request, signal] = timeline.mock.calls[1];
  expect(signal?.aborted).toBe(true);
  await React.act(async () => {
    if (reply === "conflict") late.reject(new ApiError(409, "snapshot_changed", "changed"));
    else late.resolve(page(request, 40));
  });
  await tick(20);
  expect(await result).toBe("blocked");
  expect(document.body.textContent).not.toContain(loading);
  expect(timeline).toHaveBeenCalledTimes(2);
  expect(node("e0")).toBeDefined();
  await React.act(async () => { expect(await next()).toBe("advanced"); });
  expect(node("e20")).toBeDefined();
  expect(timeline.mock.calls.map(([request]) => request.cursor)).toEqual([null, "C20", "C20"]);
});

it("keeps a newer expansion notice when cancelling a pending timeline page", async () => {
  const timeline = vi.mocked(api.universeTimeline);
  timeline.mockImplementation(async (request) => page(request, 40));
  await React.act(async () => wheel());
  const late = Promise.withResolvers<UniverseTimelineSlice>();
  timeline.mockReturnValueOnce(late.promise);
  await React.act(async () => { void scene.onTimelineIntent("next"); });
  const notice = "Expansion temporarily unavailable";
  vi.spyOn(api, "universeExpand").mockRejectedValueOnce(new ApiError(503, "unavailable", notice));
  await React.act(async () => scene.onExploreMore?.(node("e0")));
  expect(document.body.textContent).toContain(notice);
  await React.act(async () => scene.onBackRequest?.());
  const [request, signal] = timeline.mock.calls[1];
  expect(signal?.aborted).toBe(true);
  await React.act(async () => late.resolve(page(request, 40)));
  expect(document.body.textContent).toContain(notice);
});

it.each([true, false])("follows the original expansion only on success (%s)", async (succeeds) => {
  await React.act(async () => wheel());
  const pending = Promise.withResolvers<UniverseGraphPatch>();
  const expand = vi.spyOn(api, "universeExpand").mockReturnValueOnce(pending.promise);
  await React.act(async () => {
    updateStoredUniverseViewPreferences({ entityTypes: ["材料"] });
    window.dispatchEvent(new StorageEvent("storage"));
  });
  await React.act(async () => scene.onNodeClick(node("e0")));
  await React.act(async () => scene.onExploreMore?.(node("e0")));
  await React.act(async () => {
    scene.onNodeClick(node("e1"));
    updateStoredUniverseViewPreferences({ entityTypes: null });
    window.dispatchEvent(new StorageEvent("storage"));
  });
  expect(scene.selectedId).toBe("S:event:e1");
  if (!succeeds) {
    await React.act(async () => pending.reject(new ApiError(503, "unavailable", "unavailable")));
    expect(scene.selectedId).toBe("S:event:e1");
    expect(scene.strategy).toBe("exploration");
    return;
  }
  const [request] = expand.mock.calls[0];
  await React.act(async () => pending.resolve({
    ...snapshot, epoch: request.epoch, request_cursor: request.cursor ?? null, schema_version: 2,
    page_id: "expand", bundle_id: "expanded", anchor: event(0),
    nodes: [{ ...event(0), id: "X", label: "X", kind: "entity", start_time: null, category: "设备", related_count: 2 }],
    relations: [{ source_id: "S", from_id: "e0", to_id: "X", kind: "mentions", weight: 1, description: "" }],
    page: { returned: 1, has_more: false, next_cursor: null },
  }));
  expect(scene.strategy).toBe("accumulation");
  expect(node("e0")).toBeDefined();
  expect(node("e1")).toBeUndefined();
  expect(node("X")).toBeDefined();
  expect(scene.data.links).toHaveLength(1);
  expand.mockRejectedValueOnce(new ApiError(409, "snapshot_changed", "changed"));
  await React.act(async () => scene.onExploreMore?.(node("X")));
  await tick(20);
  expect(api.universeTimeline).toHaveBeenCalledTimes(1);
  expect(node("X")).toBeDefined();
  expect(scene.data.links).toHaveLength(1);
  const notice = Array.from(document.querySelectorAll('[role="status"]'))
    .find((item) => item.textContent === messages.KnowledgeUniverse.accumulation.snapshotChanged);
  expect(document.querySelector("[data-universe-context-return]")).not.toBeNull();
  expect(notice?.classList.contains("bottom-20")).toBe(true);
  expand.mockRejectedValueOnce(new ApiError(503, "unavailable", "unavailable"));
  await React.act(async () => scene.onExploreMore?.(node("X")));
  expect(expand.mock.calls.map(([request]) => request.snapshot_id)).toEqual(["snap1", "snap1", null]);
});
