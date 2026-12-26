'use client';

import { useEffect } from 'react';
import { isChunkLoadError, isNextStaticUrl, shouldReloadOnce } from '@/lib/chunkRecovery';

export default function ChunkLoadRecovery() {
	useEffect(() => {
		const reloadIfAllowed = () => {
			if (shouldReloadOnce()) {
				window.location.reload();
			}
		};

		const onUnhandledRejection = (event: PromiseRejectionEvent) => {
			if (isChunkLoadError(event.reason)) {
				reloadIfAllowed();
			}
		};

		const onError = (event: Event) => {
			const target = event.target;
			if (target instanceof HTMLScriptElement && isNextStaticUrl(target.src)) {
				reloadIfAllowed();
				return;
			}
			if (target instanceof HTMLLinkElement && isNextStaticUrl(target.href)) {
				reloadIfAllowed();
				return;
			}
			if (event instanceof ErrorEvent && isChunkLoadError(event.error ?? event.message)) {
				reloadIfAllowed();
			}
		};

		window.addEventListener('unhandledrejection', onUnhandledRejection);
		window.addEventListener('error', onError, true);

		return () => {
			window.removeEventListener('unhandledrejection', onUnhandledRejection);
			window.removeEventListener('error', onError, true);
		};
	}, []);

	return null;
}
