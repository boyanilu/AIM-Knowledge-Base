"use client";

import { useEffect } from "react";

import { readClientLocale } from "@/i18n/client";
import { clientErrorMessage } from "@/i18n/client-errors";
import { captureException } from "@/lib/error-log";

// The root layout and its translation provider may both be unavailable.
export default function GlobalError({ error, reset }: { error: Error; reset: () => void }) {
  const locale = readClientLocale();
  useEffect(() => { captureException("react", error); }, [error]);

  return (
    <html lang={locale}>
      <body>
        <p role="alert">{clientErrorMessage("renderFailed", {}, locale)}</p>
        <button onClick={reset}>{clientErrorMessage("retry", {}, locale)}</button>
      </body>
    </html>
  );
}
