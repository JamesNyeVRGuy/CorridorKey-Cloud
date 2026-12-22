'use client';

import { useEffect, useState } from 'react';
import styles from './KeyboardHelp.module.css';

const SHORTCUTS = [
	{ keys: '?', desc: 'Toggle this help' },
	{ keys: 'Space', desc: 'Play/pause (frame viewer)' },
	{ keys: '← →', desc: 'Previous/next frame' },
	{ keys: 'Home / End', desc: 'First/last frame' },
	{ keys: 'Esc', desc: 'Close dialogs' },
];

export default function KeyboardHelp() {
	const [visible, setVisible] = useState(false);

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
				e.preventDefault();
				setVisible((v) => !v);
			}
			if (e.key === 'Escape') {
				setVisible(false);
			}
		}
		window.addEventListener('keydown', onKeydown);
		return () => window.removeEventListener('keydown', onKeydown);
	}, []);

	if (!visible) return null;

	return (
		<div
			className={styles['kb-overlay']}
			role="dialog"
			aria-modal="true"
			aria-label="Keyboard shortcuts"
			tabIndex={-1}
			onClick={() => setVisible(false)}
			onKeyDown={(e) => {
				if (e.key === 'Escape') setVisible(false);
			}}
		>
			<div
				className={styles['kb-panel']}
				role="document"
				onClick={(e) => e.stopPropagation()}
				onKeyDown={(e) => e.stopPropagation()}
			>
				<div className={styles['kb-header']}>
					<h2>Keyboard Shortcuts</h2>
					<button
						type="button"
						className={styles['kb-close']}
						onClick={() => setVisible(false)}
						aria-label="Close"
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