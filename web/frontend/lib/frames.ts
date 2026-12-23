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
