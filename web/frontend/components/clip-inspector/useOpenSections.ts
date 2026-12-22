"use client";

import { useCallback, useEffect, useState } from "react";

/** Accordion open/closed state persisted in localStorage under `storageKey`. */
export function useOpenSections(storageKey: string, initial: string[]) {
  const [open, setOpen] = useState<string[]>(initial);

  useEffect(() => {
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
  }, [storageKey]);

  const update = useCallback(
    (next: string[]) => {
      setOpen(next);
      try {
        window.localStorage.setItem(storageKey, JSON.stringify(next));
      } catch {
        /* storage full or disabled */
      }
    },
    [storageKey],
  );

  return [open, update] as const;
}
