"use client";

import type { ReactNode } from "react";
import {
  AccordionContent,
  AccordionItem,
  AccordionTrigger,
} from "@/components/ui/accordion";

/** One collapsible inspector group with a consistent header. */
export default function InspectorSection({
  value,
  title,
  summary,
  tour,
  keepMounted = false,
  children,
}: {
  value: string;
  /** Guided tour anchor id for this section. */
  tour?: string;
  title: string;
  /** Short state shown on the right of the header, e.g. "Auto" or "All frames". */
  summary?: ReactNode;
  /** Keep content mounted while collapsed so mount-time hooks still run. */
  keepMounted?: boolean;
  children: ReactNode;
}) {
  return (
    <AccordionItem value={value} data-tour={tour}>
      <AccordionTrigger>
        <span className="flex min-w-0 flex-1 items-center justify-between gap-3">
          <span>{title}</span>
          {summary != null && (
            <span className="truncate font-mono text-xs font-normal text-muted-foreground">
              {summary}
            </span>
          )}
        </span>
      </AccordionTrigger>
      <AccordionContent className="grid gap-1.5" forceMount={keepMounted || undefined}>
        {children}
      </AccordionContent>
    </AccordionItem>
  );
}
