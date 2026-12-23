'use client';

import { useEffect, useState } from 'react';
import type { JobPhase } from '@/lib/api';
import { formatBytes, formatUploadPassLabel } from '@/lib/uploadProgress';
import styles from './ProgressBar.module.css';

interface ProgressBarProps {
	current?: number;
	total?: number;
	showLabel?: boolean;
	/** Declared for API parity with the original component; not used in its logic. */
	startedAt?: number | null;
	uploadPass?: string | null;
	phase?: JobPhase;
	phaseCurrent?: number;
	phaseTotal?: number;
}

export default function ProgressBar({
	current = 0,
	total = 0,
	showLabel = true,
	uploadPass = null,
	phase = '',
	phaseCurrent = 0,
	phaseTotal = 0,
}: ProgressBarProps) {
	const isFirstPass = phase === 'first_pass';
	const isKeying = phase === 'keying';
	const isUploading = phase === 'uploading';
	const effectiveCurrent = isFirstPass || isUploading ? phaseCurrent : current;
	const effectiveTotal = isFirstPass || isUploading ? phaseTotal : total;
	const pct = effectiveTotal > 0 ? Math.min(100, (effectiveCurrent / effectiveTotal) * 100) : 0;

	// Track when first real progress arrives (excludes download/load time)
	const [firstProgressAt, setFirstProgressAt] = useState<number | null>(null);
	const [firstProgressFrame, setFirstProgressFrame] = useState(0);

	useEffect(() => {
		if (!isFirstPass && !isUploading && current > 0 && !firstProgressAt) {
			setFirstProgressAt(Date.now());
			setFirstProgressFrame(current);
		}
		// Reset if job restarts or is not in keying
		if (isFirstPass || isUploading || current === 0) {
			setFirstProgressAt(null);
			setFirstProgressFrame(0);
		}
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [current, isFirstPass, isUploading]);

	// Derived from the same inputs as the original $derived.by — recomputed on
	// every render, mirroring Svelte's behaviour (no ticking timer).
	let eta = '';
	if (!isFirstPass && !isUploading && firstProgressAt && current > firstProgressFrame && total > 0) {
		const elapsed = (Date.now() - firstProgressAt) / 1000;
		const framesProcessed = current - firstProgressFrame;
		if (framesProcessed > 0 && elapsed >= 1) {
			const perFrame = elapsed / framesProcessed;
			const remaining = perFrame * (total - current);
			if (remaining >= 1) {
				if (remaining < 60) eta = `~${Math.ceil(remaining)}s`;
				else if (remaining < 3600) eta = `~${Math.ceil(remaining / 60)}m`;
				else {
					const h = Math.floor(remaining / 3600);
					const m = Math.ceil((remaining % 3600) / 60);
					eta = `~${h}h${m}m`;
				}
			}
		}
	}

	let fps = '';
	if (!isFirstPass && !isUploading && firstProgressAt && current > firstProgressFrame) {
		const elapsed = (Date.now() - firstProgressAt) / 1000;
		const framesProcessed = current - firstProgressFrame;
		if (elapsed >= 1 && framesProcessed > 0) {
			fps = (framesProcessed / elapsed).toFixed(1);
		}
	}

	const isIndeterminate = effectiveTotal === 0 || (isUploading && phaseCurrent === 0);
	const fillClasses = [styles['progress-fill']];
	if (isFirstPass) fillClasses.push(styles.prepass);
	if (isUploading) fillClasses.push(styles['uploading-fill']);
	if (isIndeterminate) fillClasses.push(styles.indeterminate);

	return (
		<div className={styles['progress-wrap']}>
			<div className={styles['progress-track']}>
				<div className={fillClasses.join(' ')} style={{ width: `${pct}%` }} />
			</div>
			{showLabel && (effectiveTotal > 0 || isFirstPass || isUploading) && (
				<div className={`${styles['progress-stats']} mono`}>
					{isFirstPass ? (
						phaseTotal > 0 ? (
							<>
								<span className={`${styles['progress-main']} ${styles['prepass-label']}`}>
									First pass · {pct.toFixed(0)}%
								</span>
								<span className={styles['progress-detail']}>
									window {phaseCurrent} of {phaseTotal}
								</span>
							</>
						) : (
							<span className={`${styles['progress-main']} ${styles['prepass-label']}`}>
								First pass…
							</span>
						)
					) : isUploading ? (
						phaseTotal > 0 ? (
							<>
								<span className={`${styles['progress-main']} ${styles['uploading-label']}`}>
									{formatUploadPassLabel(uploadPass)} · {pct.toFixed(0)}%
								</span>
								<span className={styles['progress-detail']}>
									{phaseCurrent === 0
										? `Preparing upload (${formatBytes(phaseTotal)})…`
										: `${formatBytes(phaseCurrent)} / ${formatBytes(phaseTotal)}`}
								</span>
							</>
						) : (
							<span className={`${styles['progress-main']} ${styles['uploading-label']}`}>
								{formatUploadPassLabel(uploadPass)}…
							</span>
						)
					) : (
						<>
							<span className={styles['progress-main']}>
								{isKeying ? 'Keying · ' : ''}
								{current}
								<span className={styles.dim}>/{total}</span> · {pct.toFixed(0)}%
							</span>
							{fps && <span className={styles['progress-detail']}>{fps} fps</span>}
							{eta && <span className={styles['progress-detail']}>{eta} left</span>}
						</>
					)}
				</div>
			)}
		</div>
	);
}