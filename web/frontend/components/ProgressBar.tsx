'use client';

import { useEffect, useState } from 'react';
import styles from './ProgressBar.module.css';

const PASS_LABELS: Record<string, string> = {
	fg: 'FG',
	matte: 'Matte',
	comp: 'Comp',
	processed: 'Processed',
	alpha: 'Alpha',
};

interface ProgressBarProps {
	current?: number;
	total?: number;
	showLabel?: boolean;
	/** Declared for API parity with the original component; not used in its logic. */
	startedAt?: number | null;
	uploadPass?: string | null;
}

export default function ProgressBar({
	current = 0,
	total = 0,
	showLabel = true,
	uploadPass = null,
}: ProgressBarProps) {
	const pct = total > 0 ? Math.min(100, (current / total) * 100) : 0;

	// Track when first real progress arrives (excludes download/load time)
	const [firstProgressAt, setFirstProgressAt] = useState<number | null>(null);
	const [firstProgressFrame, setFirstProgressFrame] = useState(0);

	useEffect(() => {
		if (current > 0 && !firstProgressAt) {
			setFirstProgressAt(Date.now());
			setFirstProgressFrame(current);
		}
		// Reset if job restarts
		if (current === 0) {
			setFirstProgressAt(null);
			setFirstProgressFrame(0);
		}
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [current]);

	// Derived from the same inputs as the original $derived.by — recomputed on
	// every render, mirroring Svelte's behaviour (no ticking timer).
	let eta = '';
	if (firstProgressAt && current > firstProgressFrame && total > 0) {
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
	if (firstProgressAt && current > firstProgressFrame) {
		const elapsed = (Date.now() - firstProgressAt) / 1000;
		const framesProcessed = current - firstProgressFrame;
		if (elapsed >= 1 && framesProcessed > 0) {
			fps = (framesProcessed / elapsed).toFixed(1);
		}
	}

	const fillClasses = [styles['progress-fill']];
	if (total === 0) fillClasses.push(styles.indeterminate);

	return (
		<div className={styles['progress-wrap']}>
			<div className={styles['progress-track']}>
				<div className={fillClasses.join(' ')} style={{ width: `${pct}%` }} />
			</div>
			{showLabel && total > 0 && (
				<div className={`${styles['progress-stats']} mono`}>
					{current >= total ? (
						<span className={`${styles['progress-main']} ${styles.uploading}`}>
							Uploading
							{uploadPass ? ` ${PASS_LABELS[uploadPass] ?? uploadPass}` : ''}
							...
						</span>
					) : (
						<>
							<span className={styles['progress-main']}>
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