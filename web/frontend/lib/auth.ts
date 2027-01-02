/** Sign-in state of this browser.
 *
 * The API keeps the session in HttpOnly cookies, which no script can read. localStorage only
 * holds the user's details and the time the sign-in must be renewed.
 */

import { getFileTransferBase } from './fileTransfer';

const MARKER_KEY = 'ck:session_expires';
const USER_KEY = 'ck:auth_user';
const ORG_KEY = 'ck:active_org';
/** Set while a sign-out has not reached the server yet. */
const SIGNOUT_KEY = 'ck:signout_pending';
/** Where versions up to 2.0.0 kept their tokens. Exchanged for cookies on the next refresh. */
const TOKEN_KEY = 'ck:auth_token';
const REFRESH_KEY = 'ck:refresh_token';

/** Asks the API for cookies instead of tokens in the body. */
export const SESSION_HEADERS = { 'Content-Type': 'application/json', 'X-CK-Session': 'cookie' };
const FETCH_TIMEOUT_MS = 30_000;
const LOGOUT_TIMEOUT_MS = 10_000;
const RETRY_401_MS = 1_000;
const LATER_PAUSE_MS = 5_000;
const OLD_API_PAUSE_MS = 60_000;

export interface AuthUser {
	id: string;
	email: string;
	name: string;
	tier: string;
	org_ids: string[];
}

export interface AuthSession {
	expires_at: number;
	user: AuthUser;
}

/** `ok`: signed in. `later`: could not reach the sign-in service, try again. `over`: signed out. */
export type SessionState = 'ok' | 'later' | 'over';

/** Error from the auth API carrying the machine-readable `code` (auth v2). */
export class AuthError extends Error {
	code: string;
	email: string;
	constructor(message: string, code = '', email = '') {
		super(message);
		this.name = 'AuthError';
		this.code = code;
		this.email = email;
	}
}

/** Initialize auth — check if auth is enabled on the server. */
export async function initAuth(): Promise<{ enabled: boolean }> {
	const res = await fetch('/api/auth/status');
	const data = await res.json();
	return { enabled: data.auth_enabled };
}

let lastChange: Promise<unknown> = Promise.resolve();

/** Run one session change at a time across tabs. Do not nest. Plain http only has this tab's queue. */
export async function withSessionLock<T>(fn: () => Promise<T>): Promise<T> {
	if (globalThis.navigator?.locks) return navigator.locks.request('ck:session', fn);
	const change = lastChange.then(fn);
	lastChange = change.catch(() => {});
	return change;
}

/** Login with email/password via server proxy. Returns session or throws. */
export function login(email: string, password: string): Promise<AuthSession> {
	return withSessionLock(async () => {
		const res = await fetch('/api/auth/login', {
			method: 'POST',
			headers: SESSION_HEADERS,
			body: JSON.stringify({ email, password }),
			signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
		});

		if (!res.ok) {
			const err = await res.json().catch(() => ({ msg: res.statusText }));
			throw new AuthError(
				err.error_description || err.msg || err.detail || 'Login failed',
				typeof err.code === 'string' ? err.code : '',
				typeof err.email === 'string' ? err.email : ''
			);
		}

		const data = await res.json();
		storeSession(data);
		return { expires_at: data.expires_at, user: parseUser(data.user ?? {}) };
	});
}

/**
 * Remember the session an auth response started. Call it inside withSessionLock().
 *
 * `sentToken` is the old refresh token a refresh used. Old tokens that changed since then came
 * from a tab that still runs the old version, so they stay for the next refresh.
 */
export function storeSession(data: Record<string, unknown>, sentToken?: string | null): void {
	if (data.access_token) {
		// An API older than 2.0.0, while the server is being updated: it knows no cookies.
		localStorage.setItem(TOKEN_KEY, data.access_token as string);
		localStorage.setItem(REFRESH_KEY, data.refresh_token as string);
		pausedUntil = Date.now() + OLD_API_PAUSE_MS;
	} else {
		localStorage.setItem(MARKER_KEY, String(Date.now() + (Number(data.expires_in) || 3600) * 1000));
		if (sentToken === undefined || localStorage.getItem(REFRESH_KEY) === sentToken) clearOldTokens();
		pausedUntil = 0;
	}
	if (data.user) localStorage.setItem(USER_KEY, JSON.stringify(parseUser(data.user as Record<string, unknown>)));
	localStorage.removeItem(SIGNOUT_KEY);
}

let refreshing: Promise<SessionState> | null = null;
/** No refresh before this time, so a failing one is not repeated by every request. */
let pausedUntil = 0;

/**
 * Renew the sign-in. Calls made while one is running share its result.
 *
 * `restore` also tries when the stored user is missing (see isInterrupted).
 */
export function refreshSession({ restore = false } = {}): Promise<SessionState> {
	if (refreshing) return refreshing;
	if (!restore && !hasSession()) return Promise.resolve('over');
	if (Date.now() < pausedUntil) return Promise.resolve('later');
	const before = expiresAt();
	refreshing = withSessionLock(() => runRefresh(before, restore)).finally(() => {
		refreshing = null;
	});
	return refreshing;
}

async function runRefresh(before: number, restore: boolean): Promise<SessionState> {
	const renewedElsewhere = () =>
		!localStorage.getItem(REFRESH_KEY) && expiresAt() !== before && expiresAt() > Date.now();

	let sent: string | null = null;
	for (let attempt = 0; attempt < 2; attempt++) {
		// Two tabs can refresh at once on plain http. If this one was refused, give the other a moment.
		if (attempt) await new Promise((resolve) => setTimeout(resolve, RETRY_401_MS));
		sent = localStorage.getItem(REFRESH_KEY);
		if (!sent && !restore && !hasSession()) return 'over';
		if (renewedElsewhere()) return 'ok';
		const result = await requestRefresh(sent);
		if (result !== 'refused') return result;
	}
	if (renewedElsewhere()) return 'ok';
	if (localStorage.getItem(REFRESH_KEY) !== sent) return later();
	if (sent && expiresAt()) {
		// The old tokens are dead, but the cookies may still be good.
		clearOldTokens();
		const result = await requestRefresh(null);
		if (result !== 'refused') return result;
	}
	// No /logout here: another tab may have just stored newer cookies.
	clearSession();
	return 'over';
}

/** One refresh request. Only `refused` and a ban say anything about the session. */
async function requestRefresh(oldRefreshToken: string | null): Promise<SessionState | 'refused'> {
	try {
		const res = await fetch('/api/auth/refresh', {
			method: 'POST',
			headers: oldRefreshToken ? { ...SESSION_HEADERS, 'X-Refresh-Token': oldRefreshToken } : SESSION_HEADERS,
			signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
		});
		if (res.ok) {
			storeSession(await res.json(), oldRefreshToken);
			return 'ok';
		}
		if (res.status === 401) return 'refused';
		if (res.status === 403 && (await res.json()).code === 'banned') {
			clearSession();
			return 'over';
		}
	} catch {
		// Offline, timed out or not an answer from the API.
	}
	return later();
}

function later(): SessionState {
	pausedUntil = Date.now() + LATER_PAUSE_MS;
	return 'later';
}

/** Renew the sign-in if it ends within `minMs`, or if it still uses old tokens. */
export async function ensureSession(minMs = 60_000): Promise<SessionState> {
	if (!hasSession()) return 'over';
	return hasOldTokens() || expiresAt() < Date.now() + minMs ? refreshSession() : 'ok';
}

/** The access token of a session that is not in cookies yet, for the Authorization header. */
export function oldToken(): string | null {
	return localStorage.getItem(TOKEN_KEY);
}

/** True if the access cookie has run out. */
export function cookieExpired(): boolean {
	return !hasOldTokens() && expiresAt() <= Date.now();
}

/** Get the stored user without a network call. */
export function getStoredUser(): AuthUser | null {
	const raw = localStorage.getItem(USER_KEY);
	if (!raw) return null;
	try {
		return JSON.parse(raw);
	} catch {
		return null;
	}
}

/** Sign out. Without a connection, finishSignOut() ends the session on a later visit. */
export async function logout(): Promise<void> {
	await withSessionLock(async () => {
		const access = localStorage.getItem(TOKEN_KEY);
		const refresh = localStorage.getItem(REFRESH_KEY);
		localStorage.setItem(SIGNOUT_KEY, '1');
		clearSession();
		void clearOldMediaCookie();
		await requestLogout({
			...(access && { Authorization: `Bearer ${access}` }),
			...(refresh && { 'X-Refresh-Token': refresh }),
		});
	});
}

/** Complete a sign-out that could not reach the server. */
export async function finishSignOut(): Promise<void> {
	if (!localStorage.getItem(SIGNOUT_KEY)) return;
	await withSessionLock(async () => {
		// Somebody may have signed in while this waited.
		if (localStorage.getItem(SIGNOUT_KEY)) await requestLogout({});
	});
}

/** Version 2.0.0 put a cookie for previews on the file host, where /logout cannot reach it. */
async function clearOldMediaCookie(): Promise<void> {
	const base = getFileTransferBase();
	if (!base) return;
	await fetch(`${base}/api/auth/media-cookie/clear`, {
		method: 'POST',
		credentials: 'include',
		keepalive: true,
		signal: AbortSignal.timeout(LOGOUT_TIMEOUT_MS),
	}).catch(() => {});
}

async function requestLogout(headers: Record<string, string>): Promise<void> {
	try {
		const res = await fetch('/api/auth/logout', {
			method: 'POST',
			headers,
			signal: AbortSignal.timeout(LOGOUT_TIMEOUT_MS),
		});
		if (res.ok) localStorage.removeItem(SIGNOUT_KEY);
	} catch {
		// Still marked as pending, so the next visit tries again.
	}
}

/** Get the active org_id. Falls back to first org from stored user. */
export function getActiveOrgId(): string | null {
	return localStorage.getItem(ORG_KEY) || getStoredUser()?.org_ids?.[0] || null;
}

/** Set the active org_id. */
export function setActiveOrgId(orgId: string): void {
	localStorage.setItem(ORG_KEY, orgId);
}

/** Check if a session exists (not necessarily valid). */
export function hasSession(): boolean {
	return hasOldTokens() || (expiresAt() > 0 && !!localStorage.getItem(USER_KEY));
}

/**
 * True if the cookies may still hold a session but its user is gone. A tab running version 2.0.0
 * leaves this behind, either by signing out or by losing track of the session.
 */
export function isInterrupted(): boolean {
	return !hasSession() && expiresAt() > 0;
}

/** When the access cookie runs out, in ms. 0 if there is none. */
function expiresAt(): number {
	return Number(localStorage.getItem(MARKER_KEY)) || 0;
}

function hasOldTokens(): boolean {
	return !!(localStorage.getItem(TOKEN_KEY) || localStorage.getItem(REFRESH_KEY));
}

/** Read the user from a GoTrue user (login, refresh) or from our own user record (verify). */
function parseUser(user: Record<string, unknown>): AuthUser {
	const appMeta = (user.app_metadata as Record<string, unknown>) ?? {};
	const userMeta = (user.user_metadata as Record<string, unknown>) ?? {};
	return {
		id: (user.id ?? user.user_id ?? '') as string,
		email: (user.email ?? '') as string,
		name: (userMeta.name ?? user.name ?? '') as string,
		tier: (appMeta.tier ?? user.tier ?? 'pending') as string,
		org_ids: (appMeta.org_ids ?? user.org_ids ?? []) as string[],
	};
}

function clearOldTokens(): void {
	localStorage.removeItem(TOKEN_KEY);
	localStorage.removeItem(REFRESH_KEY);
}

function clearSession(): void {
	clearOldTokens();
	localStorage.removeItem(MARKER_KEY);
	localStorage.removeItem(USER_KEY);
	localStorage.removeItem(ORG_KEY);
}
