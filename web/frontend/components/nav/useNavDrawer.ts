'use client';

import { useCallback, useEffect, useRef, useState } from 'react';

const COLLAPSE_KEY = 'ck:nav_collapsed';

/**
 * State for the app navigation: a persisted desktop collapse flag and a
 * mobile off-canvas drawer (Escape closes, focus moves in and is restored,
 * route change closes, the page behind is made inert while open).
 */
export function useNavDrawer(pathname: string) {
	const [open, setOpen] = useState(false);
	const [collapsed, setCollapsed] = useState(false);
	const menuButtonRef = useRef<HTMLButtonElement>(null);
	const navRef = useRef<HTMLElement>(null);
	const wasOpen = useRef(false);

	useEffect(() => {
		try {
			setCollapsed(window.localStorage.getItem(COLLAPSE_KEY) === '1');
		} catch {
			// storage unavailable: keep the default
		}
	}, []);

	const toggleCollapsed = useCallback(() => {
		setCollapsed((prev) => {
			const next = !prev;
			try {
				window.localStorage.setItem(COLLAPSE_KEY, next ? '1' : '0');
			} catch {
				// ignore
			}
			return next;
		});
	}, []);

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
				if (e.key === 'Escape') setOpen(false);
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

	return { open, close, toggle, collapsed, toggleCollapsed, menuButtonRef, navRef };
}
