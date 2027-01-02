/**
 * Lifecycle of the tab's single live-updates socket: ref-counted, suspended
 * while the tab is hidden, reconnected with jittered exponential backoff and
 * authenticated by its first message. It subscribes to the union of the topics
 * its consumers ask for (see web/api/ws_topics.py). Browser access is injected so the timing
 * rules can be tested under node.
 */

export interface WSMessage {
	type: string;
	data: Record<string, unknown>;
}

export const BACKOFF_BASE_MS = 1_000;
export const BACKOFF_CAP_MS = 30_000;
/** Spread of the first reconnect after the API says it is restarting. */
export const RESTART_SPREAD_MS = 5_000;
export const STABLE_AFTER_MS = 10_000;
export const HIDDEN_CLOSE_MS = 45_000;
/** Keeps the socket across a navigation from one live page to another. */
export const RELEASE_GRACE_MS = 1_000;
/** Data fetched this recently is not refetched when the first connection opens. */
export const FRESH_FETCH_MS = 5_000;

export const CLOSE_RESTART = 1012;
export const CLOSE_AUTH = 4001;
export const CLOSE_BANNED = 4003;

const OPEN = 1;

/** Full jitter: anywhere between 0 and the capped exponential ceiling. */
export function backoffDelay(attempt: number, random: () => number = Math.random): number {
	return random() * Math.min(BACKOFF_CAP_MS, BACKOFF_BASE_MS * 2 ** attempt);
}

/**
 * Whether an accepted connection needs no refetch: it is the first one, and
 * the data was only just loaded. A reconnect always refetches.
 */
export function skipResync(first: boolean, fetchedAt: number, now: number = Date.now()): boolean {
	return first && now - fetchedAt < FRESH_FETCH_MS;
}

export interface SocketLike {
	readyState: number;
	send(data: string): void;
	close(): void;
	onopen: (() => void) | null;
	onmessage: ((event: { data: string }) => void) | null;
	onclose: ((event: { code: number }) => void) | null;
	onerror: (() => void) | null;
}

export interface LiveSocketDeps {
	createSocket(): SocketLike;
	/** Token for the auth message; null to use the session cookie. */
	getToken(): Promise<string | null>;
	/** The server refused the sign-in. Renew it. */
	recoverAuth(): Promise<'ok' | 'later' | 'over'>;
	/** The session is over: send the user to login. */
	expireSession(): void;
	isHidden(): boolean;
	onVisibilityChange(listener: () => void): () => void;
	random?: () => number;
}

export interface LiveStatus {
	/** At least one component wants live updates. */
	active: boolean;
	/** The server has accepted the connection. */
	connected: boolean;
}

type Timer = ReturnType<typeof setTimeout> | null;

/**
 * Runs when the server confirms topics it was not already sending on this
 * connection: all of them after a (re)connect, the added ones otherwise. Events
 * on those topics may have been missed. `first` is true on the first connection.
 */
export type SyncListener = (gained: ReadonlySet<string>, first: boolean) => void;

export function createLiveSocket(deps: LiveSocketDeps) {
	const messageListeners = new Set<(msg: WSMessage) => void>();
	const syncListeners = new Set<SyncListener>();
	const statusListeners = new Set<() => void>();

	let status: LiveStatus = { active: false, connected: false };
	let refs = 0;
	/** How many consumers want each topic. */
	const wanted = new Map<string, number>();
	/** The topics last sent on this connection, and last confirmed by the server. */
	let sent = '[]';
	let confirmed: ReadonlySet<string> = new Set();
	let syncQueued = false;
	let firstConnection = true;
	let socket: SocketLike | null = null;
	let attempts = 0;
	/** Closed because the tab stayed hidden. */
	let suspended = false;
	/** The server refused us for good; no retries until restarted. */
	let halted = false;
	let authRetried = false;
	let everConnected = false;
	/** Bumped on stop so late async results are ignored. */
	let generation = 0;
	let unsubscribeVisibility: (() => void) | null = null;
	let reconnectTimer: Timer = null;
	let stableTimer: Timer = null;
	let hiddenTimer: Timer = null;
	let releaseTimer: Timer = null;

	function setStatus(next: Partial<LiveStatus>) {
		const merged = { ...status, ...next };
		if (merged.active === status.active && merged.connected === status.connected) return;
		status = merged;
		for (const listener of statusListeners) listener();
	}

	function cancel(timer: Timer): null {
		if (timer !== null) clearTimeout(timer);
		return null;
	}

	function forgetSocket() {
		socket = null;
		sent = '[]';
		confirmed = new Set();
		stableTimer = cancel(stableTimer);
		setStatus({ connected: false });
	}

	function closeSocket() {
		const current = socket;
		reconnectTimer = cancel(reconnectTimer);
		forgetSocket();
		current?.close();
	}

	function scheduleReconnect(restarting = false) {
		if (!unsubscribeVisibility || suspended || halted || reconnectTimer !== null) return;
		// A restart drops every client at once: spread them out.
		const delay = restarting
			? (deps.random ?? Math.random)() * RESTART_SPREAD_MS
			: backoffDelay(attempts, deps.random);
		attempts++;
		reconnectTimer = setTimeout(() => {
			reconnectTimer = null;
			open();
		}, delay);
	}

	async function handleAuthClose() {
		halted = true;
		// Refused right after a renewal. API requests decide whether the session is over.
		if (authRetried) return;
		const started = generation;
		const state = await deps.recoverAuth();
		if (started !== generation) return;
		if (state === 'over') {
			deps.expireSession();
			return;
		}
		// `later` says nothing about the session, so keep trying.
		authRetried = state === 'ok';
		halted = false;
		scheduleReconnect();
	}

	function handleReady() {
		// Only the transition counts: a repeated frame must not restart the
		// stability timer, refetch, or renew the auth retry budget.
		if (status.connected) return;
		authRetried = false;
		stableTimer = cancel(stableTimer);
		stableTimer = setTimeout(() => {
			attempts = 0;
		}, STABLE_AFTER_MS);
		firstConnection = !everConnected;
		everConnected = true;
		setStatus({ connected: true });
		sendTopics();
	}

	/** Tell the server the current union, if it differs from what it was told. */
	function sendTopics() {
		if (!socket || !status.connected) return;
		const topics = [...wanted.keys()].sort();
		const next = JSON.stringify(topics);
		if (next === sent) return;
		sent = next;
		socket.send(JSON.stringify({ type: 'subscribe', topics }));
	}

	/** Deferred, so one page releasing as the next acquires sends nothing in between. */
	function queueTopics() {
		if (syncQueued) return;
		syncQueued = true;
		queueMicrotask(() => {
			syncQueued = false;
			sendTopics();
		});
	}

	function handleSubscribed(topics: unknown) {
		if (!Array.isArray(topics)) return;
		const next = new Set<string>(topics);
		const gained = new Set([...next].filter((topic) => !confirmed.has(topic)));
		confirmed = next;
		if (!gained.size) return;
		for (const listener of syncListeners) listener(gained, firstConnection);
	}

	function open() {
		if (socket || suspended || halted) return;
		const current = deps.createSocket();
		socket = current;

		current.onopen = () => {
			void deps
				.getToken()
				.then((token) => {
					if (socket !== current || current.readyState !== OPEN) return;
					current.send(JSON.stringify({ type: 'auth', token: token ?? '' }));
				})
				.catch(() => current.close());
		};
		current.onmessage = (event) => {
			if (socket !== current) return;
			try {
				const msg: WSMessage = JSON.parse(event.data);
				if (msg.type === 'ready') handleReady();
				else if (msg.type === 'subscribed') handleSubscribed(msg.data.topics);
				else for (const listener of messageListeners) listener(msg);
			} catch {
				// ignore malformed messages
			}
		};
		current.onclose = (event) => {
			if (socket !== current) return;
			forgetSocket();
			if (event.code === CLOSE_AUTH) void handleAuthClose();
			else if (event.code === CLOSE_BANNED) halted = true;
			else scheduleReconnect(event.code === CLOSE_RESTART);
		};
		current.onerror = () => current.close();
	}

	function handleVisibility() {
		if (deps.isHidden()) {
			if (suspended || hiddenTimer !== null) return;
			hiddenTimer = setTimeout(() => {
				hiddenTimer = null;
				suspended = true;
				closeSocket();
			}, HIDDEN_CLOSE_MS);
			return;
		}
		hiddenTimer = cancel(hiddenTimer);
		if (!suspended) return;
		suspended = false;
		attempts = 0;
		open();
	}

	function stop() {
		releaseTimer = null;
		generation++;
		unsubscribeVisibility?.();
		unsubscribeVisibility = null;
		hiddenTimer = cancel(hiddenTimer);
		closeSocket();
		attempts = 0;
		suspended = false;
		halted = false;
		authRetried = false;
		everConnected = false;
		setStatus({ active: false });
	}

	function subscribe<T>(set: Set<T>, listener: T): () => void {
		set.add(listener);
		return () => {
			set.delete(listener);
		};
	}

	return {
		/** Ask for live updates on some topics. Returns the matching release. */
		acquire(topics: readonly string[] = []): () => void {
			refs++;
			for (const topic of topics) wanted.set(topic, (wanted.get(topic) ?? 0) + 1);
			queueTopics();
			releaseTimer = cancel(releaseTimer);
			if (!unsubscribeVisibility) {
				unsubscribeVisibility = deps.onVisibilityChange(handleVisibility);
				setStatus({ active: true });
				open();
				handleVisibility();
			}
			let released = false;
			return () => {
				if (released) return;
				released = true;
				for (const topic of topics) {
					const count = wanted.get(topic)! - 1;
					if (count) wanted.set(topic, count);
					else wanted.delete(topic);
				}
				queueTopics();
				if (--refs === 0) releaseTimer = setTimeout(stop, RELEASE_GRACE_MS);
			};
		},
		onMessage: (listener: (msg: WSMessage) => void) => subscribe(messageListeners, listener),
		/** Refetch anything that may have been missed. */
		onSync: (listener: SyncListener) => subscribe(syncListeners, listener),
		/** The union of what consumers currently ask for. */
		getTopics: (): ReadonlySet<string> => new Set(wanted.keys()),
		onStatus: (listener: () => void) => subscribe(statusListeners, listener),
		getStatus: (): LiveStatus => status,
	};
}
