import { create } from 'zustand';
import type { InferenceParams, OutputConfig } from '@/lib/api';

/**
 * Create a zustand store that persists to localStorage.
 * Falls back to the default value if localStorage is unavailable or empty.
 */
function persisted<T>(key: string, defaultValue: T) {
	let initial = defaultValue;
	if (typeof window !== 'undefined') {
		try {
			const stored = localStorage.getItem(key);
			if (stored !== null) {
				initial = JSON.parse(stored);
			}
		} catch {
			// ignore parse errors
		}
	}

	const store = create<T>(() => initial);

	// Svelte's store.set() replaces the whole value; zustand's setState
	// shallow-merges by default. Force replace semantics for fidelity.
	const baseSetState = store.setState.bind(store);
	(store.setState as (value: T) => void) = (value: T) => {
		baseSetState(value, true);
	};

	// Mirrors Svelte store behavior: subscribe writes through immediately.
	store.subscribe((value) => {
		if (typeof window !== 'undefined') {
			try {
				localStorage.setItem(key, JSON.stringify(value));
			} catch {
				// ignore quota errors
			}
		}
	});

	return store;
}

export const useAutoExtractFrames = persisted<boolean>('ck:autoExtractFrames', true);
export const useAutoShard = persisted<boolean>('ck:autoShard', true);

export const useDefaultParams = persisted<InferenceParams>('ck:defaultParams', {
	input_is_linear: false,
	despill_strength: 1.0,
	time_awareness: 'auto', frame_start: null, frame_end: null,
	linear_brightness: 1, linear_contrast: 1, linear_contrast_pivot: 0.18, exr_depth: 'half'
});

export const useDefaultOutputConfig = persisted<OutputConfig>('ck:defaultOutputConfig:v2', {
	fg_enabled: false,
	fg_format: 'exr',
	matte_enabled: false,
	matte_format: 'exr',
	comp_enabled: true,
	comp_format: 'png',
	processed_enabled: true,
	processed_format: 'exr'
});
