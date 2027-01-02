/** Browser wiring for the tab's live-updates socket (CRKY-13). */

import { oldToken, refreshSession } from './auth';
import { createLiveSocket, type LiveStatus, type SocketLike } from './liveSocket';

export type { LiveStatus, WSMessage } from './liveSocket';

export const pageVisibility = {
	isHidden: () => document.visibilityState === 'hidden',
	onVisibilityChange(listener: () => void) {
		document.addEventListener('visibilitychange', listener);
		return () => document.removeEventListener('visibilitychange', listener);
	},
};

export const liveSocket = createLiveSocket({
	createSocket() {
		const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
		// No token in the URL: it would end up in proxy and access logs.
		return new WebSocket(`${proto}//${window.location.host}/ws`) as unknown as SocketLike;
	},
	// No refresh here: the server read the cookie when the socket opened.
	getToken: async () => oldToken(),
	recoverAuth: () => refreshSession(),
	expireSession() {
		if (!window.location.pathname.startsWith('/login')) {
			// eslint-disable-next-line @next/next/no-location-assign-relative-destination -- hard redirect clears all client state, as in lib/api.ts
			window.location.href = '/login';
		}
	},
	...pageVisibility,
});

const SERVER_STATUS: LiveStatus = { active: false, connected: false };

export const getServerLiveStatus = () => SERVER_STATUS;
