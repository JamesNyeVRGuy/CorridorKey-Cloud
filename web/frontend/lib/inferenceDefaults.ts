import type { AlphaHintParams, InferenceParams } from "@/lib/api";

export const DEFAULT_ALPHA_HINT: AlphaHintParams = {
  enabled: false,
  strength: 0.95,
  internal_strength: 0.95,
  carry: true,
  reference_frame: 0,
};

/**
 * Fill in the v2 fields that older saved defaults or presets may lack, so the
 * inspector never has to guess at undefined values.
 */
export function withV2Defaults(
  params: Partial<InferenceParams>,
): InferenceParams {
  return {
    input_is_linear: params.input_is_linear ?? false,
    despill_strength: params.despill_strength ?? 1,
    time_awareness: params.time_awareness ?? "auto",
    frame_start: params.frame_start ?? null,
    frame_end: params.frame_end ?? null,
    linear_brightness: params.linear_brightness ?? 1,
    linear_contrast: params.linear_contrast ?? 1,
    linear_contrast_pivot: params.linear_contrast_pivot ?? 0.18,
    exr_depth: params.exr_depth ?? "half",
    alpha_hint: params.alpha_hint ?? { ...DEFAULT_ALPHA_HINT },
  };
}
