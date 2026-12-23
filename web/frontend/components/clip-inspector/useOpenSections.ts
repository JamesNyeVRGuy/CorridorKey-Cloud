"use client";

import { useCallback, useEffect, useState } from "react";
import {
  readInspectorState,
  refreshInspectorStateCookie,
  updateInspectorState,
} from "@/lib/inspectorState";

export type OpenSectionsPersistence = "localStorage" | "cookie";

/**
 * Accordion open/closed state persisted in localStorage under `storageKey`
 * or in the shared `ck_inspector_state` cookie.
 */
export function useOpenSections(
  storageKey: string,
  initial: string[],
  persistence: OpenSectionsPersistence = "localStorage",
) {
  const [open, setOpen] = useState<string[]>(initial);

  useEffect(() => {
    if (persistence === "cookie") {
      const saved = readInspectorState().openSections;
      if (saved !== undefined) setOpen(saved);
      refreshInspectorStateCookie();
      return;
    }
    try {
      const saved = window.localStorage.getItem(storageKey);
      if (saved) {
        const parsed: unknown = JSON.parse(saved);
        if (Array.isArray(parsed) && parsed.every((v) => typeof v === "string"))
          setOpen(parsed);
      }
    } catch {
      /* ignore unreadable storage */
    }
  }, [storageKey, persistence]);

  const update = useCallback(
    (next: string[]) => {
      setOpen(next);
      if (persistence === "cookie") {
        updateInspectorState({ openSections: next });
        return;
      }
      try {
        window.localStorage.setItem(storageKey, JSON.stringify(next));
      } catch {
        /* storage full or disabled */
      }
    },
    [storageKey, persistence],
  );

  return [open, update] as const;
}
