'use client';

import { useEffect, useRef, type RefObject } from 'react';

const FOCUSABLE_SELECTOR = [
	'a[href]',
	'button:not([disabled])',
	'input:not([disabled])',
	'select:not([disabled])',
	'textarea:not([disabled])',
	'[tabindex]:not([tabindex="-1"])',
].join(',');

export interface UseDialogFocusOptions {
	open: boolean;
	onEscape?: () => void;
	initialFocus?: RefObject<HTMLElement | null>;
	returnFocusTo?: HTMLElement | null;
}

export function useDialogFocus(
	ref: RefObject<HTMLElement | null>,
	opts: UseDialogFocusOptions
): void {
	const { open, onEscape, initialFocus, returnFocusTo } = opts;

	const onEscapeRef = useRef(onEscape);
	const initialFocusRef = useRef(initialFocus);
	const returnFocusToRef = useRef(returnFocusTo);
	const previousActiveRef = useRef<HTMLElement | null>(null);

	useEffect(() => {
		onEscapeRef.current = onEscape;
		initialFocusRef.current = initialFocus;
		returnFocusToRef.current = returnFocusTo;
	}, [onEscape, initialFocus, returnFocusTo]);

	useEffect(() => {
		const container = ref.current;
		if (!open || !container) return;

		const active = document.activeElement;
		previousActiveRef.current =
			active instanceof HTMLElement && active !== document.body ? active : null;

		const focusables = (): HTMLElement[] =>
			Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
				(el) => el.getClientRects().length > 0
			);

		const ensureFocusable = (el: HTMLElement): HTMLElement => {
			if (el.tabIndex < 0 && !el.matches(FOCUSABLE_SELECTOR)) el.tabIndex = -1;
			return el;
		};

		const focusTarget = (): HTMLElement => {
			const initial = initialFocusRef.current?.current;
			if (initial && initial.isConnected) return initial;
			const first = focusables()[0];
			if (first) return first;
			return ensureFocusable(container);
		};

		focusTarget().focus();

		function onKeyDown(e: KeyboardEvent) {
			if (e.key === 'Escape') {
				e.preventDefault();
				e.stopPropagation();
				onEscapeRef.current?.();
				return;
			}
			if (e.key !== 'Tab') return;
			const items = focusables();
			if (items.length === 0) {
				e.preventDefault();
				return;
			}
			const first = items[0];
			const last = items[items.length - 1];
			const activeEl = document.activeElement as HTMLElement | null;
			if (e.shiftKey) {
				if (activeEl === first || activeEl === container) {
					e.preventDefault();
					last.focus();
				}
			} else if (activeEl === last || activeEl === container) {
				e.preventDefault();
				first.focus();
			}
		}

		const onFocusOut = () => {
			requestAnimationFrame(() => {
				const activeEl = document.activeElement;
				if (!open || activeEl === document.body || activeEl === null) {
					container.focus();
				}
			});
		};

		container.addEventListener('keydown', onKeyDown);
		container.addEventListener('focusout', onFocusOut);

		return () => {
			container.removeEventListener('keydown', onKeyDown);
			container.removeEventListener('focusout', onFocusOut);
			const target = returnFocusToRef.current ?? previousActiveRef.current;
			if (target && target !== document.body && target.isConnected) target.focus();
		};
	}, [open, ref]);
}