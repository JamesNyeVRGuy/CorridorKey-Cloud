"use client";

import { SliderField } from "./fields";
import InspectorSection from "./InspectorSection";
import type { ParamsSectionProps } from "./types";

export default function DespillSection({
  params,
  onChange,
}: ParamsSectionProps) {
  return (
    <InspectorSection
      value="despill"
      title="Despill"
      summary={params.despill_strength.toFixed(2)}
    >
      <SliderField
        label="Strength"
        defaultValue={1}
        info="How much green spill is removed from the foreground. 1 removes it fully; lower keeps more of the original colour."
        value={params.despill_strength}
        min={0}
        max={1}
        step={0.01}
        onChange={(despill_strength) => onChange({ despill_strength })}
      />
    </InspectorSection>
  );
}
