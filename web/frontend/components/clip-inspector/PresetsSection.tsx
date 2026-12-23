"use client";

import PresetSelector from "@/components/PresetSelector";
import type { InferenceParams, OutputConfig } from "@/lib/api";
import { withV2Defaults } from "@/lib/inferenceDefaults";
import InspectorSection from "./InspectorSection";
import type { OutputSectionProps } from "./types";

/**
 * Presets carry shared settings only: the frame range and alpha hint belong
 * to the clip, so loading a preset keeps the current ones.
 */
export default function PresetsSection({
  params,
  onChange,
  outputConfig,
  onOutputConfigChange,
  allowSetDefault = false,
  rememberSelection = false,
}: OutputSectionProps & {
  allowSetDefault?: boolean;
  rememberSelection?: boolean;
}) {
  function apply(preset: InferenceParams, config: OutputConfig) {
    // Fields a preset doesn't carry (older presets) reset to defaults rather
    // than keeping whatever was set before.
    const merged = withV2Defaults(preset);
    onChange({
      ...merged,
      frame_start: params.frame_start,
      frame_end: params.frame_end,
      alpha_hint: params.alpha_hint,
    });
    onOutputConfigChange(config);
  }

  return (
    <InspectorSection value="presets" title="Presets" keepMounted={rememberSelection}>
      <PresetSelector
        onApply={apply}
        currentParams={params}
        currentOutputConfig={outputConfig}
        allowSetDefault={allowSetDefault}
        rememberSelection={rememberSelection}
      />
    </InspectorSection>
  );
}
