/**
 * REST polling for pages that hold no live-updates socket. Runs only while the
 * tab is visible; becoming visible again polls at once.
 */

export const POLL_INTERVAL_MS = 30_000;

export interface PollerDeps {
	poll(): void;
	isHidden(): boolean;
	onVisibilityChange(listener: () => void): () => void;
}

/** Start polling. The first poll is one interval away: the caller has just loaded. Returns stop. */
export function startPolling({ poll, isHidden, onVisibilityChange }: PollerDeps): () => void {
	let timer: ReturnType<typeof setInterval> | null = null;

	function pause() {
		if (timer !== null) clearInterval(timer);
		timer = null;
	}
	function resume() {
		pause();
		timer = setInterval(poll, POLL_INTERVAL_MS);
	}

	const unsubscribe = onVisibilityChange(() => {
		if (isHidden()) {
			pause();
			return;
		}
		poll();
		resume();
	});
	if (!isHidden()) resume();

	return () => {
		pause();
		unsubscribe();
	};
}
