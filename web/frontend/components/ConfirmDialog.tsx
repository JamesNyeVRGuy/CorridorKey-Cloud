'use client';

import { useId, useRef, useState } from 'react';
import { useDialogFocus } from '@/lib/useDialogFocus';
import styles from './ConfirmDialog.module.css';

export interface ConfirmDialogProps {
	role?: 'dialog' | 'alertdialog';
	title: string;
	body?: React.ReactNode;
	confirmLabel?: string;
	cancelLabel?: string;
	danger?: boolean;
	/** When set, the user must type this exact string before confirming. */
	typedConfirm?: string;
	/** Room for a picture; scrolls on small screens. */
	wide?: boolean;
	confirmDisabled?: boolean;
	onCancel: () => void;
	onConfirm: () => void | Promise<void>;
}

export default function ConfirmDialog({
	role = 'dialog',
	title,
	body,
	confirmLabel = 'Confirm',
	cancelLabel = 'Cancel',
	danger = false,
	typedConfirm,
	wide = false,
	confirmDisabled = false,
	onCancel,
	onConfirm,
}: ConfirmDialogProps) {
	const dialogRef = useRef<HTMLDivElement | null>(null);
	const typedInputRef = useRef<HTMLInputElement | null>(null);
	const [typed, setTyped] = useState('');
	const [busy, setBusy] = useState(false);
	const [error, setError] = useState<string | null>(null);
	const titleId = useId();
	const bodyId = useId();

	const typedReady = typedConfirm === undefined || typed.trim() === typedConfirm.trim();

	useDialogFocus(dialogRef, {
		open: true,
		onEscape: () => {
			if (!busy) onCancel();
		},
		initialFocus: typedConfirm !== undefined ? typedInputRef : undefined,
	});

	async function handleConfirm() {
		if (busy || !typedReady || confirmDisabled) return;
		setBusy(true);
		setError(null);
		try {
			await onConfirm();
		} catch (e) {
			setError(e instanceof Error ? e.message : String(e));
			setBusy(false);
		}
	}

	function handleCancel() {
		if (!busy) onCancel();
	}

	return (
		<div className={styles.backdrop} onClick={handleCancel}>
			<div
				ref={dialogRef}
				className={wide ? `${styles.dialog} ${styles.wide}` : styles.dialog}
				role={role}
				aria-modal="true"
				aria-labelledby={titleId}
				aria-describedby={body ? bodyId : undefined}
				onClick={(e) => e.stopPropagation()}
			>
				<h3 id={titleId} className={styles.title}>
					{title}
				</h3>
				{body && (
					<div id={bodyId} className={styles.body}>
						{body}
					</div>
				)}
				{typedConfirm !== undefined && (
					<label className={styles.field}>
						<span className={styles.fieldLabel}>
							Type <strong>{typedConfirm}</strong> to confirm
						</span>
						<input
							ref={typedInputRef}
							type="text"
							className={styles.input}
							value={typed}
							onChange={(e) => setTyped(e.target.value)}
							aria-label={`Type ${typedConfirm} to confirm`}
						/>
					</label>
				)}
				{error && (
					<div className={styles.error} role="alert">
						{error}
					</div>
				)}
				<div className={styles.actions}>
					<button type="button" className={styles.cancel} onClick={handleCancel} disabled={busy}>
						{cancelLabel}
					</button>
					<button
						type="button"
						className={danger ? styles.danger : styles.confirm}
						onClick={handleConfirm}
						disabled={busy || !typedReady || confirmDisabled}
					>
						{busy ? 'Working...' : confirmLabel}
					</button>
				</div>
			</div>
		</div>
	);
}
