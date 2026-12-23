'use client';

import { useCallback, useEffect, useRef, useState } from 'react';

/** Mobile off-canvas drawer state (Escape closes, focus moves in and is restored, route change closes). */
export function useNavDrawer(pathname: string) {
	const [open, setOpen] = useState(false);
	const menuButtonRef = useRef<HTMLButtonElement>(null);
	const navRef = useRef<HTMLElement>(null);
	const wasOpen = useRef(false);

	const close = useCallback(() => setOpen(false), []);
	const toggle = useCallback(() => setOpen((v) => !v), []);

	// Route change closes the drawer.
	useEffect(() => {
		setOpen(false);
	}, [pathname]);

	useEffect(() => {
		if (open) {
			wasOpen.current = true;
			navRef.current?.querySelector<HTMLElement>('a')?.focus();
			const onKey = (e: KeyboardEvent) => {
				if (e.key !== 'Escape') return;
				if (document.querySelector('[role="listbox"][data-state="open"], [role="menu"][data-state="open"]')) return;
				setOpen(false);
			};
			document.addEventListener('keydown', onKey);
			return () => document.removeEventListener('keydown', onKey);
		}
		if (wasOpen.current) {
			wasOpen.current = false;
			if (menuButtonRef.current?.getClientRects().length) {
				menuButtonRef.current.focus();
			}
		}
	}, [open]);

	// Desktop widths never use the drawer: drop it if the viewport grows.
	useEffect(() => {
		const mq = window.matchMedia('(min-width: 768px)');
		const onChange = () => {
			if (mq.matches) setOpen(false);
		};
		mq.addEventListener('change', onChange);
		return () => mq.removeEventListener('change', onChange);
	}, []);

	return { open, close, toggle, menuButtonRef, navRef };
}
