'use client';

import { useEffect, useRef, type PointerEvent } from 'react';
import { createHeroRenderer } from './heroRenderer';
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
/** A little longer than the CSS transition of the dividers. */
const SLIDE_MS = 600;

interface HeroStageProps {
	reducedMotion: boolean;
}

function readEdges(stage: HTMLElement): number[] {
	const computed = getComputedStyle(stage);
	return SLICE_VARS.map((v) => parseFloat(computed.getPropertyValue(v)));
}

/**
 * A short looping clip split into passes. The section under the pointer (or tapped) expands.
 *
 * One video holds the four passes stacked in rows and is drawn into one canvas, so the passes can't
 * drift apart. Until it plays, and with reduced motion or no WebGL, still images show.
 */
export default function HeroStage({ reducedMotion }: HeroStageProps) {
	const stageRef = useRef<HTMLDivElement>(null);
	const videoRef = useRef<HTMLVideoElement>(null);
	const layersRef = useRef<HTMLDivElement>(null);
	/** Redraws while the dividers slide. Set while the clip plays. */
	const slideRef = useRef<(() => void) | null>(null);

	useEffect(() => {
		const stage = stageRef.current;
		const video = videoRef.current;
		const layers = layersRef.current;
		if (!stage || !video || !layers || reducedMotion) return;
		const connection = (navigator as Navigator & { connection?: { saveData?: boolean } }).connection;
		if (connection?.saveData) return;

		// Made here, not in JSX: a canvas can't get a new context once its old one is disposed.
		const canvas = document.createElement('canvas');
		canvas.className = styles.stageCanvas;
		const renderer = createHeroRenderer(canvas, SLANT);
		if (!renderer) return;
		layers.append(canvas);

		const hasFrameCallback = 'requestVideoFrameCallback' in video;
		let edges = readEdges(stage);
		let frameHandle = 0;
		let slideHandle = 0;
		let slideUntil = 0;
		let lastTime = -1;

		function scheduleFrame() {
			if (!video) return;
			frameHandle = hasFrameCallback
				? video.requestVideoFrameCallback(drawFrame)
				: requestAnimationFrame(drawFrame);
		}

		function drawFrame() {
			if (!video || !layers || !renderer) return;
			// Without the frame callback this runs on every screen refresh, so skip repeated frames.
			if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA && video.currentTime !== lastTime) {
				lastTime = video.currentTime;
				renderer.upload(video);
				// While the dividers slide, slide() draws on every screen refresh anyway.
				if (!slideHandle) renderer.draw(edges);
				layers.dataset.playing = '';
			}
			scheduleFrame();
		}

		function slide() {
			if (!stage || !renderer) return;
			edges = readEdges(stage);
			if (lastTime >= 0) renderer.draw(edges);
			slideHandle = performance.now() < slideUntil ? requestAnimationFrame(slide) : 0;
		}

		slideRef.current = () => {
			slideUntil = performance.now() + SLIDE_MS;
			if (!slideHandle) slideHandle = requestAnimationFrame(slide);
		};

		const resizer = new ResizeObserver(() => {
			renderer.resize();
			if (lastTime >= 0) renderer.draw(edges);
		});
		resizer.observe(canvas);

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
		scheduleFrame();

		function stop() {
			slideRef.current = null;
			observer.disconnect();
			resizer.disconnect();
			if (video) {
				if (hasFrameCallback) video.cancelVideoFrameCallback(frameHandle);
				else cancelAnimationFrame(frameHandle);
				video.pause();
			}
			cancelAnimationFrame(slideHandle);
			delete layers?.dataset.playing;
			canvas.remove();
		}
		// The graphics driver can reset. Go back to the still images.
		canvas.addEventListener('webglcontextlost', stop);

		return () => {
			canvas.removeEventListener('webglcontextlost', stop);
			stop();
			renderer.dispose();
		};
	}, [reducedMotion]);

	function sectionAt(stage: HTMLElement, e: PointerEvent): number {
		const rect = stage.getBoundingClientRect();
		const x =
			((e.clientX - rect.left) / rect.width) * 100 +
			((e.clientY - rect.top) / rect.height) * SLANT;
		return readEdges(stage).filter((edge) => x >= edge).length;
	}

	function open(stage: HTMLElement, section: number) {
		if (stage.dataset.active === String(section)) return;
		stage.dataset.active = String(section);
		SLICE_VARS.forEach((v, i) => {
			const edge = i < section ? COLLAPSED * (i + 1) : 100 - COLLAPSED * (3 - i);
			stage.style.setProperty(v, `${edge}%`);
		});
		slideRef.current?.();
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
			<div ref={layersRef} className={styles.stageLayers} aria-hidden="true">
				<video ref={videoRef} className={styles.stageVideo} muted loop playsInline preload="none" tabIndex={-1} />
				{PASSES.map((pass) => (
					<div key={pass.name} className={`${styles.stageLayer} ${pass.slice}`} />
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
