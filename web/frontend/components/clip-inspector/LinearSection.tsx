"use client";

import { FieldHint, SliderField, SwitchField } from "./fields";
import InspectorSection from "./InspectorSection";
import type { ParamsSectionProps } from "./types";

export default function LinearSection({
  params,
  onChange,
}: ParamsSectionProps) {
  return (
    <InspectorSection
      value="linear"
      title="Linear"
      summary={params.input_is_linear ? "On" : "Off"}
    >
      <SwitchField
        label="Input is linear"
        description="Scene-linear EXR plates. Leave off for video and display-referred images."
        checked={params.input_is_linear}
        onChange={(input_is_linear) => onChange({ input_is_linear })}
      />
      {params.input_is_linear && (
        <>
          <SliderField
            label="Brightness"
            value={params.linear_brightness}
            min={0.1}
            max={10}
            step={0.01}
            onChange={(linear_brightness) => onChange({ linear_brightness })}
          />
          <SliderField
            label="Contrast"
            value={params.linear_contrast}
            min={0.1}
            max={10}
            step={0.01}
            onChange={(linear_contrast) => onChange({ linear_contrast })}
          />
          <SliderField
            label="Contrast pivot"
            value={params.linear_contrast_pivot}
            min={0.01}
            max={1}
            step={0.01}
            onChange={(linear_contrast_pivot) =>
              onChange({ linear_contrast_pivot })
            }
          />
          <FieldHint>
            Brightness and contrast apply to linear EXR input only.
          </FieldHint>
        </>
      )}
    </InspectorSection>
  );
}
