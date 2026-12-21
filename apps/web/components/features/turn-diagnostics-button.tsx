"use client";

import { useState } from "react";
import { Download } from "lucide-react";
import { useTranslations } from "next-intl";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { api, ApiError } from "@/lib/api";
import { downloadJson, getDiagnosticsStore, sanitize } from "@/lib/diagnostics";

export function TurnDiagnosticsButton({ runId, iconClassName }: { runId: string; iconClassName?: string }) {
  const t = useTranslations("Diagnostics");
  const [open, setOpen] = useState(false);
  const label = t("exportTurn");

  async function download() {
    try {
      const data = await api.runDiagnostics(runId);
      if (data.run_id !== runId) throw new Error("Unexpected run ID");
      const entries = getDiagnosticsStore().snapshot().filter((entry) => entry.data.run_id === runId);
      downloadJson(sanitize({ ...data, entries }), `qa-diagnostics-${runId}.json`);
      toast.success(t("exportSuccess"));
    } catch (error) {
      toast.error(t(error instanceof ApiError && error.status === 404 ? "turnUnavailable" : "exportFailed"));
    }
  }

  return (
    <>
      {iconClassName ? (
        <Tooltip>
          <TooltipTrigger asChild>
            <button type="button" className={iconClassName} aria-label={label} onClick={() => setOpen(true)}>
              <Download className="size-3.5" />
            </button>
          </TooltipTrigger>
          <TooltipContent>{label}</TooltipContent>
        </Tooltip>
      ) : (
        <Button type="button" variant="outline" size="sm" className="mb-3" onClick={() => setOpen(true)}>
          <Download />{label}
        </Button>
      )}
      {open && (
        <ConfirmDialog
          open={open}
          onOpenChange={setOpen}
          title={label}
          description={t("exportTurnDescription")}
          confirmLabel={t("downloadJson")}
          onConfirm={download}
          destructive={false}
        />
      )}
    </>
  );
}
