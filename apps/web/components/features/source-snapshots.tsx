"use client";

import * as React from "react";
import { Check, ChevronDown, History, LoaderCircle, Pencil, Plus, RotateCcw, Trash2 } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Progress } from "@/components/ui/progress";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { clientErrorMessage } from "@/i18n/client-errors";
import { api } from "@/lib/api";
import { formatBytes, formatDateTime } from "@/lib/format";
import type { SnapshotOperation, Source, SourceSnapshot, SourceSnapshots } from "@/lib/types";
import { cn } from "@/lib/utils";
import { SnapshotComparison } from "./snapshot-comparison";
import { pendingSnapshot, useSourceSnapshots } from "./use-source-snapshots";

type CardAction = "compare" | "restore" | "edit" | "delete";
type Panel = { kind: "create" } | { kind: CardAction; id: string } | null;
type Submit = ReturnType<typeof useSourceSnapshots>["submit"];

function SnapshotForm({ history, snapshot, disabled, submit, onCancel }: {
  history: SourceSnapshots;
  snapshot?: SourceSnapshot;
  disabled: boolean;
  submit: Submit;
  onCancel: () => void;
}) {
  const t = useTranslations("Snapshots");
  const id = React.useId();
  const [name, setName] = React.useState(snapshot?.name ?? "");
  const [note, setNote] = React.useState(snapshot?.note ?? "");
  const [vectors, setVectors] = React.useState(true);
  const save = (event: React.FormEvent) => {
    event.preventDefault();
    if (disabled) return;
    const fields = { name: name.trim() || snapshot?.name || "", note: note.trim() };
    void submit(() => snapshot
      ? api.updateSourceSnapshot(history.source_id, snapshot.id, fields)
      : api.createSourceSnapshot(history.source_id, {
        ...fields, include_vectors: vectors, expected_revision: history.revision,
      }),
    );
  };
  return (
    <form className="space-y-3 rounded-lg border bg-muted/30 p-3.5" onSubmit={save}>
      <div className="space-y-1.5">
        <Label htmlFor={id}>{t("name")}</Label>
        <Input
          autoFocus id={id} maxLength={100} value={name} disabled={disabled}
          placeholder={snapshot?.name ?? t("namePlaceholder")} onChange={(event) => setName(event.target.value)}
        />
      </div>
      <div className="space-y-1.5">
        <Label htmlFor={id + "-note"}>{t("note")}</Label>
        <Textarea
          id={id + "-note"} className="min-h-16 resize-y" rows={2} maxLength={2000} value={note}
          disabled={disabled} placeholder={t("notePlaceholder")} onChange={(event) => setNote(event.target.value)}
        />
      </div>
      {!snapshot && (
        <div className="flex items-start justify-between gap-4">
          <div>
            <Label htmlFor={id + "-vectors"}>{t("includeVectors")}</Label>
            <p className="mt-1 text-xs text-muted-foreground">{t("includeVectorsHint")}</p>
          </div>
          <Switch id={id + "-vectors"} checked={vectors} disabled={disabled} onCheckedChange={setVectors} />
        </div>
      )}
      <div className="flex flex-wrap items-center justify-end gap-2">
        {!snapshot && (
          <div className="mr-auto text-xs text-muted-foreground">
            {t("ready", { count: history.ready_count })}
            {history.excluded_count > 0 && <p>{t("excluded", { count: history.excluded_count })}</p>}
          </div>
        )}
        <Button type="button" size="sm" variant="ghost" onClick={onCancel}>{t("cancel")}</Button>
        <Button type="submit" size="sm" disabled={disabled}>{snapshot ? t("saveChanges") : t("save")}</Button>
      </div>
    </form>
  );
}

function SnapshotStatus({ operation }: { operation: SnapshotOperation }) {
  const t = useTranslations("Snapshots");
  if (pendingSnapshot(operation)) {
    const percent = Math.round(operation.progress * 100);
    return (
      <div role="status" className="space-y-1.5 text-xs">
        <div className="flex justify-between gap-2 font-medium">
          {operation.status === "queued" ? t("queued") : t(operation.kind === "create" ? "saving" : "restoring")}
          <span className="tabular-nums">{percent}%</span>
        </div>
        <Progress value={percent} className="h-1.5" />
        <p className="text-muted-foreground">{t("background")}</p>
      </div>
    );
  }
  if (operation.status !== "succeeded") {
    return <p role="alert" className="max-h-20 overflow-y-auto break-words text-xs text-destructive">{operation.error || t("actionFailed")}</p>;
  }
  const ms = operation.elapsed_ms;
  if (ms === null) return null;
  return (
    <p role="status" className="text-xs text-muted-foreground">
      {t(operation.kind === "create" ? "savedTime" : "restoredTime", {
        duration: ms < 1000 ? t("ms", { value: ms }) : t("seconds", { value: ms / 1000 }),
      })}
    </p>
  );
}

function SnapshotCard({
  snapshot, history, timezone, action, setAction, submit, disabled, reload,
}: {
  snapshot: SourceSnapshot;
  history: SourceSnapshots;
  timezone: string;
  action: CardAction | null;
  setAction: (action: CardAction | null) => void;
  submit: Submit;
  disabled: boolean;
  reload: () => void;
}) {
  const t = useTranslations("Snapshots");
  const locale = useLocale();
  const active = snapshot.id === history.active_snapshot_id;
  const cancel = () => setAction(null);
  const toggle = (value: CardAction) => setAction(action === value ? null : value);

  if (action === "edit") {
    return <SnapshotForm {...{ snapshot, history, disabled, submit }} onCancel={cancel} />;
  }
  return (
    <article className="rounded-lg border bg-card p-3.5 text-xs" aria-label={snapshot.name}>
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0 space-y-1.5 sm:flex-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <h4 className="min-w-0 break-words text-sm font-semibold">{snapshot.name}</h4>
            {active && <Badge variant="default" className="gap-1 text-[11px]"><Check />{t("active")}</Badge>}
            <Badge variant="outline" className="text-[11px]">{t(snapshot.includes_vectors ? "vectors" : "noVectors")}</Badge>
          </div>
          <p className="tabular-nums text-muted-foreground">
            <time dateTime={snapshot.created_at}>{formatDateTime(snapshot.created_at, timezone, locale)}</time>
            {" · "}{formatBytes(snapshot.size_bytes, locale)}
          </p>
        </div>
        <div className="flex items-center gap-0.5">
          <Button
            size="sm" variant="outline" className="mr-1 gap-1.5 px-2.5 text-xs [&_svg]:size-3.5"
            disabled={disabled || active} aria-expanded={action === "restore"}
            onClick={() => toggle("restore")}
          >
            <RotateCcw />{t("restore")}
          </Button>
          <Button
            size="icon" variant="ghost" className="size-8 text-muted-foreground [&_svg]:size-3.5"
            aria-label={t("edit")} title={t("edit")} disabled={disabled} onClick={() => toggle("edit")}
          >
            <Pencil />
          </Button>
          <Button
            size="icon" variant="ghost" className="size-8 text-muted-foreground hover:text-destructive [&_svg]:size-3.5"
            aria-label={t("delete")} title={t("delete")} disabled={disabled} onClick={() => toggle("delete")}
          >
            <Trash2 />
          </Button>
        </div>
      </div>
      {snapshot.note && (
        <p className="mt-2.5 max-h-24 overflow-y-auto whitespace-pre-wrap break-words leading-5">{snapshot.note}</p>
      )}
      <div className="mt-2.5 space-y-1 break-words text-muted-foreground">
        <p>{t("stats", { documents: snapshot.document_count, chunks: snapshot.chunk_count, events: snapshot.event_count })}</p>
        {snapshot.excluded_count > 0 && <p>{t("excluded", { count: snapshot.excluded_count })}</p>}
        <div className="flex flex-wrap gap-x-4 gap-y-1">
          {snapshot.extraction_models.length > 0 && (
            <span className="min-w-0">{t("extractors", { models: snapshot.extraction_models.join(", ") })}</span>
          )}
          {snapshot.embedding_model && (
            <span className="min-w-0">
              {t("embedding", { model: snapshot.embedding_model })}
              {snapshot.embedding_dimensions && <> ({t("dimensions", { dimensions: snapshot.embedding_dimensions })})</>}
            </span>
          )}
        </div>
      </div>
      <button
        type="button"
        className="mt-1.5 flex items-center gap-1.5 py-1 font-medium text-muted-foreground hover:text-foreground"
        aria-expanded={action === "compare"}
        onClick={() => toggle("compare")}
      >
        <ChevronDown className={cn("size-3.5", action === "compare" && "rotate-180")} />
        {action === "compare" ? t("collapse") : t("compare")}
      </button>
      {(action === "compare" || action === "restore") && (
        <SnapshotComparison
          sourceId={history.source_id}
          snapshotId={snapshot.id}
          revision={history.revision}
          currentCount={history.ready_count + history.excluded_count + history.busy_count}
          restoring={action === "restore"}
          disabled={disabled || active}
          onRestore={(revision) => void submit(() => api.restoreSourceSnapshot(history.source_id, snapshot.id, revision))}
          onCancel={cancel}
          onReload={reload}
        />
      )}
      {action === "delete" && (
        <div className="mt-3 space-y-1 rounded-md border border-destructive/30 bg-destructive/5 p-3 leading-5">
          <p className="break-words font-medium">{t("deleteTitle", { name: snapshot.name })}</p>
          <p>{t("deleteHint")} {active && t("unlink")}</p>
          <div className="flex justify-end gap-2 pt-1">
            <Button autoFocus size="sm" variant="ghost" onClick={cancel}>{t("cancel")}</Button>
            <Button
              size="sm" variant="destructive" disabled={disabled}
              onClick={() => void submit(() => api.deleteSourceSnapshot(history.source_id, snapshot.id))}
            >
              {t("confirmDelete")}
            </Button>
          </div>
        </div>
      )}
    </article>
  );
}

export function SourceSnapshotsButton({ source, timezone, refresh, onRestored }: {
  source: Source;
  timezone: string;
  refresh: (options: { background: boolean }) => Promise<boolean>;
  onRestored: () => void;
}) {
  const t = useTranslations("Snapshots");
  const common = useTranslations("Common");
  const locale = useLocale();
  const state = useSourceSnapshots(source, refresh, onRestored);
  const { open, history, pending, submitting, error, actionError, reload } = state;
  const [panel, setPanel] = React.useState<Panel>(null);
  const scroll = React.useRef<HTMLDivElement>(null);
  const count = open && history ? history.snapshots.length : source.snapshot_count ?? 0;
  const linked = open && history ? history.active_snapshot_id : source.active_snapshot_id;
  const disabled = submitting || pending || !!error || !!history?.busy_count;
  const incompleteImages = history?.incomplete_image_documents;
  const saveDisabled = disabled || !history?.ready_count || !!incompleteImages;
  const creating = panel?.kind === "create";
  const submit: Submit = async (action) => {
    const ok = await state.submit(action);
    if (ok) setPanel(null);
    return ok;
  };

  return (
    <Dialog open={open} onOpenChange={(next) => {
      if (!next) setPanel(null);
      state.onOpenChange(next);
    }}>
      <Tooltip>
        <TooltipTrigger asChild>
          <DialogTrigger asChild>
            <Button
              variant="outline" className="gap-1.5 px-2.5" aria-label={t("manage")}
              aria-description={[t("history", { count }), linked && t("linked")].filter(Boolean).join(" · ")}
              aria-busy={pending || submitting}
            >
              <span className="relative">
                {pending || submitting ? <LoaderCircle className="animate-spin" /> : <History />}
                {linked && <span className="absolute -right-0.5 -top-0.5 size-2 rounded-full bg-emerald-500 ring-1 ring-card" />}
              </span>
              {t("button")}
              <span className="rounded bg-muted px-1.5 text-xs tabular-nums">{count}</span>
            </Button>
          </DialogTrigger>
        </TooltipTrigger>
        <TooltipContent side="bottom">{t("manage")}{linked && <> · {t("linked")}</>}</TooltipContent>
      </Tooltip>
      <DialogContent
        className="flex max-h-[calc(100dvh-2rem)] w-[calc(100%-1.5rem)] max-w-2xl flex-col overflow-y-auto overscroll-contain p-4 sm:p-6"
        onEscapeKeyDown={(event) => {
          if (panel) { event.preventDefault(); setPanel(null); }
        }}
      >
        <DialogHeader className="shrink-0">
          <DialogTitle className="flex items-center gap-2 pr-6">
            <History className="size-4 shrink-0" />
            <span className="truncate">{t("manage")} · {source.name}</span>
          </DialogTitle>
          <DialogDescription className="text-xs leading-5">{t("description")}</DialogDescription>
        </DialogHeader>
        {(error || actionError) && (
          <div role="alert" className="flex shrink-0 items-center justify-between gap-3 text-xs text-destructive">
            <span className="max-h-20 min-w-0 overflow-y-auto break-words">{actionError || error}</span>
            {error && <Button size="sm" variant="outline" onClick={reload}>{t("retry")}</Button>}
          </div>
        )}
        {!history && !error && <Skeleton role="status" aria-label={common("loading")} className="h-36" />}
        {history && (
          <>
            <div className="shrink-0 space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                  <h3 className="text-sm font-medium">{t("history", { count })}</h3>
                  {count > 0 && <span className="text-xs text-muted-foreground">{t("usage", { size: formatBytes(history.total_bytes, locale) })}</span>}
                </div>
                <Button
                  size="sm" disabled={saveDisabled} aria-expanded={creating}
                  onClick={() => {
                    if (scroll.current) scroll.current.scrollTop = 0;
                    setPanel(creating ? null : { kind: "create" });
                  }}
                >
                  <Plus />{t("new")}
                </Button>
              </div>
              {history.operation && <SnapshotStatus operation={history.operation} />}
              {incompleteImages ? (
                <p role="status" className="max-h-20 overflow-y-auto break-words text-xs text-muted-foreground">
                  {clientErrorMessage("imageIndexIncomplete", { label: incompleteImages }, locale)}
                </p>
              ) : history.busy_count > 0 ? (
                <p className="text-xs text-muted-foreground">{t("busy", { count: history.busy_count })}</p>
              ) : !history.ready_count && (
                <p className="text-xs text-muted-foreground">{t("noReady")}</p>
              )}
            </div>
            <div ref={scroll} className="min-h-0 space-y-3 overflow-y-auto overscroll-contain pr-1 [@media(max-height:30rem)]:shrink-0">
              {creating && (
                <SnapshotForm
                  history={history} submit={submit} disabled={saveDisabled}
                  onCancel={() => setPanel(null)}
                />
              )}
              {!creating && count === 0 && (
                <div className="rounded-lg border border-dashed px-4 py-8 text-center">
                  <p className="text-sm font-medium">{t("empty")}</p>
                  <p className="mt-1 text-xs text-muted-foreground">{t("emptyHint")}</p>
                </div>
              )}
              {history.snapshots.map((snapshot) => (
                <SnapshotCard
                  key={snapshot.id} snapshot={snapshot} history={history} timezone={timezone}
                  disabled={disabled} submit={submit} reload={reload}
                  action={panel && panel.kind !== "create" && panel.id === snapshot.id ? panel.kind : null}
                  setAction={(kind) => setPanel(kind ? { kind, id: snapshot.id } : null)}
                />
              ))}
            </div>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}
