'use client';

import { useEffect, useState } from 'react';
import type { CSSProperties } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import type { Clip } from '@/lib/api';
import { pickThumbnailPass } from '@/lib/passes';
import { getRetentionText } from '@/lib/retention';
import { stateLabel } from '@/lib/utils';
import styles from './ClipCard.module.css';

const stateColors: Record<string, string> = {
	RAW: 'var(--state-raw)',
	READY: 'var(--state-ready)',
	COMPLETE: 'var(--state-complete)',
	ERROR: 'var(--state-error)',
	EXTRACTING: 'var(--state-extracting)',
	MASKED: 'var(--state-masked)',
};

interface ClipCardProps {
	clip: Clip;
}

export default function ClipCard({ clip }: ClipCardProps) {
	const color = stateColors[clip.state] ?? 'var(--text-tertiary)';

	// api.preview.url() reads localStorage (auth token), so it must not run
	// during render/SSR — resolve the thumbnail URL after mount instead.
	const [thumbUrl, setThumbUrl] = useState<string | null>(null);
	const [now, setNow] = useState<number | null>(null);

	const thumbPass = pickThumbnailPass(clip);
	useEffect(() => {
		setThumbUrl(
			thumbPass
				? api.preview.url(clip.name, thumbPass, 0, { max: 512, fmt: 'webp', rev: clip.preview_rev })
				: null
		);
	}, [thumbPass, clip.name, clip.preview_rev]);

	useEffect(() => {
		setNow(Date.now() / 1000);
	}, []);

	const retentionBadge =
		now != null
			? getRetentionText({ retention: clip.retention, hasOutputs: clip.has_outputs, now }).badge
			: null;

	return (
		<Link href={`/clips/${encodeURIComponent(clip.name)}`} className={styles.card}>
			<div className={styles['card-thumb']}>
				{thumbUrl ? (
					<img src={thumbUrl} crossOrigin="use-credentials" alt={`${clip.name} preview`} loading="lazy" />
				) : (
					<div className={styles['thumb-empty']}>
						<svg width="32" height="32" viewBox="0 0 32 32" fill="none" opacity="0.3">
							<rect x="4" y="7" width="24" height="18" rx="2.5" stroke="currentColor" strokeWidth="1.5" />
							<circle cx="11" cy="14" r="2" stroke="currentColor" strokeWidth="1.2" />
							<path d="M4 20l6-4 4 3 5-5 9 6" stroke="currentColor" strokeWidth="1.2" strokeLinejoin="round" />
						</svg>
					</div>
				)}
				<span
					className={`${styles['state-badge']} ${clip.state === 'ERROR' ? styles['state-badge-error'] : ''}`}
					style={{ '--badge-color': color } as CSSProperties}
				>
					{stateLabel(clip.state)}
				</span>
				<div className={styles['card-shine']} />
			</div>

			<div className={styles['card-body']}>
				<span className={styles['card-name']}>{clip.name}</span>
				<div className={styles['card-meta']}>
					<span>{clip.frame_count} frames</span>
					{clip.completed_frames > 0 && (
						<>
							<span className={styles.sep}>·</span>
							<span style={{ color: 'var(--state-complete)' }}>
								{clip.completed_frames} done
							</span>
						</>
					)}
				</div>
				{retentionBadge && (
					<span className={styles['retention-badge']}>{retentionBadge}</span>
				)}
				{clip.error_message ? (
					<span className={styles['card-error']}>{clip.error_message}</span>
				) : null}
			</div>
		</Link>
	);
}
