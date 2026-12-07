"use client";

import * as React from "react";

import { api } from "@/lib/api";
import {
  isKnowledgeBundleTransferPending,
  normalizedKnowledgeBundleStatus,
} from "@/lib/knowledge-bundle";
import type { KnowledgeBundleTransfer } from "@/lib/types";

export const KNOWLEDGE_BUNDLE_POLL_INTERVAL_MS = 1200;

export function useKnowledgeBundleTransferPolling({
  open,
  transfer,
  onTransfer,
  onError,
}: {
  open: boolean;
  transfer: KnowledgeBundleTransfer | null;
  onTransfer: (transfer: KnowledgeBundleTransfer) => void;
  onError: (error: unknown | null) => void;
}) {
  const transferId = transfer?.id;
  const status = transfer ? normalizedKnowledgeBundleStatus(transfer.status) : undefined;

  React.useEffect(() => {
    if (!open || !transferId || !status || !isKnowledgeBundleTransferPending(status)) return;
    let cancelled = false;
    let timer: number | undefined;

    const poll = async () => {
      try {
        const next = await api.getKnowledgeBundleTransfer(transferId);
        if (cancelled) return;
        onError(null);
        onTransfer(next);
        const nextStatus = normalizedKnowledgeBundleStatus(next.status);
        if (isKnowledgeBundleTransferPending(nextStatus) && nextStatus === status) {
          timer = window.setTimeout(poll, KNOWLEDGE_BUNDLE_POLL_INTERVAL_MS);
        }
      } catch (error) {
        if (cancelled) return;
        onError(error);
        timer = window.setTimeout(poll, KNOWLEDGE_BUNDLE_POLL_INTERVAL_MS * 2);
      }
    };

    timer = window.setTimeout(poll, KNOWLEDGE_BUNDLE_POLL_INTERVAL_MS);
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [onError, onTransfer, open, status, transferId]);
}
