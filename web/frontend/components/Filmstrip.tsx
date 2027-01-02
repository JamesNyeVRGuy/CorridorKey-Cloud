'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import type { CSSProperties } from 'react';
import { api } from '@/lib/api';
import {
	FILMSTRIP_CONCURRENCY,
	filmstripSlotCount,
	lastFrameIndex,
	nearestFilmstripSlot,
	nextFilmstripQueue,
	sampleFilmstripFrames,
} from '@/lib/frames';
import { OUTPUT_PASS_ORDER } from '@/lib/passes';
import styles from './FrameViewer.module.css';

const OUTPUT_PASSES = new Set<string>(OUTPUT_PASS_ORDER);

function cx(...names: (string | false | null | undefined)[]): string {
	return names.filter(Boolean).join(' ');
}

function FilmstripThumb({
	src,
	onLoad,
	onError,
}: {
	src: string;
	onLoad: () => void;
	onError: () => void;
}) {
	const imgRef = useRef<HTMLImageElement>(null);

	useEffect(() => {
		const img = imgRef.current;
		if (!img) return;
		if (img.getAttribute('src') !== src) {
			img.setAttribute('src', src);
		}
		return () => {
			if (!img.complete) {
				img.removeAttribute('src');
			}
		};
	}, [src]);

	return (
		<img
			ref={imgRef}
			src={src}
			loading="lazy"
			decoding="async"
			crossOrigin="use-credentials"
			alt=""
			draggable={false}
			className={styles['filmstrip-img']}
			onLoad={onLoad}
			onError={onError}
		/>
	);
}

export interface FilmstripProps {
	id?: string;
	clipName: string;
	passName: string;
	previewRev?: string;
	frameCount: number;
	currentFrame: number;
	completedFrames: number;
	inPoint: number | null;
	outPoint: number | null;
	viewerWidth: number;
	/** Start loading thumbnails only once the main frame has settled. */
	ready: boolean;
	onSeek: (frame: number) => void;
}

export default function Filmstrip({
	id,
	clipName,
	passName,
	previewRev,
	frameCount,
	currentFrame,
	completedFrames,
	inPoint,
	outPoint,
	viewerWidth,
	ready,
	onSeek,
}: FilmstripProps) {
	const [loaded, setLoaded] = useState<Set<number>>(() => new Set());
	const [failed, setFailed] = useState<Set<number>>(() => new Set());
	const [active, setActive] = useState<number[]>([]);

	const slotCount = filmstripSlotCount(viewerWidth);
	const slots = useMemo(
		() => sampleFilmstripFrames(frameCount, slotCount),
		[frameCount, slotCount],
	);
	const isOutputPass = OUTPUT_PASSES.has(passName);
	const readySlots = useMemo(
		() => slots.filter((frame) => !isOutputPass || completedFrames < 0 || frame < completedFrames),
		[slots, isOutputPass, completedFrames],
	);

	useEffect(() => {
		if (!ready || readySlots.length === 0) return;
		setActive((prev) => {
			const next = nextFilmstripQueue(readySlots, loaded, failed, prev, FILMSTRIP_CONCURRENCY);
			if (next.length === prev.length && next.every((frame, i) => frame === prev[i])) {
				return prev;
			}
			return next;
		});
	}, [ready, readySlots, loaded, failed]);

	function handleLoad(frame: number) {
		setLoaded((prev) => {
			if (prev.has(frame)) return prev;
			const next = new Set(prev);
			next.add(frame);
			return next;
		});
		setActive((prev) => (prev.includes(frame) ? prev.filter((item) => item !== frame) : prev));
	}

	function handleError(frame: number) {
		setFailed((prev) => {
			if (prev.has(frame)) return prev;
			const next = new Set(prev);
			next.add(frame);
			return next;
		});
		setActive((prev) => (prev.includes(frame) ? prev.filter((item) => item !== frame) : prev));
	}

	if (slots.length === 0) return null;

	const lastFrame = lastFrameIndex(frameCount);
	const clampedFrame = Math.min(lastFrame, Math.max(0, currentFrame));
	const nearestIdx = nearestFilmstripSlot(slots, clampedFrame);
	const playheadPos = lastFrame > 0 ? clampedFrame / lastFrame : 0;

	const hasMarks = inPoint != null || outPoint != null;
	const rawRangeStart = inPoint ?? 0;
	const rawRangeEnd = outPoint ?? lastFrame;
	const showRange =
		hasMarks &&
		frameCount > 1 &&
		rawRangeStart <= rawRangeEnd &&
		rawRangeEnd >= 0 &&
		rawRangeStart <= lastFrame;
	const rangeStart = showRange ? Math.max(0, Math.min(1, rawRangeStart / lastFrame)) : 0;
	const rangeEnd = showRange ? Math.max(0, Math.min(1, rawRangeEnd / lastFrame)) : 0;

	const activeSet = new Set(active);

	return (
		<div id={id} role="region" aria-label="Filmstrip" className={styles.filmstrip}>
			<div className={styles['filmstrip-track']}>
				{slots.map((frame, index) => {
					const unrendered = isOutputPass && completedFrames >= 0 && frame >= completedFrames;
					const isFailed = failed.has(frame);
					const shouldMountImg = !unrendered && !isFailed && (loaded.has(frame) || activeSet.has(frame));
					const isNearest = index === nearestIdx;
					const src = shouldMountImg
						? api.preview.url(clipName, passName, frame, { max: 512, fmt: 'webp', rev: previewRev })
						: null;
					return (
						<button
							key={frame}
							type="button"
							className={cx(
								styles['filmstrip-slot'],
								isNearest && styles['filmstrip-slot-active'],
								(unrendered || isFailed) && styles['filmstrip-slot-muted'],
							)}
							aria-label={`Go to frame ${frame}`}
							aria-current={isNearest ? 'true' : undefined}
							title={unrendered ? `Frame ${frame} (not yet rendered)` : `Frame ${frame}`}
							onClick={() => onSeek(frame)}
						>
							{src && (
								<FilmstripThumb
									src={src}
									onLoad={() => handleLoad(frame)}
									onError={() => handleError(frame)}
								/>
							)}
						</button>
					);
				})}
				{showRange && (
					<div
						className={styles['filmstrip-range']}
						style={{
							'--range-start': rangeStart,
							'--range-end': rangeEnd,
						} as CSSProperties}
						aria-hidden="true"
					/>
				)}
				<div
					className={styles['filmstrip-playhead']}
					style={{ '--playhead': playheadPos } as CSSProperties}
					aria-hidden="true"
				/>
			</div>
		</div>
	);
}
