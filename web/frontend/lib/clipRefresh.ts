import type { Clip } from './api';

type Shown = Pick<Clip, 'name' | 'state' | 'preview_rev' | 'retention'>;

const signature = (clip: Shown) =>
	JSON.stringify([clip.name, clip.state, clip.preview_rev ?? '', clip.retention?.delete_at ?? null]);

/**
 * Whether the clip page should load its clip again after reading the shared clip list.
 *
 * True at most once per change of the list entry, so a page that stays different
 * from the list (a newer date, or a failed load) cannot reload without end.
 * `seen` remembers the last list entry between calls. Clear it after a failed load,
 * so the next read of the list tries again.
 */
export function listNeedsReload(seen: { current: string }, listed: Shown | undefined, shown: Shown): boolean {
	if (!listed) return false;
	const next = signature(listed);
	if (next === seen.current) return false;
	seen.current = next;
	return next !== signature(shown);
}
