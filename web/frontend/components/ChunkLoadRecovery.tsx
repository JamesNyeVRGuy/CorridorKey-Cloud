'use client';

import { useEffect } from 'react';
import {
	CHUNK_RECOVERY_MOUNTED_FLAG,
	isChunkLoadError,
	isNextStaticUrl,
	isStylesheetLink,
	shouldReloadOnce,
} from '@/lib/chunkRecovery';

type WindowWithFlag = Window & {
	[CHUNK_RECOVERY_MOUNTED_FLAG]?: boolean;
};

export default function ChunkLoadRecovery() {
	useEffect(() => {
		const win = window as WindowWithFlag;
		win[CHUNK_RECOVERY_MOUNTED_FLAG] = true;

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
			if (
				target instanceof HTMLLinkElement &&
				isStylesheetLink(target.rel) &&
				isNextStaticUrl(target.href)
			) {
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
			win[CHUNK_RECOVERY_MOUNTED_FLAG] = false;
		};
	}, []);

	return null;
}
