import { ensureSession, getStoredUser, hasSession } from './auth';

export const AFTER_AUTH_KEY = 'ck:after_auth';
export const AFTER_AUTH_TTL_MS = 24 * 60 * 60 * 1000;
const DEFAULT_AFTER_AUTH_PATH = '/clips';
const ALLOWED_AFTER_AUTH_PATHS = new Set<string>(['/nodes/setup']);

/**
 * Remember an allowlisted post-auth destination for the current browser.
 * Values outside the allowlist are ignored.
 */
export function setAfterAuthPath(path: string, now = Date.now()): void {
	if (!ALLOWED_AFTER_AUTH_PATHS.has(path)) return;
	try {
		globalThis.localStorage.setItem(AFTER_AUTH_KEY, JSON.stringify({ path, at: now }));
	} catch {
		// Ignore unavailable or full storage.
	}
}

/** Forget any pending post-auth destination. */
export function clearAfterAuthPath(): void {
	try {
		globalThis.localStorage.removeItem(AFTER_AUTH_KEY);
	} catch {
		// Ignore unavailable storage.
	}
}

/**
 * Read and clear the remembered post-auth destination.
 * Returns the path only if it is allowlisted and less than 24 h old; else /clips.
 */
export function consumeAfterAuthPath(now = Date.now()): string {
	let raw: string | null = null;
	try {
		raw = globalThis.localStorage.getItem(AFTER_AUTH_KEY);
		if (raw !== null) globalThis.localStorage.removeItem(AFTER_AUTH_KEY);
	} catch {
		return DEFAULT_AFTER_AUTH_PATH;
	}
	if (!raw) return DEFAULT_AFTER_AUTH_PATH;
	try {
		const parsed = JSON.parse(raw) as unknown;
		if (!parsed || typeof parsed !== 'object') return DEFAULT_AFTER_AUTH_PATH;
		const { path, at } = parsed as { path?: unknown; at?: unknown };
		if (typeof path !== 'string' || !ALLOWED_AFTER_AUTH_PATHS.has(path)) {
			return DEFAULT_AFTER_AUTH_PATH;
		}
		if (typeof at !== 'number' || !Number.isFinite(at)) {
			return DEFAULT_AFTER_AUTH_PATH;
		}
		const age = now - at;
		if (age < 0 || age >= AFTER_AUTH_TTL_MS) {
			return DEFAULT_AFTER_AUTH_PATH;
		}
		return path;
	} catch {
		return DEFAULT_AFTER_AUTH_PATH;
	}
}

/**
 * Where a signed-in visitor belongs, or null when signed out.
 *
 * ensureSession() renews an expired sign-in and clears the session if the server rejects it. A session
 * that is still stored afterwards counts as signed in, so a network error doesn't sign anyone out.
 */
export async function appEntryPath(): Promise<string | null> {
	if (!hasSession()) return null;
	await ensureSession();
	if (!hasSession()) return null;
	const user = getStoredUser();
	return user?.tier === 'pending' ? `/pending?email=${encodeURIComponent(user.email)}` : DEFAULT_AFTER_AUTH_PATH;
}
