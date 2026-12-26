export const CHUNK_RELOAD_KEY = 'ck:chunk_reload_at';
export const CHUNK_RELOAD_COOLDOWN_MS = 60_000;
export const CHUNK_RECOVERY_MOUNTED_FLAG = '__ckChunkRecoveryMounted';

export type StorageLike = Pick<Storage, 'getItem' | 'setItem'>;

let reloadHoldCount = 0;

/**
 * Prevents automatic reloads until the returned release function is called
 * (for example while a large upload is in flight). Safe to nest and idempotent.
 */
export function holdReloads(): () => void {
	reloadHoldCount += 1;
	let released = false;
	return () => {
		if (released) return;
		released = true;
		reloadHoldCount = Math.max(0, reloadHoldCount - 1);
	};
}

/** Run a task with automatic reloads held until it settles. */
export async function withReloadsHeld<T>(task: () => Promise<T>): Promise<T> {
	const release = holdReloads();
	try {
		return await task();
	} finally {
		release();
	}
}

export function isReloadHeld(): boolean {
	return reloadHoldCount > 0;
}

export function isStylesheetLink(rel: unknown): boolean {
	if (typeof rel !== 'string') return false;
	return rel.trim().toLowerCase() === 'stylesheet';
}

const CHUNK_ERROR_PATTERNS = [
	/ChunkLoadError/i,
	/Loading (?:CSS )?chunk [\w-]+ failed/i,
	/Failed to fetch dynamically imported module/i,
	/Importing a module script failed/i,
	/error loading dynamically imported module/i,
	/\/_next\/static\//,
];

export function isNextStaticUrl(value: unknown): boolean {
	if (typeof value !== 'string' || value.length === 0) return false;
	try {
		const url = new URL(value, 'http://localhost');
		return url.pathname.startsWith('/_next/static/');
	} catch {
		return false;
	}
}

export function isChunkLoadError(error: unknown): boolean {
	if (typeof error === 'string') {
		return CHUNK_ERROR_PATTERNS.some((pattern) => pattern.test(error));
	}
	if (typeof error !== 'object' || error === null) return false;

	const name = 'name' in error && typeof error.name === 'string' ? error.name : '';
	if (name === 'ChunkLoadError') return true;

	const message = 'message' in error && typeof error.message === 'string' ? error.message : '';
	if (!message) return false;

	return CHUNK_ERROR_PATTERNS.some((pattern) => pattern.test(message));
}

function getDefaultStorage(): StorageLike | null {
	try {
		if (typeof window === 'undefined') return null;
		return window.sessionStorage ?? null;
	} catch {
		return null;
	}
}

/**
 * Allows at most one automatic reload per cooldown window using sessionStorage.
 * Fails closed (returns false) when storage is unavailable or throws so private
 * or restricted browser modes cannot enter a reload loop.
 */
export function shouldReloadOnce(
	storage?: StorageLike | null,
	now: number = Date.now(),
): boolean {
	if (reloadHoldCount > 0) return false;

	const store = storage === undefined ? getDefaultStorage() : storage;
	if (!store) return false;

	try {
		const raw = store.getItem(CHUNK_RELOAD_KEY);
		if (raw !== null && raw !== '') {
			const last = Number(raw);
			if (Number.isFinite(last) && now - last < CHUNK_RELOAD_COOLDOWN_MS) {
				return false;
			}
		}
		store.setItem(CHUNK_RELOAD_KEY, String(now));
		return true;
	} catch {
		return false;
	}
}
