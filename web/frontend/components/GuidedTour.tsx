'use client';

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import { usePathname } from 'next/navigation';
import { dockSide, placeCard, spotlightRect } from '@/lib/tourPlacement';
import { pendingSteps, TOUR_STEPS, type TourStep } from '@/lib/tourSteps';
import styles from './GuidedTour.module.css';

const STORAGE_KEY = 'ck:tour';
const PHONE = '(max-width: 767px)';
/** How long the page must stop changing before the tour starts, and when to give up. */
const SETTLE_MS = 500;
const START_TIMEOUT_MS = 8000;
const CLOSE_MS = 200;

function loadSeen(): Set<string> {
	try {
		return new Set(JSON.parse(localStorage.getItem(STORAGE_KEY) ?? '[]') as string[]);
	} catch {
		return new Set();
	}
}

function markSeen(ids: string[]) {
	try {
		localStorage.setItem(STORAGE_KEY, JSON.stringify([...new Set([...loadSeen(), ...ids])]));
	} catch {
		// Storage is unavailable; the tour just shows again next time.
	}
}

/** A rendered target that is on screen or can be scrolled to (a closed drawer is neither). */
function findTarget(selector: string): HTMLElement | null {
	for (const el of document.querySelectorAll<HTMLElement>(selector)) {
		const r = el.getBoundingClientRect();
		if (r.width > 0 && r.height > 0 && r.right > 0 && r.left < window.innerWidth && el.checkVisibility({ visibilityProperty: true })) return el;
	}
	return null;
}

const isBlocked = () => document.querySelector('[role="dialog"], [role="alertdialog"], [role="menu"]') !== null;

export default function GuidedTour() {
	const pathname = usePathname();
	const [steps, setSteps] = useState<TourStep[]>([]);
	const [index, setIndex] = useState(0);
	const [closing, setClosing] = useState(false);
	const spotRef = useRef<HTMLDivElement>(null);
	const cardRef = useRef<HTMLDivElement>(null);
	const nextRef = useRef<HTMLButtonElement>(null);
	const returnFocus = useRef<HTMLElement | null>(null);
	const closeTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
	const step = steps[index];

	const finish = useCallback(() => {
		setClosing(true);
		clearTimeout(closeTimer.current);
		closeTimer.current = setTimeout(() => {
			setSteps([]);
			setClosing(false);
			returnFocus.current?.focus({ preventScroll: true });
			returnFocus.current = null;
		}, CLOSE_MS);
	}, []);

	// Start once the page has loaded and its set of targets has stopped changing.
	useEffect(() => {
		const startedAt = Date.now();
		let last = '';
		let stableSince = startedAt;
		const timer = setInterval(() => {
			const now = Date.now();
			const found = isBlocked() ? [] : pendingSteps(pathname, loadSeen(), (s) => findTarget(s) !== null);
			const key = found.map((s) => s.id).join();
			if (key !== last) {
				last = key;
				stableSince = now;
			} else if (found.length > 0 && now - stableSince >= SETTLE_MS) {
				clearInterval(timer);
				returnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
				setIndex(0);
				setSteps(found);
				return;
			}
			if (now - startedAt > START_TIMEOUT_MS) clearInterval(timer);
		}, 100);
		return () => {
			clearInterval(timer);
			clearTimeout(closeTimer.current);
			setSteps([]);
			setClosing(false);
		};
	}, [pathname]);

	// Follow the target for as long as the step is shown, whatever moves it
	// (scrolling, resizing, content loading above it).
	useLayoutEffect(() => {
		const spot = spotRef.current;
		const card = cardRef.current;
		if (!step || !spot || !card) return;
		let target = findTarget(step.selector);
		const calm = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
		target?.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: calm ? 'auto' : 'smooth' });
		let frame = 0;
		let previous = '';
		const follow = () => {
			frame = requestAnimationFrame(follow);
			if (!target?.isConnected) target = findTarget(step.selector);
			if (!target) return;
			const view = { width: window.innerWidth, height: window.innerHeight };
			const size = { width: card.offsetWidth, height: card.offsetHeight };
			const at = spotlightRect(target.getBoundingClientRect(), view);
			const phone = window.matchMedia(PHONE).matches;
			const key = [at.left, at.top, at.width, at.height, size.width, size.height, view.width, view.height].join();
			if (key === previous) return;
			previous = key;
			Object.assign(spot.style, {
				transform: `translate(${at.left}px, ${at.top}px)`,
				width: `${at.width}px`,
				height: `${at.height}px`,
			});
			const pos = phone
				? { left: 12, top: dockSide(at, size, view) === 'top' ? 12 : view.height - size.height - 12 }
				: placeCard(at, size, view, step.side);
			card.style.transform = `translate(${Math.round(pos.left)}px, ${Math.round(pos.top)}px)`;
			// The first placement must not animate in from the corner.
			if (!spot.dataset.ready) {
				void spot.offsetWidth;
				spot.dataset.ready = card.dataset.ready = 'true';
			}
		};
		follow();
		return () => cancelAnimationFrame(frame);
	}, [step]);

	useEffect(() => {
		if (step) nextRef.current?.focus({ preventScroll: true });
	}, [step]);

	if (!step) return null;

	const last = index === steps.length - 1;

	function next() {
		if (closing) return;
		markSeen([step.id]);
		if (last) finish();
		else setIndex(index + 1);
	}

	function back() {
		if (!closing && index > 0) setIndex(index - 1);
	}

	function skip() {
		markSeen(TOUR_STEPS.map((s) => s.id));
		finish();
	}

	function onKeyDown(e: KeyboardEvent<HTMLDivElement>) {
		if (e.key === 'Escape') skip();
		else if (e.key === 'ArrowRight') next();
		else if (e.key === 'ArrowLeft') back();
		else if (e.key === 'Tab') {
			// Keep focus on the card while the page behind it is dimmed.
			const buttons = [...e.currentTarget.querySelectorAll<HTMLElement>('button')];
			const at = buttons.indexOf(document.activeElement as HTMLElement);
			buttons[(at + (e.shiftKey ? buttons.length - 1 : 1)) % buttons.length]?.focus();
		} else return;
		e.preventDefault();
		e.stopPropagation();
	}

	return (
		<div className={styles.tour} data-closing={closing || undefined}>
			<div className={styles.blocker} onClick={() => nextRef.current?.focus()} />
			<div ref={spotRef} className={styles.spotlight} />
			<div
				ref={cardRef}
				className={styles.card}
				role="dialog"
				aria-modal="true"
				aria-labelledby="tour-title"
				aria-describedby="tour-text"
				onKeyDown={onKeyDown}
			>
				<div key={step.id} className={styles.body}>
					<h2 id="tour-title" className={styles.title}>{step.title}</h2>
					<p id="tour-text" className={styles.text}>{step.text}</p>
				</div>
				<div className={styles.footer}>
					{steps.length > 1 && (
						<span className={styles.count}>
							<span className={styles['sr-only']}>Step </span>
							{index + 1} of {steps.length}
						</span>
					)}
					{!last && (
						<button type="button" className={styles.quiet} onClick={skip}>Skip tour</button>
					)}
					<span className={styles.spacer} />
					{index > 0 && (
						<button type="button" className={styles.quiet} onClick={back}>Back</button>
					)}
					<button ref={nextRef} type="button" className={styles.next} onClick={next}>
						{last ? 'Done' : 'Next'}
					</button>
				</div>
			</div>
		</div>
	);
}
