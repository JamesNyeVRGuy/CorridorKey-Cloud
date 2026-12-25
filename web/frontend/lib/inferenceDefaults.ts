import type { AlphaHintParams, Clip, InferenceParams } from "@/lib/api";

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

type ClipFacts = Pick<Clip, "frame_count" | "alpha_hint" | "linear_capable">;

function rangeOf(params: InferenceParams, clip: ClipFacts) {
  const ranged = params.frame_start != null || params.frame_end != null;
  const start = params.frame_start ?? 0;
  const end = params.frame_end ?? clip.frame_count - 1;
  return { ranged, start, end };
}

/** Why the frame range can't be submitted for this clip, or null. */
export function frameRangeProblem(
  params: InferenceParams,
  clip: ClipFacts,
): string | null {
  const { ranged, start, end } = rangeOf(params, clip);
  if (!ranged) return null;
  if (clip.frame_count <= 0)
    return "Frame range needs the clip's frames: extract them first or use all frames.";
  if (start < 0) return "Frame range can't start before frame 0.";
  if (start > end) return "Frame range start must not be after the end.";
  if (end >= clip.frame_count)
    return `Frame range must end by frame ${clip.frame_count - 1}.`;
  return null;
}

/** Why the alpha hint can't be used with these settings, or null. */
export function alphaHintProblem(
  params: InferenceParams,
  clip: ClipFacts,
): string | null {
  const { ranged, start, end } = rangeOf(params, clip);
  const hint = clip.alpha_hint;
  if (params.alpha_hint?.enabled && hint?.present && hint.kind === "sequence") {
    const selected = ranged ? end - start + 1 : clip.frame_count;
    if (hint.frames !== clip.frame_count && hint.frames !== selected)
      return `The alpha hint has ${hint.frames} frames; it must match the clip (${clip.frame_count}) or the selected range (${selected}).`;
  }
  return null;
}

/**
 * Why these settings can't be submitted for this clip, or null when they can.
 * Mirrors the server-side checks so the user sees the problem before a 422.
 */
export function paramsProblem(
  params: InferenceParams,
  clip: ClipFacts,
): string | null {
  return frameRangeProblem(params, clip) ?? alphaHintProblem(params, clip);
}

/**
 * The params to submit for this clip: a hint is only used when one is
 * attached, a single-image hint always applies to the first processed frame,
 * and linear controls only apply to EXR sequences.
 */
export function paramsForClip(
  params: InferenceParams,
  clip: ClipFacts,
): InferenceParams {
  const hint = params.alpha_hint ?? DEFAULT_ALPHA_HINT;
  return {
    ...params,
    input_is_linear: params.input_is_linear && clip.linear_capable === true,
    alpha_hint: {
      ...hint,
      enabled: hint.enabled && Boolean(clip.alpha_hint?.present),
      reference_frame: params.frame_start ?? 0,
    },
  };
}
