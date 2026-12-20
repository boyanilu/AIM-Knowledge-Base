"use client";

import { ThemeProvider } from "next-themes";
import { useEffect } from "react";

import { StorageBootstrapGate } from "@/components/features/storage-bootstrap-gate";
import { Toaster } from "@/components/ui/sonner";
import { listenForErrors } from "@/lib/error-log";

export function Providers({ children }: { children: React.ReactNode }) {
  useEffect(listenForErrors, []);
  return (
    <ThemeProvider
      attribute="class"
      defaultTheme="system"
      enableSystem
      disableTransitionOnChange
    >
      <StorageBootstrapGate>{children}</StorageBootstrapGate>
      <Toaster />
    </ThemeProvider>
  );
}
