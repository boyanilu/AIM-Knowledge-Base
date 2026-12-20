"use client";

import * as React from "react";
import { Download, FileText, RefreshCw, ShieldCheck, Trash2 } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { toast } from "sonner";

import { useApp } from "@/components/features/app-shell";
import { SettingsRow, SettingsSection } from "@/components/features/settings-section";
import { TurnDiagnosticsButton } from "@/components/features/turn-diagnostics-button";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import { loadErrors } from "@/lib/error-log";
import { formatDateTime } from "@/lib/format";

export function DiagnosticsSettings() {
  const t = useTranslations("Diagnostics");
  const locale = useLocale();
  const { diagnostics, timezone } = useApp();
  const [history, setHistory] = React.useState<Awaited<ReturnType<typeof loadErrors>>>();
  const [filter, setFilter] = React.useState("");
  const [refresh, setRefresh] = React.useState(0);
  const [exporting, setExporting] = React.useState(false);
  const [clearOpen, setClearOpen] = React.useState(false);

  React.useEffect(() => {
    let active = true;
    setHistory(undefined);
    void loadErrors().then((next) => { if (active) setHistory(next); });
    return () => { active = false; };
  }, [refresh]);

  const rows = React.useMemo(() => history?.entries.map((entry, index) => {
    const time = formatDateTime(entry.ts, timezone, locale);
    const details = [
      [t("requestId"), entry.request_id],
      [t("runId"), entry.run_id],
      [t("jobId"), entry.job_id],
      [t("stage"), [entry.layer, entry.stage].filter(Boolean).join(" / ")],
      [t("trace"), entry.trace?.join("\n")],
      [t("version"), entry.version],
    ].filter(([, value]) => value);
    const title = [entry.status, entry.code, entry.cause !== entry.code && entry.cause, entry.exception]
      .filter(Boolean).join(" · ");
    const search = [time, t(entry.source), ...Object.values(entry)].join(" ").toLowerCase();
    // Use the position in the original snapshot, even when timestamps collide.
    return { key: `${entry.ts}-${index}`, entry, time, title, search, details };
  }), [history, locale, timezone, t]);
  const query = filter.trim().toLowerCase();
  const errors = rows?.filter((row) => row.search.includes(query));

  const handleExport = async () => {
    setExporting(true);
    try {
      await diagnostics.downloadLogs(history?.entries);
      toast.success(t("exportSuccess"));
    } catch {
      toast.error(t("exportFailed"));
    } finally {
      setExporting(false);
    }
  };

  const handleClear = () => {
    diagnostics.clear();
    setClearOpen(false);
    toast.success(t("clearSuccess"));
  };

  const entryCount = diagnostics.entries.length;

  return (
    <div className="flex flex-col gap-6">
      <SettingsSection title={t("errorsTitle")} description={t("errorsDescription")}>
        <div className="flex items-center gap-2 p-3">
          <Input type="search" value={filter} onChange={(e) => setFilter(e.target.value)}
            aria-label={t("filter")} placeholder={t("filter")} />
          <Button variant="outline" size="sm" disabled={!history} onClick={() => setRefresh((n) => n + 1)}>
            {history ? <RefreshCw className="size-4" /> : <Spinner />}
            {history ? t("refresh") : t("loading")}
          </Button>
        </div>
        {history?.offline && <p role="status" className="px-4 pb-3 text-sm text-muted-foreground">{t("offline")}</p>}
        {errors?.length === 0 && (
          <p className="border-t p-4 text-sm text-muted-foreground">{query ? t("noMatches") : t("noErrors")}</p>
        )}
        <div className="max-h-80 overflow-auto">
          {errors?.map(({ key, entry, time, title, details }) => (
            <details key={key} className="border-t px-4 text-sm">
              <summary className="cursor-pointer py-3">
                <span className="mr-2 text-xs font-medium text-muted-foreground">{t(entry.source)}</span>
                <span className="break-all font-medium">{title}{entry.count && ` ×${entry.count}`}</span>
                <span className="mt-1 flex flex-wrap justify-between gap-x-2 pl-4 text-xs text-muted-foreground">
                  <span className="break-all">{entry.operation}</span>
                  <time dateTime={entry.ts}>{time}</time>
                </span>
              </summary>
              <dl className="mb-3 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 rounded-md bg-muted p-3 text-xs">
                {(details.length ? details : [["UTC", entry.ts]]).map(([key, value]) => (
                  <React.Fragment key={key}>
                    <dt className="text-muted-foreground">{key}</dt>
                    <dd className="whitespace-pre-wrap break-all font-mono">{value}</dd>
                  </React.Fragment>
                ))}
              </dl>
              {entry.run_id && <TurnDiagnosticsButton runId={entry.run_id} />}
            </details>
          ))}
        </div>
      </SettingsSection>
      <SettingsSection title={t("title")} description={t("description")}>
        <SettingsRow title={t("statsTitle")} description={t("statsDescription")}>
          <div className="flex flex-col gap-3">
            {entryCount === 0 ? (
              <p className="text-sm text-muted-foreground">{t("empty")}</p>
            ) : (
              <div className="flex flex-wrap items-center gap-3">
                <span className="inline-flex items-center gap-1.5 rounded-full bg-primary/10 px-3 py-1 text-sm font-medium text-primary">
                  <FileText className="size-3.5" />
                  {t("entryCount", { count: entryCount })}
                </span>
              </div>
            )}
          </div>
        </SettingsRow>

        <SettingsRow
          title={t("privacyTitle")}
          description={t("privacyDescription")}
        >
          <Alert>
            <ShieldCheck className="size-4" />
            <AlertDescription>{t("noSecrets")}</AlertDescription>
          </Alert>
        </SettingsRow>
      </SettingsSection>

      <div className="flex flex-col gap-4">
        <div>
          <p className="text-sm font-medium">{t("whatsIncluded")}</p>
          <ul className="mt-2 list-inside list-disc space-y-1 text-sm text-muted-foreground">
            <li>{t("includesModelConfig")}</li>
            <li>{t("includesUploads")}</li>
            <li>{t("includesQA")}</li>
            <li>{t("includesErrors")}</li>
            <li>{t("includesEnv")}</li>
          </ul>
        </div>

        <div className="flex flex-wrap items-center gap-2 border-t pt-4">
          <Button type="button" onClick={handleExport} disabled={exporting || !history}>
            {exporting ? <Spinner /> : <Download className="size-4" />}
            {exporting ? t("exporting") : t("exportButton")}
          </Button>
          <Button
            type="button"
            variant="outline"
            onClick={() => setClearOpen(true)}
            disabled={entryCount === 0}
          >
            <Trash2 className="size-4" />
            {t("clearButton")}
          </Button>
        </div>
      </div>

      <AlertDialog open={clearOpen} onOpenChange={setClearOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("clearConfirmTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("clearConfirmDescription")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <Button variant="outline" onClick={() => setClearOpen(false)}>
              {t("cancel")}
            </Button>
            <Button onClick={handleClear}>
              {t("confirmClear")}
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
