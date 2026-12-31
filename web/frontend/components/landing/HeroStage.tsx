'use client';

import { useEffect, useRef, type PointerEvent } from 'react';
import styles from './landing.module.css';

const SLICE_VARS = ['--ck-slice-a', '--ck-slice-m', '--ck-slice-d'] as const;
const LABELS = [
	{ name: 'Plate', className: styles.lblPlate },
	{ name: 'Matte', className: styles.lblMatte },
	{ name: 'Foreground', className: styles.lblFg },
	{ name: 'Comp', className: styles.lblComp },
];

/**
 * Width in % of each collapsed section; the active one gets the rest (64%). With these widths a
 * section always still covers the pointer once expanded, so it can't flip back and forth.
 */
const COLLAPSED = 12;
/** How far the dividers lean left from top to bottom, in % of the width (see the clip-paths). */
const SLANT = 8;
/** Slightly longer than the transition in landing.module.css. */
const RESUME_DELAY_MS = 550;

/** Hero image split into passes. The section under the pointer (or tapped) expands. */
export default function HeroStage() {
	const activeRef = useRef<number | null>(null);
	const resumeTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

	useEffect(() => () => clearTimeout(resumeTimer.current), []);

	function sectionAt(stage: HTMLElement, e: PointerEvent): number {
		const rect = stage.getBoundingClientRect();
		const x =
			((e.clientX - rect.left) / rect.width) * 100 +
			((e.clientY - rect.top) / rect.height) * SLANT;
		const computed = getComputedStyle(stage);
		return SLICE_VARS.filter((v) => x >= parseFloat(computed.getPropertyValue(v))).length;
	}

	function expand(stage: HTMLElement, section: number) {
		if (activeRef.current === section) return;
		clearTimeout(resumeTimer.current);
		if (!stage.dataset.held) {
			// Freeze the idle animation where it is, so the transition starts from there.
			const computed = getComputedStyle(stage);
			const current = SLICE_VARS.map((v) => computed.getPropertyValue(v));
			stage.style.transition = 'none';
			stage.dataset.held = 'true';
			SLICE_VARS.forEach((v, i) => stage.style.setProperty(v, current[i]));
			void stage.offsetWidth;
			stage.style.transition = '';
		}
		activeRef.current = section;
		stage.dataset.active = String(section);
		SLICE_VARS.forEach((v, i) => {
			const edge = i < section ? COLLAPSED * (i + 1) : 100 - COLLAPSED * (3 - i);
			stage.style.setProperty(v, `${edge}%`);
		});
	}

	function release(stage: HTMLElement) {
		if (activeRef.current === null) return;
		activeRef.current = null;
		delete stage.dataset.active;
		// Ease back to the resting layout, which is also the idle animation's first frame.
		SLICE_VARS.forEach((v) => stage.style.removeProperty(v));
		clearTimeout(resumeTimer.current);
		resumeTimer.current = setTimeout(() => {
			delete stage.dataset.held;
		}, RESUME_DELAY_MS);
	}

	function handleHover(e: PointerEvent<HTMLDivElement>) {
		if (e.pointerType === 'touch') return;
		expand(e.currentTarget, sectionAt(e.currentTarget, e));
	}

	function handleLeave(e: PointerEvent<HTMLDivElement>) {
		if (e.pointerType !== 'touch') release(e.currentTarget);
	}

	// Scrolling ends in pointercancel, so a touch pointerup is a tap. Tap again to close.
	function handleTap(e: PointerEvent<HTMLDivElement>) {
		if (e.pointerType !== 'touch') return;
		const section = sectionAt(e.currentTarget, e);
		if (section === activeRef.current) release(e.currentTarget);
		else expand(e.currentTarget, section);
	}

	return (
		<div
			className={styles.stage}
			onPointerEnter={handleHover}
			onPointerMove={handleHover}
			onPointerLeave={handleLeave}
			onPointerUp={handleTap}
		>
			<span className={styles.srOnly}>
				Split view of a furry character shot on green screen showing the Plate, Matte, Foreground, and Comp passes.
			</span>
			<div className={styles.stageLayers} aria-hidden="true">
				<i className={`${styles.stageLayer} ${styles.sliceGreen}`} />
				<i className={`${styles.stageLayer} ${styles.sliceAlpha}`} />
				<i className={`${styles.stageLayer} ${styles.sliceFg}`} />
				<i className={`${styles.stageLayer} ${styles.sliceComp}`} />
				<b className={`${styles.divider} ${styles.divA}`} />
				<b className={`${styles.divider} ${styles.divM}`} />
				<b className={`${styles.divider} ${styles.divD}`} />
			</div>
			{LABELS.map((label, i) => (
				<span key={label.name} data-section={i} className={`${styles.passLabel} ${label.className}`}>
					{label.name}
				</span>
			))}
		</div>
	);
}
