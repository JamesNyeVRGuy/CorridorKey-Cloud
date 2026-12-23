"use client";

import { FieldHint, SliderField, SwitchField } from "./fields";
import InspectorSection from "./InspectorSection";
import type { ParamsSectionProps } from "./types";

export default function LinearSection({
  params,
  onChange,
  linearCapable = true,
}: ParamsSectionProps & {
  /** False when the clip's input isn't an EXR sequence; linear can't apply. */
  linearCapable?: boolean;
}) {
  const on = linearCapable && params.input_is_linear;
  return (
    <InspectorSection
      value="linear"
      title="Linear"
      summary={!linearCapable ? "N/A" : on ? "On" : "Off"}
    >
      <SwitchField
        label="Input is linear"
        description={
          linearCapable
            ? "Scene-linear EXR plates. Leave off for video and display-referred images."
            : "Only available for EXR frame sequences; this clip's input is display-referred."
        }
        checked={on}
        disabled={!linearCapable}
        onChange={(input_is_linear) => onChange({ input_is_linear })}
      />
      {on && (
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
