'use client';

import {
	useCallback,
	useEffect,
	useRef,
	type KeyboardEvent as ReactKeyboardEvent,
} from 'react';
import styles from './ContextMenu.module.css';

export interface MenuItem {
	label: string;
	icon?: string;
	danger?: boolean;
	disabled?: boolean;
	/** Non-interactive group label (e.g. "Move to folder"). */
	header?: boolean;
	action?: () => void;
}

interface ContextMenuProps {
	items?: MenuItem[];
	x?: number;
	y?: number;
	/**
	 * Controlled visibility. The original component used Svelte's $bindable;
	 * here the parent owns the state and receives changes via onVisibleChange.
	 */
	visible?: boolean;
	onVisibleChange?: (visible: boolean) => void;
}

const ENABLED_ITEM_SELECTOR =
	'[role="menuitem"]:not([aria-disabled="true"]):not([disabled])';

export default function ContextMenu({
	items = [],
	x = 0,
	y = 0,
	visible = false,
	onVisibleChange,
}: ContextMenuProps) {
	const menuRef = useRef<HTMLDivElement | null>(null);
	const openedAtRef = useRef(0);
	const openerRef = useRef<HTMLElement | null>(null);
	const didFocusRef = useRef(false);

	const closeMenu = useCallback(() => {
		onVisibleChange?.(false);
	}, [onVisibleChange]);

	const closeAndRestore = useCallback(() => {
		closeMenu();
		const opener = openerRef.current;
		openerRef.current = null;
		if (opener && opener !== document.body && opener.isConnected) {
			opener.focus();
		}
	}, [closeMenu]);

	// Record the opener when the menu opens so focus can be handed back on close.
	useEffect(() => {
		if (!visible) return;
		openedAtRef.current = Date.now();
		didFocusRef.current = false;
		const active = document.activeElement;
		openerRef.current =
			active instanceof HTMLElement && active !== document.body
				? active
				: null;
	}, [visible]);

	// svelte:window onclick / onkeydown, attached only while the menu is visible.
	useEffect(() => {
		if (!visible) return;
		function onClickOutside(e: MouseEvent) {
			// Ignore the same click that opened the menu (button → window bubble)
			if (Date.now() - openedAtRef.current < 50) return;
			const menuEl = menuRef.current;
			if (!menuEl || menuEl.contains(e.target as Node)) return;
			const target = e.target as HTMLElement | null;
			const landedOnFocusable =
				!!target &&
				(target.matches('a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])') ||
					!!target.closest(
						'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])',
					));
			if (landedOnFocusable) {
				// The clicked element will take focus; do not steal it back.
				openerRef.current = null;
				closeMenu();
			} else {
				closeAndRestore();
			}
		}
		function onWindowKeydown(e: KeyboardEvent) {
			if (e.key !== 'Escape') return;
			e.preventDefault();
			closeAndRestore();
		}
		window.addEventListener('click', onClickOutside);
		window.addEventListener('keydown', onWindowKeydown);
		return () => {
			window.removeEventListener('click', onClickOutside);
			window.removeEventListener('keydown', onWindowKeydown);
		};
	}, [visible, closeMenu, closeAndRestore]);

	// Adjust position to stay in viewport; focus the first enabled item once.
	useEffect(() => {
		if (!visible) return;
		const id = requestAnimationFrame(() => {
			const menuEl = menuRef.current;
			if (!menuEl) return;
			const rect = menuEl.getBoundingClientRect();
			if (rect.right > window.innerWidth) {
				menuEl.style.left = `${x - rect.width}px`;
			}
			if (rect.bottom > window.innerHeight) {
				menuEl.style.top = `${y - rect.height}px`;
			}
			if (!didFocusRef.current) {
				didFocusRef.current = true;
				menuEl.querySelector<HTMLElement>(ENABLED_ITEM_SELECTOR)?.focus();
			}
		});
		return () => cancelAnimationFrame(id);
	}, [visible, x, y]);

	function moveFocus(direction: number | 'first' | 'last') {
		const menuEl = menuRef.current;
		if (!menuEl) return;
		const enabled = Array.from(
			menuEl.querySelectorAll<HTMLElement>(ENABLED_ITEM_SELECTOR),
		);
		if (enabled.length === 0) return;
		const current = enabled.indexOf(document.activeElement as HTMLElement);
		let next: number;
		if (direction === 'first') {
			next = 0;
		} else if (direction === 'last') {
			next = enabled.length - 1;
		} else if (current === -1) {
			next = direction > 0 ? 0 : enabled.length - 1;
		} else {
			next = (current + direction + enabled.length) % enabled.length;
		}
		enabled[next].focus();
	}

	function handleMenuKeyDown(e: ReactKeyboardEvent<HTMLDivElement>) {
		switch (e.key) {
			case 'ArrowDown':
				e.preventDefault();
				moveFocus(1);
				break;
			case 'ArrowUp':
				e.preventDefault();
				moveFocus(-1);
				break;
			case 'Home':
				e.preventDefault();
				moveFocus('first');
				break;
			case 'End':
				e.preventDefault();
				moveFocus('last');
				break;
			case 'Tab':
				e.preventDefault();
				closeAndRestore();
				break;
		}
	}

	function handleClick(item: MenuItem) {
		if (item.disabled) return;
		closeAndRestore();
		item.action?.();
	}

	if (!visible || items.length === 0) return null;

	return (
		<div
			ref={menuRef}
			role="menu"
			aria-orientation="vertical"
			className={styles['context-menu']}
			style={{ left: `${x}px`, top: `${y}px` }}
			onKeyDown={handleMenuKeyDown}
		>
			{items.map((item, i) =>
				item.label === '---' ? (
					<div
						key={`sep-${i}`}
						role="separator"
						className={styles.separator}
					/>
				) : item.header ? (
					<div
						key={`header-${i}`}
						role="presentation"
						className={styles['menu-header']}
					>
						{item.label}
					</div>
				) : (
					<button
						key={`item-${i}`}
						type="button"
						role="menuitem"
						tabIndex={-1}
						aria-disabled={item.disabled || undefined}
						disabled={item.disabled}
						className={[
							styles['menu-item'],
							item.danger ? styles.danger : '',
							item.disabled ? styles.disabled : '',
						]
							.filter(Boolean)
							.join(' ')}
						onClick={() => handleClick(item)}
					>
						{item.label}
					</button>
				),
			)}
		</div>
	);
}