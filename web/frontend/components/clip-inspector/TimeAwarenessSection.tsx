"use client";

import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import type { InferenceParams } from "@/lib/api";
import { FieldHint } from "./fields";
import InspectorSection from "./InspectorSection";
import type { ParamsSectionProps } from "./types";

const OPTIONS: { value: InferenceParams["time_awareness"]; label: string }[] = [
  { value: "auto", label: "Auto" },
  { value: "short", label: "Short" },
  { value: "medium", label: "Medium" },
  { value: "long", label: "Long" },
];

export default function TimeAwarenessSection({
  params,
  onChange,
}: ParamsSectionProps) {
  const current =
    OPTIONS.find((o) => o.value === params.time_awareness) ?? OPTIONS[0];
  return (
    <InspectorSection
      value="time"
      title="Time Awareness"
      summary={current.label}
    >
      <ToggleGroup
        type="single"
        aria-label="Time awareness"
        value={current.value}
        onValueChange={(value) => {
          if (value)
            onChange({
              time_awareness: value as InferenceParams["time_awareness"],
            });
        }}
      >
        {OPTIONS.map((o) => (
          <ToggleGroupItem key={o.value} value={o.value}>
            {o.label}
          </ToggleGroupItem>
        ))}
      </ToggleGroup>
      <FieldHint>
        How many neighbouring frames the model looks at. Longer gives steadier
        mattes but needs more GPU memory. Auto picks the best fit for the node.
      </FieldHint>
    </InspectorSection>
  );
}
