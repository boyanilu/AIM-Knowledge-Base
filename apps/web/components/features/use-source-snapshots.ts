"use client";

import * as React from "react";
import { useTranslations } from "next-intl";
import { toast } from "sonner";

import { api, ApiError } from "@/lib/api";
import type { SnapshotOperation, Source, SourceSnapshot, SourceSnapshots } from "@/lib/types";

type SnapshotAction = () => Promise<SnapshotOperation | SourceSnapshot | void>;

function sourceChanged(source: Source, history: SourceSnapshots) {
  return source.snapshot_revision !== history.revision
    || source.active_snapshot_id !== history.active_snapshot_id
    || source.snapshot_count !== history.snapshots.length;
}

export function pendingSnapshot(operation?: SnapshotOperation | null) {
  return operation?.status === "queued" || operation?.status === "running";
}

/** Mounted with the source, so closing the dialog never abandons an accepted operation. */
export function useSourceSnapshots(
  source: Source,
  refresh: (options: { background: boolean }) => Promise<boolean>,
  onRestored: () => void,
) {
  const t = useTranslations("Snapshots");
  const [open, setOpen] = React.useState(false);
  const [history, setHistory] = React.useState<SourceSnapshots | null>(null);
  const [error, setError] = React.useState("");
  const [actionError, setActionError] = React.useState("");
  const [submitting, setSubmitting] = React.useState(false);
  const [request, reload] = React.useReducer((n: number) => n + 1, 0);
  const trackedId = React.useRef<string | null>(null);
  const lastRestored = React.useRef<string | null>(null);
  const syncRequired = React.useRef(false);
  const posting = React.useRef(false);
  const current = React.useRef({ source, refresh, onRestored, open, t });
  current.current = { source, refresh, onRestored, open, t };

  // Returning to a source mid-operation must resume tracking even before opening the dialog.
  React.useEffect(() => {
    if (source.snapshot_operation_id && source.snapshot_operation_id !== trackedId.current) {
      trackedId.current = source.snapshot_operation_id;
      reload();
    }
  }, [source.snapshot_operation_id]);

  const revision = history?.revision;
  React.useEffect(() => {
    if (open && revision !== undefined && (source.snapshot_revision ?? 0) > revision) reload();
  }, [open, source.snapshot_revision, revision]);

  React.useEffect(() => {
    if (!request || submitting) return;
    let cancelled = false;
    let timer: number;
    let pollDelay = 150;
    let retryDelay = 300;
    let previousProgress = 0;
    async function read() {
      try {
        const next = await api.listSourceSnapshots(source.id);
        if (cancelled) return;
        setHistory(next);
        setError("");
        const op = next.operation;
        if (op && pendingSnapshot(op)) {
          trackedId.current = op.id;
          retryDelay = 300;
          // Poll more closely for a short switch and once as the last stage
          // starts. Long-running work and hidden tabs back off to two seconds.
          const finishing = previousProgress < 0.8 && op.progress >= 0.8;
          timer = window.setTimeout(read, document.hidden ? 2000 : finishing ? 150 : pollDelay);
          previousProgress = op.progress;
          pollDelay = Math.min(2000, Math.round(pollDelay * 1.5));
          return;
        }

        const completed = trackedId.current;
        trackedId.current = null;
        if (op && completed === op.id) {
          const { t } = current.current;
          if (op.status !== "succeeded") toast.error(op.error || t("actionFailed"));
          else toast.success(op.kind === "restore" ? t("restored") : t("created"));
        }
        // A lost POST response or a switch in another tab can skip the running state.
        if (
          op?.kind === "restore" && op.status === "succeeded" && op.id !== lastRestored.current
          && (completed === op.id || (next.active_snapshot_id === op.snapshot_id
            && current.current.source.active_snapshot_id !== op.snapshot_id))
        ) {
          lastRestored.current = op.id;
          current.current.onRestored();
        }
        if (completed || syncRequired.current || sourceChanged(current.current.source, next)) {
          // A failed/superseded source refresh must not consume the completion signal.
          syncRequired.current = true;
          const applied = await current.current.refresh({ background: true });
          if (cancelled) return;
          if (applied === false) throw new Error(current.current.t("syncFailed"));
          syncRequired.current = false;
        }
        // Processing can end in failure without advancing the published revision.
        if (next.busy_count && current.current.open) {
          timer = window.setTimeout(() => { if (current.current.open) void read(); }, 4000);
        }
      } catch (reason) {
        if (cancelled) return;
        setError(reason instanceof Error ? reason.message : current.current.t("loadFailed"));
        if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) {
          if (reason.status === 404) void current.current.refresh({ background: true });
          return;
        }
        if (trackedId.current || syncRequired.current) {
          // A single lost receipt should not add seconds to a local switch.
          // Repeated failures and background tabs stay at a lower request rate.
          timer = window.setTimeout(read, document.hidden ? 2000 : retryDelay);
          retryDelay = Math.min(2000, retryDelay * 2);
        }
      }
    }
    void read();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [request, source.id, submitting]);

  function onOpenChange(next: boolean) {
    setOpen(next);
    setActionError("");
    if (next && !trackedId.current && !posting.current) {
      setHistory(null);
      setError("");
      reload();
    }
  }

  async function submit(action: SnapshotAction) {
    if (posting.current || trackedId.current) return false;
    posting.current = true;
    setActionError("");
    setSubmitting(true);
    try {
      const result = await action();
      if (result && "kind" in result) {
        // Keep the receipt even if the very first status request fails or the job is already done.
        trackedId.current = result.id;
        setHistory((old) => old && { ...old, operation: result });
      } else if (!result) {
        syncRequired.current = true;
      }
      return true;
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : t("actionFailed");
      if (current.current.open) setActionError(message);
      else toast.error(message);
      // A failed write can already be committed, including a delete awaiting file cleanup.
      if (reason instanceof ApiError && (!reason.status || reason.status >= 500)) syncRequired.current = true;
      return false;
    } finally {
      posting.current = false;
      setSubmitting(false);
      reload();
    }
  }

  const pending = pendingSnapshot(history?.operation)
    || Boolean(source.snapshot_operation_id && source.snapshot_operation_id !== history?.operation?.id);
  function retryRead() {
    setActionError("");
    reload();
  }

  return { open, onOpenChange, history, pending, submitting, error, actionError, reload: retryRead, submit };
}
