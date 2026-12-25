"use client";

import DespillSection from "@/components/clip-inspector/DespillSection";
import LinearSection from "@/components/clip-inspector/LinearSection";
import OutputSection from "@/components/clip-inspector/OutputSection";
import PresetsSection from "@/components/clip-inspector/PresetsSection";
import TimeAwarenessSection from "@/components/clip-inspector/TimeAwarenessSection";
import { useOpenSections } from "@/components/clip-inspector/useOpenSections";
import { Accordion } from "@/components/ui/accordion";
import type { InferenceParams, OutputConfig } from "@/lib/api";
import { withV2Defaults } from "@/lib/inferenceDefaults";

/**
 * Default inference settings (Settings > Default parameters). The clip page
 * composes the same sections plus the clip-only ones (frame range, alpha hint).
 */
export default function InferenceForm({
  params,
  outputConfig,
  onParamsChange,
  onOutputConfigChange,
  allowSetDefault = false,
}: {
  params: InferenceParams;
  outputConfig: OutputConfig;
  onParamsChange: (params: InferenceParams) => void;
  onOutputConfigChange: (config: OutputConfig) => void;
  allowSetDefault?: boolean;
}) {
  const [open, setOpen] = useOpenSections("ck-default-params-open", [
    "time",
    "despill",
    "output",
  ]);
  const current = withV2Defaults(params);
  // Frame range and alpha hint are per clip, so they never become defaults.
  const onChange = (patch: Partial<InferenceParams>) =>
    onParamsChange({
      ...current,
      ...patch,
      frame_start: null,
      frame_end: null,
      alpha_hint: undefined,
    });
  const shared = { params: current, onChange };

  return (
    <Accordion
      type="multiple"
      value={open}
      onValueChange={setOpen}
      data-tour="settings-outputs"
    >
      <PresetsSection
        {...shared}
        outputConfig={outputConfig}
        onOutputConfigChange={onOutputConfigChange}
        allowSetDefault={allowSetDefault}
      />
      <TimeAwarenessSection {...shared} />
      <DespillSection {...shared} />
      <LinearSection {...shared} />
      <OutputSection
        {...shared}
        outputConfig={outputConfig}
        onOutputConfigChange={onOutputConfigChange}
      />
    </Accordion>
  );
}
