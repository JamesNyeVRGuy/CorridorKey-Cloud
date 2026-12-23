'use client';

import { useEffect, useRef, useSyncExternalStore } from 'react';
import { skipResync } from './liveSocket';
import { getServerLiveStatus, liveSocket, type LiveStatus } from './ws';

/**
 * Receive live updates on `topics` while the calling page is mounted.
 *
 * `onResync` runs when events on these topics may have been missed: after every
 * reconnect, and when a topic is added to an open socket. It is skipped on the
 * first connection if the page's own fetch is still current. Pages holding their
 * own live state refetch it there. The shared stores are refetched by AppShell.
 */
export function useLiveUpdates(topics: readonly string[], onResync?: () => void): void {
	const callback = useRef(onResync);
	useEffect(() => {
		callback.current = onResync;
	});
	// Callers pass a new array on every render; only its contents matter.
	const key = JSON.stringify(topics);
	useEffect(() => {
		const own: string[] = JSON.parse(key);
		const mountedAt = Date.now();
		const unsubscribe = liveSocket.onSync((gained, first) => {
			if (own.some((topic) => gained.has(topic)) && !skipResync(first, mountedAt)) callback.current?.();
		});
		const release = liveSocket.acquire(own);
		return () => {
			unsubscribe();
			release();
		};
	}, [key]);
}

export function useLiveStatus(): LiveStatus {
	return useSyncExternalStore(liveSocket.onStatus, liveSocket.getStatus, getServerLiveStatus);
}
