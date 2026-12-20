'use client';

import { useCallback, useEffect, useRef } from 'react';
import styles from './ContextMenu.module.css';

export interface MenuItem {
	label: string;
	icon?: string;
	danger?: boolean;
	disabled?: boolean;
	action: () => void;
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

export default function ContextMenu({
	items = [],
	x = 0,
	y = 0,
	visible = false,
	onVisibleChange,
}: ContextMenuProps) {
	const menuRef = useRef<HTMLDivElement | null>(null);
	const openedAtRef = useRef(0);

	const close = useCallback(() => {
		onVisibleChange?.(false);
	}, [onVisibleChange]);

	// Remember when the menu opened so the opening click can be ignored.
	useEffect(() => {
		if (visible) openedAtRef.current = Date.now();
	}, [visible]);

	// svelte:window onclick / onkeydown
	useEffect(() => {
		function onClickOutside(e: MouseEvent) {
			// Ignore the same click that opened the menu (button → window bubble)
			if (Date.now() - openedAtRef.current < 50) return;
			const menuEl = menuRef.current;
			if (menuEl && !menuEl.contains(e.target as Node)) {
				close();
			}
		}
		function onKeydown(e: KeyboardEvent) {
			if (e.key === 'Escape') close();
		}
		window.addEventListener('click', onClickOutside);
		window.addEventListener('keydown', onKeydown);
		return () => {
			window.removeEventListener('click', onClickOutside);
			window.removeEventListener('keydown', onKeydown);
		};
	}, [close]);

	// Adjust position to stay in viewport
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
		});
		return () => cancelAnimationFrame(id);
	}, [visible, x, y]);

	function handleClick(item: MenuItem) {
		if (item.disabled) return;
		close();
		item.action();
	}

	if (!visible || items.length === 0) return null;

	return (
		<div
			ref={menuRef}
			className={styles['context-menu']}
			style={{ left: `${x}px`, top: `${y}px` }}
		>
			{items.map((item, i) =>
				item.label === '---' ? (
					<div key={`sep-${i}`} className={styles.separator} />
				) : (
					<button
						key={`item-${i}`}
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
				)
			)}
		</div>
	);
}