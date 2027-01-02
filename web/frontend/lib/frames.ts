/**
 * Shared 0-based frame label formatting for the clip page.
 *
 * The backend preview and inference APIs index frames starting at 0
 * (`0` through `frameCount - 1`, inclusive), so every frame number shown
 * on the clip page uses the same 0-based convention.
 */

export function lastFrameIndex(frameCount: number): number {
	return Math.max(0, frameCount - 1);
}

export function formatFrameLabel(frame: number): string {
	return `Frame ${frame}`;
}

export function formatFrameCounter(currentFrame: number, frameCount: number): {
	current: string;
	total: string;
} {
	return {
		current: String(currentFrame),
		total: String(lastFrameIndex(frameCount)),
	};
}

export function formatFrameRangeSummary(
	frameStart: number | null | undefined,
	frameEnd: number | null | undefined,
	frameCount: number,
): string {
	if (frameStart == null && frameEnd == null) return 'All frames';
	const start = frameStart ?? 0;
	const end = frameEnd ?? lastFrameIndex(frameCount);
	return `${start}–${end}`;
}

export function formatScrubberValueText(currentFrame: number, frameCount: number): string {
	return `${formatFrameLabel(currentFrame)} of 0–${lastFrameIndex(frameCount)}`;
}

/**
 * Hint shown when viewing an output frame that the running job has not
 * rendered yet. `completedFrames` is a 1-based count from the backend
 * (0 = none ready, N = 0-based frames 0..N-1 ready).
 */
export function formatNotReadyHint(currentFrame: number, completedFrames: number): string {
	if (completedFrames <= 0) {
		return `${formatFrameLabel(currentFrame)} — no frames ready yet`;
	}
	const lastReady = completedFrames - 1;
	if (lastReady === 0) {
		return `${formatFrameLabel(currentFrame)} — frame 0 ready`;
	}
	return `${formatFrameLabel(currentFrame)} — frames 0–${lastReady} ready`;
}

export const FILMSTRIP_MIN_SLOTS = 4;
export const FILMSTRIP_MAX_SLOTS = 10;
export const FILMSTRIP_CONCURRENCY = 2;

const FILMSTRIP_SLOT_WIDTH_PX = 76;
const FILMSTRIP_HORIZONTAL_PAD_PX = 16;

/** How many filmstrip slots fit in the measured viewer width (capped at 10). */
export function filmstripSlotCount(
	viewerWidth: number,
	maxSlots = FILMSTRIP_MAX_SLOTS,
): number {
	const width = Number.isFinite(viewerWidth) ? viewerWidth : 0;
	const cap = Math.floor(maxSlots);
	if (width <= 0 || cap <= 0) return 0;
	const min = Math.min(FILMSTRIP_MIN_SLOTS, cap);
	const fitted = Math.floor((width - FILMSTRIP_HORIZONTAL_PAD_PX) / FILMSTRIP_SLOT_WIDTH_PX);
	return Math.max(min, Math.min(cap, fitted));
}

/**
 * Evenly sampled, sorted, deduplicated 0-based frame indices for the filmstrip.
 * Always includes 0 and `frameCount - 1` when `frameCount >= 2` and `maxSlots >= 2`.
 */
export function sampleFilmstripFrames(frameCount: number, maxSlots: number): number[] {
	const total = Math.floor(frameCount);
	const cap = Math.floor(maxSlots);
	if (total <= 0 || cap <= 0) return [];
	if (total === 1 || cap === 1) return [0];
	if (total <= cap) {
		return Array.from({ length: total }, (_, i) => i);
	}
	const last = total - 1;
	const seen = new Set<number>();
	const frames: number[] = [];
	for (let i = 0; i < cap; i++) {
		const idx = Math.round((i * last) / (cap - 1));
		if (!seen.has(idx)) {
			seen.add(idx);
			frames.push(idx);
		}
	}
	return frames;
}

/** Index inside `frames` whose value is closest to `currentFrame` (-1 if empty). */
export function nearestFilmstripSlot(frames: readonly number[], currentFrame: number): number {
	if (frames.length === 0) return -1;
	let bestIndex = 0;
	let bestDistance = Math.abs(frames[0] - currentFrame);
	for (let i = 1; i < frames.length; i++) {
		const distance = Math.abs(frames[i] - currentFrame);
		if (distance < bestDistance) {
			bestDistance = distance;
			bestIndex = i;
		}
	}
	return bestIndex;
}

/**
 * Next list of active filmstrip frames to load, keeping still-valid in-flight
 * frames and filling up to `limit` from `candidates` without re-queuing
 * frames that have already loaded or failed.
 */
export function nextFilmstripQueue(
	candidates: readonly number[],
	loaded: ReadonlySet<number>,
	failed: ReadonlySet<number>,
	active: readonly number[],
	limit = FILMSTRIP_CONCURRENCY,
): number[] {
	const cap = Math.max(0, Math.floor(limit));
	if (cap === 0 || candidates.length === 0) return [];
	const allowed = new Set(candidates);
	const next: number[] = [];
	for (const frame of active) {
		if (next.length >= cap) break;
		if (allowed.has(frame) && !loaded.has(frame) && !failed.has(frame) && !next.includes(frame)) {
			next.push(frame);
		}
	}
	for (const frame of candidates) {
		if (next.length >= cap) break;
		if (!loaded.has(frame) && !failed.has(frame) && !next.includes(frame)) {
			next.push(frame);
		}
	}
	return next;
}
