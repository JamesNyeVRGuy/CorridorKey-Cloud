'use client';

import { useState } from 'react';
import type { ReactNode } from 'react';
import styles from './AsyncState.module.css';

interface LoadingStateProps {
	label: string;
	rows?: number;
	variant?: 'rows' | 'card';
}

export function LoadingState({ label, rows = 3, variant = 'rows' }: LoadingStateProps) {
	const blocks = Array.from({ length: Math.max(0, rows) }, (_, i) => i);
	return (
		<div role="status" className={styles['loading']}>
			<span className={styles['visually-hidden']}>{label}</span>
			<div aria-hidden className={variant === 'card' ? styles['card'] : styles['rows']}>
				{blocks.map((i) => (
					<div key={i} className={styles['skeleton']} />
				))}
			</div>
		</div>
	);
}

interface LoadErrorProps {
	title: string;
	message: string;
	onRetry: () => Promise<unknown> | void;
}

export function LoadError({ title, message, onRetry }: LoadErrorProps) {
	const [retrying, setRetrying] = useState(false);

	async function handleRetry() {
		if (retrying) return;
		setRetrying(true);
		try {
			await onRetry();
		} catch {
			// onRetry surfaces its own failure; just re-enable the button.
		} finally {
			setRetrying(false);
		}
	}

	return (
		<div role="alert" className={styles['error']}>
			<div className={styles['error-title']}>{title}</div>
			<div className={styles['error-message']}>{message}</div>
			<button
				type="button"
				className={styles['error-retry']}
				onClick={handleRetry}
				disabled={retrying}
			>
				{retrying ? 'Retrying…' : 'Retry'}
			</button>
		</div>
	);
}

interface EmptyStateProps {
	title: string;
	hint?: string;
	action?: ReactNode;
}

export function EmptyState({ title, hint, action }: EmptyStateProps) {
	return (
		<div className={styles['empty']}>
			<div className={styles['empty-title']}>{title}</div>
			{hint && <div className={styles['empty-hint']}>{hint}</div>}
			{action && <div className={styles['empty-action']}>{action}</div>}
		</div>
	);
}