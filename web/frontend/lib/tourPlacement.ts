/** Pure geometry for the guided tour: where the spotlight and its card go. */

export interface Rect {
	left: number;
	top: number;
	width: number;
	height: number;
}
export interface Size {
	width: number;
	height: number;
}
export type Side = 'right' | 'left' | 'bottom' | 'top';

/** Space between the spotlight and the card. */
const GAP = 14;
/** Minimum distance to the screen edge. */
const EDGE = 12;

const clamp = (v: number, min: number, max: number) => Math.max(min, Math.min(v, Math.max(min, max)));

/** The target plus some padding, kept inside the screen so tall targets still show an outline. */
export function spotlightRect(target: Rect, view: Size, padding = 6): Rect {
	const inset = 4;
	const left = clamp(target.left - padding, inset, view.width - inset);
	const top = clamp(target.top - padding, inset, view.height - inset);
	const right = clamp(target.left + target.width + padding, inset, view.width - inset);
	const bottom = clamp(target.top + target.height + padding, inset, view.height - inset);
	return { left, top, width: right - left, height: bottom - top };
}

/**
 * Top-left corner of the card. Tries the preferred side first, then the others;
 * if the spotlight fills the screen, the card sits in its bottom-right corner.
 */
export function placeCard(spot: Rect, card: Size, view: Size, preferred: Side): { left: number; top: number } {
	const midX = spot.left + spot.width / 2 - card.width / 2;
	const midY = spot.top + spot.height / 2 - card.height / 2;
	const spots: Record<Side, { left: number; top: number }> = {
		right: { left: spot.left + spot.width + GAP, top: midY },
		left: { left: spot.left - GAP - card.width, top: midY },
		bottom: { left: midX, top: spot.top + spot.height + GAP },
		top: { left: midX, top: spot.top - GAP - card.height },
	};
	const fits = (side: Side) => {
		const { left, top } = spots[side];
		return side === 'right' || side === 'left'
			? left >= EDGE && left + card.width <= view.width - EDGE
			: top >= EDGE && top + card.height <= view.height - EDGE;
	};
	const side = [preferred, 'right', 'left', 'bottom', 'top'].find((s) => fits(s as Side)) as Side | undefined;
	const at = side
		? spots[side]
		: { left: spot.left + spot.width - card.width - GAP, top: spot.top + spot.height - card.height - GAP };
	return {
		left: clamp(at.left, EDGE, view.width - card.width - EDGE),
		top: clamp(at.top, EDGE, view.height - card.height - EDGE),
	};
}

/** On phones the card docks to the edge away from the target. */
export function dockSide(spot: Rect, card: Size, view: Size): 'top' | 'bottom' {
	const bottomIsClear = spot.top + spot.height <= view.height - card.height - EDGE * 2;
	if (bottomIsClear) return 'bottom';
	return spot.top + spot.height / 2 > view.height / 2 ? 'top' : 'bottom';
}
