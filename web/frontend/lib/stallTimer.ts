/** Calls `onStall` once if `touch()` is not called for `ms`. Starts right away; `stop()` ends it. */
export function startStallTimer(ms: number, onStall: () => void) {
	let timer = setTimeout(onStall, ms);
	let stopped = false;
	return {
		touch() {
			if (stopped) return;
			clearTimeout(timer);
			timer = setTimeout(onStall, ms);
		},
		stop() {
			stopped = true;
			clearTimeout(timer);
		},
	};
}
