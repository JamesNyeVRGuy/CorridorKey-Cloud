/** Round axis steps (1, 2, 2.5 or 5 times a power of ten) from zero to at least `max`. `whole` is for counts. */
export function axisTicks(max: number, whole = false, target = 4): number[] {
	if (!(max > 0)) return [0, 1];
	const raw = max / target;
	const power = 10 ** Math.floor(Math.log10(raw));
	const step = [1, 2, 2.5, 5, 10].map((m) => m * power).find((s) => s >= raw * (1 - 1e-9) && (!whole || Number.isInteger(s))) ?? 1;
	const count = Math.ceil(max / step - 1e-9);
	return Array.from({ length: count + 1 }, (_, i) => Number((i * step).toPrecision(12)));
}

/** Which of `count` labels to show so that at most `max` appear, always ending with the last. */
export function labelIndexes(count: number, max: number): Set<number> {
	const every = Math.max(1, Math.ceil(count / max));
	const shown = new Set<number>();
	for (let i = count - 1; i >= 0; i -= every) shown.add(i);
	return shown;
}
