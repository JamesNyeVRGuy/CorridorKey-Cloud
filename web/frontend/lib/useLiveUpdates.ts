'use client';

import { useEffect, useRef, useSyncExternalStore } from 'react';
import { skipResync } from './liveSocket';
import { getServerLiveStatus, liveSocket, type LiveStatus } from './ws';

/**
 * Keep the live-updates socket open while the calling page is mounted.
 *
 * `onReconnect` runs each time the server accepts a connection, except a first
 * one so soon after mount that the page's own fetch is still current. Events sent while there was no socket are lost, so pages holding
 * their own live state refetch it there. The shared stores are refetched by
 * AppShell.
 */
export function useLiveUpdates(onReconnect?: () => void): void {
	const callback = useRef(onReconnect);
	useEffect(() => {
		callback.current = onReconnect;
	});
	useEffect(() => {
		const mountedAt = Date.now();
		const unsubscribe = liveSocket.onReady((first) => {
			if (!skipResync(first, mountedAt)) callback.current?.();
		});
		const release = liveSocket.acquire();
		return () => {
			unsubscribe();
			release();
		};
	}, []);
}

export function useLiveStatus(): LiveStatus {
	return useSyncExternalStore(liveSocket.onStatus, liveSocket.getStatus, getServerLiveStatus);
}
