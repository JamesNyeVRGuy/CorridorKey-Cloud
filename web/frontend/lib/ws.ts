/** Browser wiring for the tab's live-updates socket (CRKY-13). */

import { getToken, hasSession, logout, refreshToken } from './auth';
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
	getToken,
	// Same as a 401 from the API: try one refresh. A refresh that failed
	// without clearing the session (network error) is worth another attempt.
	recoverAuth: async () => !!(await refreshToken()) || hasSession(),
	expireSession() {
		void logout().then(() => {
			if (!window.location.pathname.startsWith('/login')) {
				// eslint-disable-next-line @next/next/no-location-assign-relative-destination -- hard redirect clears all client state, as in lib/api.ts
				window.location.href = '/login';
			}
		});
	},
	...pageVisibility,
});

const SERVER_STATUS: LiveStatus = { active: false, connected: false };

export const getServerLiveStatus = () => SERVER_STATUS;
