export const OUTPUT_PASS_ORDER = ['fg', 'matte', 'comp', 'processed'] as const;
export type OutputPass = (typeof OUTPUT_PASS_ORDER)[number];

export const DOWNLOAD_PASS_PRIORITY: readonly OutputPass[] = ['processed', 'fg', 'matte', 'comp'];
export const THUMBNAIL_PASS_PRIORITY: readonly OutputPass[] = ['comp', 'processed', 'fg'];

export const PASS_LABELS: Record<string, string> = {
	input: 'Input',
	alpha: 'Alpha Hint',
	fg: 'FG',
	matte: 'Matte',
	comp: 'Comp',
	processed: 'Processed',
};

export const DOWNLOAD_LABELS: Record<OutputPass, string> = {
	processed: 'Processed',
	fg: 'Foreground',
	matte: 'Matte',
	comp: 'Comp',
};

export type PassSourceClip = {
	has_outputs: boolean;
	available_outputs?: string[];
	alpha_hint?: { present?: boolean } | null;
};

export type ViewerMode = 'frame' | 'video' | 'compare';

export type ClampedViewerPasses = {
	selectedPass: string;
	comparePass: string;
	mode: ViewerMode;
};

/**
 * Return the clip's generated output passes in canonical order.
 * Falls back to all four output passes only for older API payloads where
 * `available_outputs` is omitted and `has_outputs` is true.
 */
export function resolveOutputPasses(clip: PassSourceClip | null | undefined): OutputPass[] {
	if (!clip) return [];
	if (Array.isArray(clip.available_outputs)) {
		const present = new Set(clip.available_outputs);
		return OUTPUT_PASS_ORDER.filter((pass) => present.has(pass));
	}
	return clip.has_outputs ? [...OUTPUT_PASS_ORDER] : [];
}

/**
 * Return passes available in the viewer dropdown:
 * `input`, optional `alpha` (based on `alpha_hint.present`), then generated outputs.
 */
export function resolveAvailablePasses(clip: PassSourceClip | null | undefined): string[] {
	const passes: string[] = ['input'];
	if (clip?.alpha_hint?.present) {
		passes.push('alpha');
	}
	passes.push(...resolveOutputPasses(clip));
	return passes;
}

/** Pick the primary download pass in priority order, or null when no outputs exist. */
export function pickPrimaryDownloadPass(outputPasses: readonly OutputPass[]): OutputPass | null {
	for (const pass of DOWNLOAD_PASS_PRIORITY) {
		if (outputPasses.includes(pass)) return pass;
	}
	return null;
}

/** Label for the primary download button in the deliver footer. */
export function primaryDownloadLabel(pass: OutputPass): string {
	return pass === 'processed' ? 'Download EXR' : `Download ${DOWNLOAD_LABELS[pass]}`;
}

/** Pick the thumbnail pass for ClipCard without requesting a missing `comp` pass. */
export function pickThumbnailPass(
	clip: (PassSourceClip & { frame_count: number }) | null | undefined
): string | null {
	if (!clip) return null;
	const outputs = resolveOutputPasses(clip);
	for (const pass of THUMBNAIL_PASS_PRIORITY) {
		if (outputs.includes(pass)) return pass;
	}
	return clip.frame_count > 0 ? 'input' : (outputs[0] ?? null);
}

/**
 * Clamp viewer pass selections and compare mode against the current available passes.
 * Guarantees `selectedPass` and `comparePass` are valid members of `availablePasses`
 * (with a distinct partner in compare mode) and exits compare mode when length <= 1.
 */
export function clampViewerPasses(
	availablePasses: readonly string[],
	selectedPass: string,
	comparePass: string,
	mode: ViewerMode
): ClampedViewerPasses {
	const valid = availablePasses.length > 0 ? availablePasses : ['input'];
	const nextSelected = valid.includes(selectedPass) ? selectedPass : valid[0];
	const nextMode: ViewerMode = mode === 'compare' && valid.length <= 1 ? 'frame' : mode;
	let nextCompare = valid.includes(comparePass) ? comparePass : '';
	if (!nextCompare || (nextMode === 'compare' && nextCompare === nextSelected)) {
		const preferred =
			nextSelected !== 'input' && valid.includes('input')
				? 'input'
				: valid.find((p) => p !== nextSelected);
		nextCompare = preferred ?? nextSelected;
	}
	return {
		selectedPass: nextSelected,
		comparePass: nextCompare,
		mode: nextMode,
	};
}
