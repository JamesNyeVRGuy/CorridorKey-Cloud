'use client';

import { useEffect, useRef, useState } from 'react';
import { useDialogFocus } from '@/lib/useDialogFocus';
import styles from './KeyboardHelp.module.css';

const SHORTCUTS = [
	{ keys: '?', desc: 'Toggle this help' },
	{ keys: '← →', desc: 'Previous/next frame' },
	{ keys: 'Home / End', desc: 'First/last frame' },
	{ keys: 'I / O', desc: 'Mark in/out (sets the frame range)' },
	{ keys: 'Shift+I / O', desc: 'Jump to in/out' },
	{ keys: 'Alt+X', desc: 'Clear in/out' },
	{ keys: '1 2 4', desc: 'Zoom fit / 200% / 400%' },
	{ keys: 'F', desc: 'Toggle full-resolution frame' },
	{ keys: 'B / H / N', desc: 'Background / histogram / onion skin' },
	{ keys: 'W', desc: 'Wipe compare (again: side by side)' },
	{ keys: 'Esc', desc: 'Close dialogs' },
];

export default function KeyboardHelp() {
	const [visible, setVisible] = useState(false);
	const overlayRef = useRef<HTMLDivElement | null>(null);
	const closeRef = useRef<HTMLButtonElement>(null);

	useDialogFocus(overlayRef, {
		open: visible,
		onEscape: () => setVisible(false),
		initialFocus: closeRef,
	});

	useEffect(() => {
		function onKeydown(e: KeyboardEvent) {
			const target = e.target;
			if (
				target instanceof HTMLInputElement ||
				target instanceof HTMLTextAreaElement ||
				target instanceof HTMLSelectElement
			)
				return;
			if (e.key === '?' && !e.ctrlKey && !e.metaKey) {
				const openModal = document.querySelector('[aria-modal="true"]');
				if (openModal && openModal !== overlayRef.current) return;
				e.preventDefault();
				setVisible((v) => !v);
			}
		}
		window.addEventListener('keydown', onKeydown);
		return () => window.removeEventListener('keydown', onKeydown);
	}, []);

	if (!visible) return null;

	return (
		<div
			ref={overlayRef}
			className={styles['kb-overlay']}
			role="dialog"
			aria-modal="true"
			aria-label="Keyboard shortcuts"
			tabIndex={-1}
			onClick={() => setVisible(false)}
		>
			<div className={styles['kb-panel']} onClick={(e) => e.stopPropagation()}>
				<div className={styles['kb-header']}>
					<h2>Keyboard Shortcuts</h2>
					<button
						type="button"
						ref={closeRef}
						className={styles['kb-close']}
						onClick={() => setVisible(false)}
						aria-label="Close keyboard shortcuts"
					>
						&times;
					</button>
				</div>
				<div className={styles['kb-list']}>
					{SHORTCUTS.map((s) => (
						<div key={s.keys} className={styles['kb-row']}>
							<kbd className={styles['kb-kbd']}>{s.keys}</kbd>
							<span>{s.desc}</span>
						</div>
					))}
				</div>
			</div>
		</div>
	);
}
