"use client";

import * as React from "react";
import { useTranslations } from "next-intl";

import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { api } from "@/lib/api";
import type { PcdHit } from "@/lib/types";

export type PcdPreviewTarget = Pick<PcdHit, "index_id" | "source_id" | "code" | "page" | "row_no" | "raw" | "filename">;

export function PcdOriginal({ hit, onClose }: { hit: PcdPreviewTarget; onClose: () => void }) {
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <OriginalPage key={`${hit.source_id}:${hit.index_id}:${hit.row_no}`} hit={hit} />
    </Dialog>
  );
}

export function PcdPageImage({ hit, compact = false }: { hit: PcdPreviewTarget; compact?: boolean }) {
  const t = useTranslations("Pcd");
  const [url, setUrl] = React.useState("");
  const [failed, setFailed] = React.useState(false);
  React.useEffect(() => {
    const controller = new AbortController();
    let objectUrl = "";
    api.pcdPage(hit.source_id, hit.index_id, hit.row_no, controller.signal).then((image) => {
      if (controller.signal.aborted) return;
      objectUrl = URL.createObjectURL(image);
      setUrl(objectUrl);
    }).catch(() => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [hit.source_id, hit.index_id, hit.row_no]);
  return (
    <div className="overflow-auto rounded border bg-muted">
      {failed ? <p role="alert" className="p-5 text-sm">{t("unavailable")}</p> : url ? (
        // eslint-disable-next-line @next/next/no-img-element
        <img src={url} alt={hit.filename} className={compact ? "block w-full" : "block w-full min-w-[560px]"} />
      ) : <p role="status" className="p-5 text-sm">{t("loading")}</p>}
    </div>
  );
}

function OriginalPage({ hit }: { hit: PcdPreviewTarget }) {
  const t = useTranslations("Pcd");
  return (
    <DialogContent className="max-h-[92dvh] max-w-3xl grid-rows-[auto_auto_minmax(0,1fr)] gap-2 p-4">
      <DialogTitle className="break-all pr-7 text-sm">{hit.code}</DialogTitle>
      <DialogDescription>
        {t("location", { page: hit.page, row: hit.row_no })} · {hit.raw}
      </DialogDescription>
      <PcdPageImage hit={hit} />
    </DialogContent>
  );
}
