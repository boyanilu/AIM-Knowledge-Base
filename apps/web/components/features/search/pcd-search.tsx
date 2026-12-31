"use client";

import * as React from "react";
import { ArrowLeft, ArrowRight, ChevronDown, FileSearch, Loader2, Search } from "lucide-react";
import { useTranslations } from "next-intl";

import { Button } from "@/components/ui/button";
import { PcdOriginal, type PcdPreviewTarget } from "@/components/features/pcd-original";
import { Input } from "@/components/ui/input";
import { api, ApiError } from "@/lib/api";
import { generateUuidV4 } from "@/lib/uuid";
import type {
  PcdDocumentHit, PcdGrouping, PcdHit, PcdSearchRequest, PcdSearchResponse, PcdValueHit, Source,
} from "@/lib/types";

import type { SearchScope } from "./search-provider";

const selectClass = "h-9 w-full min-w-0 rounded-md border border-input bg-card px-2 text-sm text-foreground";
const labelClass = "flex min-w-0 flex-col gap-1.5 text-xs text-muted-foreground";
const sides = ["entry", "middle", "exit"] as const;
const pageSize = 10;

type Preview = (hit: PcdPreviewTarget) => void;

function ValueResult({ hit, unit, preview }: { hit: PcdValueHit; unit: string; preview: Preview }) {
  const t = useTranslations("Pcd");
  return (
    <article className="flex flex-wrap items-center justify-between gap-3 rounded-lg border bg-card p-4 text-sm shadow-soft">
      <div className="min-w-0 space-y-1">
        <h3 className="break-all font-mono font-semibold">{hit.value}{unit}</h3>
        <p className="text-xs text-muted-foreground">{t("found", { docs: hit.document_count, rows: hit.row_count })}</p>
      </div>
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <span className="break-all">{t("example")} · {hit.source_name} · {hit.code}</span>
        {hit.simulated && <span>{t("simulated")}</span>}
        {hit.method === "ocr" && <span className="text-amber-700 dark:text-amber-400">{t("ocr")}</span>}
        <Button type="button" size="sm" variant="outline" onClick={() => preview(hit)}>
          <FileSearch />{t("location", { page: hit.page, row: hit.row_no })}
        </Button>
      </div>
      {hit.outside_range && <p className="w-full text-xs text-amber-700 dark:text-amber-400">{t("range")}</p>}
    </article>
  );
}

function DocumentRows({ hit, preview }: { hit: PcdDocumentHit | PcdHit; preview: Preview }) {
  const t = useTranslations("Pcd");
  const rows = "rows" in hit ? hit.rows : [hit];
  const details = (
    <>
      {rows.map((row) => (
        <div key={row.row_no} className="flex flex-wrap items-center justify-between gap-3 border-t px-4 py-3">
          <div className="flex min-w-0 basis-full flex-wrap items-center gap-2 sm:flex-1">
            {row.layers.map((layer, i) => (
              <React.Fragment key={layer.side}>
                {i > 0 && <ArrowRight aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />}
                <div className="min-w-0">
                  <div className="text-[11px] text-muted-foreground">{t(layer.side)}</div>
                  <div className="break-all font-mono text-xs">{layer.material} · {layer.thickness_mm} mm</div>
                </div>
              </React.Fragment>
            ))}
          </div>
          <div className="sm:text-right">
            <div className="text-[11px] text-muted-foreground">{t("total")}</div>
            <span className="font-mono font-medium">{row.total_mm} mm</span>
          </div>
          <Button type="button" size="sm" variant="outline" onClick={() => preview({ ...hit, ...row })}>
            <FileSearch />
            {t("location", { page: hit.page, row: row.row_no })}
          </Button>
          {row.outside_range && <p className="w-full text-xs text-amber-700 dark:text-amber-400">{t("range")}</p>}
        </div>
      ))}
    </>
  );
  return (
    <article className="rounded-lg border bg-card text-sm shadow-soft">
      <div className="space-y-2 p-4">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="break-all font-mono text-sm font-semibold">{hit.code}</h3>
          <span className="rounded bg-muted px-1.5 py-0.5 text-xs">{t(hit.revision_state)}</span>
          {hit.simulated && <span className="text-xs text-muted-foreground">{t("simulated")}</span>}
          {hit.method === "ocr" && <span className="text-xs text-amber-700 dark:text-amber-400">{t("ocr")}</span>}
        </div>
        <div className="flex flex-wrap gap-x-5 gap-y-1 text-xs">
          <span className="break-all text-muted-foreground">{hit.source_name}</span>
          <span>{t("fastener")} <strong className="font-mono font-medium">{hit.fastener}</strong></span>
          <span>{t("device")} <strong className="font-mono font-medium">{hit.device}</strong></span>
        </div>
      </div>
      {"rows" in hit ? (
        <details className="group border-t">
          <summary className="flex cursor-pointer list-none flex-wrap items-center gap-x-3 gap-y-1 px-4 py-3 text-xs">
            <span className="font-medium">{t("matchedRows", { count: rows.length })}</span>
            <span className="min-w-0 break-words text-muted-foreground">{t("rowNo")} {rows.map(r => r.row_no).join(", ")}</span>
            {rows.some(row => row.outside_range) && (
              <span className="text-amber-700 dark:text-amber-400">{t("reviewRange")}</span>
            )}
            <span className="ml-auto flex items-center gap-1 text-primary">
              {t("rowDetails")}<ChevronDown className="size-3.5 group-open:rotate-180" />
            </span>
          </summary>
          {details}
        </details>
      ) : details}
      <details className="border-t px-4 py-2 text-xs text-muted-foreground">
        <summary className="cursor-pointer py-1">{t("refs")}</summary>
        <p className="my-2 break-words">{hit.drawings.join(" · ")}</p>
        <div className="grid gap-2 sm:grid-cols-3">
          {Object.entries(hit.references).map(([item, ref]) => (
            <div key={item}>{item} <span className="font-mono">{ref}</span></div>
          ))}
        </div>
        <p className="py-2">{t("refHint")}</p>
      </details>
    </article>
  );
}

interface Props {
  initialIdentifier: string;
  scope: SearchScope[];
  sources: Source[];
  onBack: () => void;
}

function IndexExisting({ sourceId, clear }: { sourceId?: string; clear: () => void }) {
  const t = useTranslations("Pcd");
  const [status, setStatus] = React.useState("");
  const [busy, setBusy] = React.useState(false);
  const [retryId, setRetryId] = React.useState<string | null>(null);
  const controller = React.useRef<AbortController | null>(null);
  React.useEffect(() => () => controller.current?.abort(), []);

  async function build(buildId: string | null) {
    if (!sourceId || busy) return;
    const request = new AbortController();
    controller.current = request;
    let after: string | null = null;
    const totals = { scanned: 0, indexed: 0, incomplete: 0 };
    setBusy(true);
    clear();
    try {
      // Revisit the scope on retry. The server verifies each publication
      // before reusing work committed after a previous response timed out.
      buildId ??= generateUuidV4();
      do {
        setStatus(t("indexing", totals));
        const batch = await api.indexPcd(sourceId, after, request.signal, buildId);
        if (request.signal.aborted) return;
        totals.scanned += batch.scanned;
        totals.indexed += batch.indexed;
        totals.incomplete += batch.incomplete;
        after = batch.next_id;
      } while (after);
      setRetryId(null);
      setStatus(t("built", totals));
    } catch (e) {
      if (!request.signal.aborted) {
        setRetryId(buildId);
        setStatus(e instanceof Error ? e.message : t("failed"));
      }
    } finally {
      if (!request.signal.aborted) setBusy(false);
    }
  }

  return (
    <details className="text-xs text-muted-foreground">
      <summary className="w-fit cursor-pointer">{t("build")}</summary>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <p className="mr-auto">{t("buildHint")}</p>
        <Button type="button" size="sm" variant="outline" disabled={!sourceId || busy} onClick={() => void build(retryId)}>
          {busy && <Loader2 className="animate-spin" />}{retryId ? t("retryIndex") : t("index")}
        </Button>
        {retryId && !busy && (
          <Button type="button" size="sm" variant="outline" onClick={() => void build(null)}>
            {t("restartIndex")}
          </Button>
        )}
        {status && <p role="status" className="w-full">{status}</p>}
      </div>
    </details>
  );
}

export function PcdSearch({ initialIdentifier, scope, sources, onBack }: Props) {
  const t = useTranslations("Pcd");
  const initialSource = scope.length ? "scoped" : "";
  const [selection, setSelection] = React.useState(initialSource);
  const sourceIds = selection === "scoped" ? scope.map((s) => s.id) : selection ? [selection] : undefined;
  const [count, setCount] = React.useState("");
  const [identifier, setIdentifier] = React.useState(initialIdentifier.trim());
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState("");
  const [result, setResult] = React.useState<PcdSearchResponse | null>(null);
  const [offset, setOffset] = React.useState(0);
  const [preview, setPreview] = React.useState<PcdPreviewTarget | null>(null);
  const request = React.useRef<AbortController | null>(null);
  const form = React.useRef<HTMLFormElement>(null);
  const list = React.useRef<HTMLDivElement>(null);
  React.useEffect(() => () => request.current?.abort(), []);

  function clearResults() {
    request.current?.abort();
    setResult(null);
    setError("");
    setBusy(false);
    setOffset(0);
  }

  async function submit(start = 0) {
    if (!form.current) return;
    const data = new FormData(form.current);
    data.delete("source");
    data.delete("layer_count");
    const filters: PcdSearchRequest = { source_ids: sourceIds, offset: start, page_size: pageSize };
    if (count) filters.layer_count = count === "2" ? 2 : 3;
    for (const [key, value] of data) {
      const text = String(value).trim();
      if (text) Object.assign(filters, { [key]: key === "row_no" ? Number(text) : text });
    }
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setError("");
    setBusy(true);
    try {
      const response = await api.searchPcd(filters, controller.signal);
      if (controller.signal.aborted) return;
      setResult(response);
      setOffset(start);
      if (start || offset) list.current?.scrollIntoView({ block: "start" });
    } catch (e) {
      if (controller.signal.aborted) return;
      setResult(null);
      setError(e instanceof ApiError && e.status === 422 ? t("invalid") : e instanceof Error ? e.message : t("failed"));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  const parameters: Record<Exclude<PcdGrouping, "document" | "row">, string> = {
    device: t("device"), fastener: t("fastener"), revision: t("revisionValue"), drawing: t("drawing"),
    item: t("item"), ref: t("ref"), layer_count: t("count"), material: t("material"),
    entry: t("materialLabel", { side: t("entry") }), middle: t("materialLabel", { side: t("middle") }),
    exit: t("materialLabel", { side: t("exit") }), thickness_mm: t("layerThickness"),
    entry_mm: t("thicknessLabel", { side: t("entry") }), middle_mm: t("thicknessLabel", { side: t("middle") }),
    exit_mm: t("thicknessLabel", { side: t("exit") }), total_mm: t("total"),
  };
  const parameter = result && result.group_by !== "document" && result.group_by !== "row"
    ? parameters[result.group_by] : null;

  return (
    <div data-pcd-search className="mx-auto flex w-full max-w-4xl flex-col gap-5">
      <header className="flex flex-wrap items-center justify-between gap-2">
        <h1 className="text-lg font-semibold">{t("title")}</h1>
        <Button type="button" variant="ghost" size="sm" onClick={onBack}>
          <ArrowLeft />{t("back")}
        </Button>
      </header>
      <form
        ref={form}
        onChange={clearResults}
        onReset={() => {
          setIdentifier("");
          setCount("");
          setSelection(initialSource);
          clearResults();
        }}
        onSubmit={(e) => { e.preventDefault(); void submit(); }}
        className="space-y-4 rounded-lg border bg-card p-4 shadow-soft"
      >
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-4">
          <label className={labelClass}>
            {t("source")}
            <select name="source" className={selectClass} value={selection} onChange={(e) => setSelection(e.target.value)}>
              <option value="">{t("visible")}</option>
              {scope.length > 0 && <option value="scoped">{scope.map((s) => s.name).join(" · ")}</option>}
              {sources.filter((s) => scope.length !== 1 || scope[0].id !== s.id).map((s) =>
                <option key={s.id} value={s.id}>{s.name}</option>
              )}
            </select>
          </label>
          <label className={`${labelClass} sm:col-span-2`}>
            {t("identifier")}
            <Input
              autoFocus name="identifier" value={identifier} onChange={(e) => setIdentifier(e.target.value)} maxLength={128}
              placeholder={t("placeholder")} className="text-foreground"
            />
          </label>
          <label className={labelClass}>
            {t("groupBy")}
            <select name="group_by" className={selectClass}>
              <option value="document">{t("documents")}</option>
              <option value="row">{t("rowDetails")}</option>
              <optgroup label={t("distinctValues")}>
                {Object.entries(parameters).map(([field, label]) =>
                  <option key={field} value={field}>{label}</option>
                )}
              </optgroup>
            </select>
          </label>
        </div>
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          {(["fastener", "device"] as const).map((name) => (
            <label key={name} className={labelClass}>
              {t(name)}
              <Input name={name} maxLength={128} className="text-foreground" />
            </label>
          ))}
          <label className={labelClass}>
            {t("revisionMode")}
            <select name="revision_mode" className={selectClass}>
              {(["all", "current", "historical", "unknown"] as const).map((v) =>
                <option key={v} value={v}>{t(v)}</option>
              )}
            </select>
          </label>
          <label className={labelClass}>
            {t("count")}
            <select name="layer_count" value={count} onChange={(e) => setCount(e.target.value)} className={selectClass}>
              <option value="">{t("any")}</option>
              <option value="2">{t("two")}</option>
              <option value="3">{t("three")}</option>
            </select>
          </label>
        </div>
        <div className="grid gap-3 border-t pt-4 sm:grid-cols-[1fr_1fr_1fr_0.65fr]">
          {sides.map((side) => (
            <fieldset key={side} disabled={side === "middle" && count === "2"} className="min-w-0 space-y-1.5 disabled:opacity-50">
              <legend className="text-xs text-muted-foreground">{t(side)}</legend>
              <div className="grid grid-cols-[1.5fr_1fr] gap-1.5 sm:grid-cols-1">
                <Input name={side} placeholder={t("material")} aria-label={t("materialLabel", { side: t(side) })} maxLength={128} />
                <Input
                  name={`${side}_mm`} inputMode="decimal" aria-label={t("thicknessLabel", { side: t(side) })}
                  placeholder={t("thickness")} pattern="[0-9]{1,5}([.][0-9]{1,3})?" title={t("precision")}
                />
              </div>
            </fieldset>
          ))}
          <label className={labelClass}>
            {t("total")} (mm)
            <Input
              name="total_mm" inputMode="decimal" pattern="[0-9]{1,5}([.][0-9]{1,3})?"
              title={t("precision")} className="text-foreground" placeholder="mm"
            />
          </label>
        </div>
        <details className="group">
          <summary className="flex w-fit cursor-pointer list-none items-center gap-1 text-xs text-muted-foreground">
            <ChevronDown className="size-3.5 transition-transform group-open:rotate-180" />{t("more")}
          </summary>
          <div className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-5">
            {(["drawing", "revision", "item", "ref"] as const).map((name) => (
              <label key={name} className={labelClass}>
                {t(name)}
                <Input name={name} maxLength={128} className="text-foreground" />
              </label>
            ))}
            <label className={labelClass}>
              {t("rowNo")}
              <Input name="row_no" type="number" min={1} max={999} step={1} className="text-foreground" />
            </label>
          </div>
        </details>
        <div className="flex flex-wrap items-center gap-2">
          <p className="mr-auto text-xs text-muted-foreground">{t("hint")}</p>
          <Button type="reset" variant="ghost" size="sm">{t("reset")}</Button>
          <Button type="submit" disabled={busy} size="sm">
            {busy ? <Loader2 className="animate-spin" /> : <Search />}{t("submit")}
          </Button>
        </div>
      </form>
      <IndexExisting
        key={sourceIds?.length === 1 ? sourceIds[0] : ""}
        sourceId={sourceIds?.length === 1 ? sourceIds[0] : undefined}
        clear={clearResults}
      />
      <div ref={list} className="space-y-3" aria-live="polite" aria-busy={busy}>
        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
        {busy && <p role="status" className="text-sm text-muted-foreground">{t("loading")}</p>}
        {result && (
          <>
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <h2 className="text-sm font-semibold">
                {parameter && <>{t("valueCount", { field: parameter, count: result.result_count })} · </>}
                {t("found", { docs: result.document_count, rows: result.row_count })}
              </h2>
              <span className="text-xs text-muted-foreground">{t("indexed", { count: result.indexed_documents })}</span>
            </div>
            {result.incomplete_documents > 0 && (
              <details className="text-sm text-amber-700 dark:text-amber-400">
                <summary className="cursor-pointer">{t("incomplete", { count: result.incomplete_documents })}</summary>
                <ul className="mt-2 space-y-1 break-all text-xs">
                  {result.issues.map((issue, i) => (
                    <li key={i}>
                      {issue.source_name} · {issue.filename} · {issue.rejected_rows.length
                        ? t("rejected", { rows: issue.rejected_rows.join(", ") })
                        : t("checkFile")}
                    </li>
                  ))}
                </ul>
                {result.incomplete_documents > result.issues.length && <p className="text-xs">{t("firstTen")}</p>}
              </details>
            )}
            {!result.hits.length && (
              <p className="rounded-lg border border-dashed p-6 text-center text-sm text-muted-foreground">
                {!result.indexed_documents ? t("noIndex") : parameter && result.row_count ? t("noValues") : t("empty")}
              </p>
            )}
            {result.hits.map(hit => "value" in hit ? (
              <ValueResult key={hit.value} hit={hit} preview={setPreview} unit={result.group_by.endsWith("_mm") ? " mm" : ""} />
            ) : (
              <DocumentRows key={"rows" in hit ? hit.index_id : `${hit.index_id}:${hit.row_no}`} hit={hit} preview={setPreview} />
            ))}
            {(offset > 0 || result.next_offset !== null) && (
              <div className="flex items-center justify-center gap-3">
                <Button size="sm" variant="outline" disabled={busy || offset === 0} onClick={() => void submit(offset - pageSize)}>
                  {t("previous")}
                </Button>
                <span className="text-xs">{offset / pageSize + 1} / {Math.ceil(result.result_count / pageSize)}</span>
                <Button
                  size="sm" variant="outline" disabled={busy || result.next_offset === null}
                  onClick={() => { if (result.next_offset !== null) void submit(result.next_offset); }}
                >
                  {t("next")}
                </Button>
              </div>
            )}
          </>
        )}
      </div>
      {preview && <PcdOriginal hit={preview} onClose={() => setPreview(null)} />}
    </div>
  );
}
