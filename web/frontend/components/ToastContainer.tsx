'use client';

import { useToasts, removeToast } from '@/lib/stores/toasts';
import styles from './ToastContainer.module.css';

export default function ToastContainer() {
	const toasts = useToasts((s) => s.toasts);

	if (toasts.length === 0) return null;

	return (
		<div className={styles['toast-container']}>
			{toasts.map((t) => (
				<div
					key={t.id}
					className={`${styles.toast} ${styles[`toast-${t.type}`]}`}
					role="alert"
				>
					<span className={styles['toast-msg']}>{t.message}</span>
					<button
						type="button"
						className={styles['toast-close']}
						onClick={() => removeToast(t.id)}
					>
						&times;
					</button>
				</div>
			))}
		</div>
	);
}