import type { InferenceParams, OutputConfig } from "@/lib/api";

export type ParamsPatch = (patch: Partial<InferenceParams>) => void;

export interface ParamsSectionProps {
  params: InferenceParams;
  onChange: ParamsPatch;
}

export interface OutputSectionProps extends ParamsSectionProps {
  outputConfig: OutputConfig;
  onOutputConfigChange: (config: OutputConfig) => void;
}
