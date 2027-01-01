'use client';

import { useEffect, useRef, type PointerEvent } from 'react';
import styles from './landing.module.css';

const SLICE_VARS = ['--ck-slice-a', '--ck-slice-m', '--ck-slice-d'] as const;
const PASSES = [
	{ name: 'Plate', slice: styles.slicePlate, label: styles.lblPlate },
	{ name: 'Matte', slice: styles.sliceMatte, label: styles.lblMatte },
	{ name: 'Foreground', slice: styles.sliceFg, label: styles.lblFg },
	{ name: 'Comp', slice: styles.sliceComp, label: styles.lblComp },
];

/** The plate is open until the visitor picks another section. */
const RESTING_SECTION = 0;
/**
 * Width in % of each collapsed section; the open one gets the rest. Every section still covers the
 * pointer once expanded, so a still pointer never switches sections.
 */
const COLLAPSED = 10;
/** How far the dividers lean left from top to bottom, in % of the width (see the clip-paths). */
const SLANT = 8;
/** Rows cropped at each edge of a pass, so video compression can't bleed in its neighbour. */
const ROW_INSET = 2;

interface HeroStageProps {
	reducedMotion: boolean;
}

/**
 * A short looping clip split into passes. The section under the pointer (or tapped) expands.
 *
 * One video holds the four passes stacked in rows, and each frame is copied to one canvas per pass,
 * so the passes can't drift apart. Until it plays, and with reduced motion, still images show.
 */
export default function HeroStage({ reducedMotion }: HeroStageProps) {
	const stageRef = useRef<HTMLDivElement>(null);
	const videoRef = useRef<HTMLVideoElement>(null);

	useEffect(() => {
		const stage = stageRef.current;
		const video = videoRef.current;
		if (!stage || !video || reducedMotion) return;
		const connection = (navigator as Navigator & { connection?: { saveData?: boolean } }).connection;
		if (connection?.saveData) return;

		const canvases = [...stage.querySelectorAll('canvas')];
		const hasFrameCallback = 'requestVideoFrameCallback' in video;
		let handle = 0;

		function schedule() {
			if (!video) return;
			handle = hasFrameCallback
				? video.requestVideoFrameCallback(draw)
				: requestAnimationFrame(draw);
		}

		function draw() {
			if (!video) return;
			if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) {
				const width = video.videoWidth;
				const row = video.videoHeight / PASSES.length;
				const height = row - ROW_INSET * 2;
				canvases.forEach((canvas, i) => {
					if (canvas.width !== width || canvas.height !== height) {
						canvas.width = width;
						canvas.height = height;
					}
					canvas
						.getContext('2d')
						?.drawImage(video, 0, row * i + ROW_INSET, width, height, 0, 0, width, height);
				});
			}
			schedule();
		}

		// Load the clip and play it only while the hero is on screen.
		const observer = new IntersectionObserver(([entry]) => {
			if (!entry.isIntersecting) {
				video.pause();
				return;
			}
			if (!video.src) {
				// Phones get only the middle of the picture, which is all they show, at full resolution.
				const small = window.matchMedia('(max-width: 560px)').matches;
				video.src = small ? '/landing/hero-small.mp4' : '/landing/hero.mp4';
			}
			// Autoplay can be refused, e.g. in low-power mode. The still images stay.
			video.play().catch(() => {});
		});
		observer.observe(stage);
		schedule();

		return () => {
			observer.disconnect();
			if (hasFrameCallback) video.cancelVideoFrameCallback(handle);
			else cancelAnimationFrame(handle);
			video.pause();
		};
	}, [reducedMotion]);

	function sectionAt(stage: HTMLElement, e: PointerEvent): number {
		const rect = stage.getBoundingClientRect();
		const x =
			((e.clientX - rect.left) / rect.width) * 100 +
			((e.clientY - rect.top) / rect.height) * SLANT;
		const computed = getComputedStyle(stage);
		return SLICE_VARS.filter((v) => x >= parseFloat(computed.getPropertyValue(v))).length;
	}

	function open(stage: HTMLElement, section: number) {
		if (stage.dataset.active === String(section)) return;
		stage.dataset.active = String(section);
		SLICE_VARS.forEach((v, i) => {
			const edge = i < section ? COLLAPSED * (i + 1) : 100 - COLLAPSED * (3 - i);
			stage.style.setProperty(v, `${edge}%`);
		});
	}

	function handleHover(e: PointerEvent<HTMLDivElement>) {
		if (e.pointerType !== 'touch') open(e.currentTarget, sectionAt(e.currentTarget, e));
	}

	function handleLeave(e: PointerEvent<HTMLDivElement>) {
		if (e.pointerType !== 'touch') open(e.currentTarget, RESTING_SECTION);
	}

	// Scrolling ends in pointercancel, so a touch pointerup is a tap. Tap again to close.
	function handleTap(e: PointerEvent<HTMLDivElement>) {
		if (e.pointerType !== 'touch') return;
		const section = sectionAt(e.currentTarget, e);
		const isOpen = e.currentTarget.dataset.active === String(section);
		open(e.currentTarget, isOpen ? RESTING_SECTION : section);
	}

	return (
		<div
			ref={stageRef}
			className={styles.stage}
			data-active={RESTING_SECTION}
			onPointerEnter={handleHover}
			onPointerMove={handleHover}
			onPointerLeave={handleLeave}
			onPointerUp={handleTap}
		>
			<span className={styles.srOnly}>
				Looping clip of a furry character on a green screen, split into its plate, matte, foreground and
				comp passes.
			</span>
			<div className={styles.stageLayers} aria-hidden="true">
				<video ref={videoRef} className={styles.stageVideo} muted loop playsInline preload="none" tabIndex={-1} />
				{PASSES.map((pass) => (
					<canvas key={pass.name} className={`${styles.stageLayer} ${pass.slice}`} />
				))}
				<b className={`${styles.divider} ${styles.divA}`} />
				<b className={`${styles.divider} ${styles.divM}`} />
				<b className={`${styles.divider} ${styles.divD}`} />
			</div>
			{PASSES.map((pass, i) => (
				<span key={pass.name} data-section={i} className={`${styles.passLabel} ${pass.label}`}>
					{pass.name}
				</span>
			))}
		</div>
	);
}
