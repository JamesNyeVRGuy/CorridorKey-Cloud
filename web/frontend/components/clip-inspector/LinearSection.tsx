"use client";

import { SliderField, SwitchField } from "./fields";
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
        info="Scene-linear EXR plates. Leave off for video and display-referred images."
        note={
          linearCapable
            ? undefined
            : "Only for EXR frame sequences."
        }
        checked={on}
        disabled={!linearCapable}
        onChange={(input_is_linear) => onChange({ input_is_linear })}
      />
      {on && (
        <>
          <SliderField
            label="Brightness"
            defaultValue={1}
            value={params.linear_brightness}
            min={0.1}
            max={10}
            step={0.01}
            onChange={(linear_brightness) => onChange({ linear_brightness })}
          />
          <SliderField
            label="Contrast"
            defaultValue={1}
            value={params.linear_contrast}
            min={0.1}
            max={10}
            step={0.01}
            onChange={(linear_contrast) => onChange({ linear_contrast })}
          />
          <SliderField
            label="Pivot"
            defaultValue={0.18}
            info="The linear value contrast scales around (0.18 = mid grey)."
            value={params.linear_contrast_pivot}
            min={0.01}
            max={1}
            step={0.01}
            onChange={(linear_contrast_pivot) =>
              onChange({ linear_contrast_pivot })
            }
          />
        </>
      )}
    </InspectorSection>
  );
}
