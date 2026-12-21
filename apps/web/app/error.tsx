"use client";

import { useEffect } from "react";
import { useTranslations } from "next-intl";

import { Button } from "@/components/ui/button";
import { captureException } from "@/lib/error-log";

export default function PageError({ error, reset }: { error: Error; reset: () => void }) {
  const t = useTranslations("Diagnostics");
  useEffect(() => { captureException("react", error); }, [error]);

  return (
    <main className="grid min-h-svh place-content-center justify-items-center gap-4">
      <p role="alert">{t("renderFailed")}</p>
      <Button onClick={reset}>{t("retry")}</Button>
    </main>
  );
}
