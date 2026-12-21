'use client';

import { useCallback, useEffect, useImperativeHandle, useRef, useState } from 'react';
import type { Ref } from 'react';
import { usePathname } from 'next/navigation';
import styles from './GuidedTour.module.css';

const STORAGE_KEY = 'ck:tour';

interface TourStep {
	id: string;
	selector: string; // CSS selector for the target element (data-tour attributes, stable across CSS-module hashing)
	title: string;
	text: string;
	position: 'bottom' | 'right' | 'left' | 'top';
	page?: string; // only show on this page (path prefix)
}

// All possible tour steps — shown contextually based on page
const ALL_STEPS: TourStep[] = [
	// Sidebar tour (shown on first login, any page)
	{ id: 'nav-clips', selector: 'a[href="/clips"]', title: 'CLIPS', text: 'Your footage lives here. Upload videos or images to start keying.', position: 'right' },
	{ id: 'nav-jobs', selector: 'a[href="/jobs"]', title: 'JOBS', text: 'Track processing progress. See running, queued, and completed jobs.', position: 'right' },
	{ id: 'nav-nodes', selector: 'a[href="/nodes"]', title: 'NODES', text: 'Connect GPU nodes to the render farm. More GPUs = faster processing.', position: 'right' },
	{ id: 'nav-settings', selector: 'a[href="/settings"]', title: 'SETTINGS', text: 'Configure inference parameters and output format defaults.', position: 'right' },

	// Clips page
	{ id: 'clips-upload', selector: '[data-tour~="clips-upload"]', title: 'UPLOAD', text: 'Drag & drop green screen footage here, or click to browse. Supports video (MP4, MOV), images (PNG, EXR, JPG), and ZIP archives.', position: 'bottom', page: '/clips' },

	// Clip detail page — comprehensive walkthrough
	{ id: 'clip-viewer', selector: '[data-tour~="clip-viewer"]', title: 'FRAME VIEWER', text: 'Preview your footage frame by frame. Use the scrubber to navigate. Switch between Input, Alpha, and Output passes.', position: 'bottom', page: '/clips/' },
	{ id: 'clip-state', selector: '[data-tour~="clip-state"]', title: 'CLIP STATE', text: 'RAW = needs alpha hints. READY = has hints, ready for keying. COMPLETE = fully processed with output passes available.', position: 'left', page: '/clips/' },
	{ id: 'clip-inference-form', selector: '[data-tour~="clip-inference-form"]', title: 'INFERENCE SETTINGS', text: 'Fine-tune the keying parameters. The defaults work well for most green screen footage. Advanced users can adjust refiner scale and backbone settings.', position: 'left', page: '/clips/' },
	{ id: 'clip-output-config', selector: '[data-tour~="clip-output-config"]', title: 'OUTPUT PASSES', text: 'Processed = premultiplied RGBA EXR (drop into Nuke/AE). Comp = PNG preview. FG/Matte are separate passes for advanced compositing.', position: 'left', page: '/clips/' },
	{ id: 'clip-pipeline', selector: '[data-tour~="clip-pipeline"]', title: 'RUN PIPELINE', text: 'One click to do everything: generate alpha hints (GVM) then key the footage (inference). Automatically shards across all available GPUs.', position: 'left', page: '/clips/' },
	{ id: 'clip-individual', selector: '[data-tour~="clip-individual"]', title: 'INDIVIDUAL STEPS', text: 'Or run steps separately. "Run GVM Alpha" generates hints only. "Run Inference" keys footage using existing hints. Useful for re-keying with different params.', position: 'left', page: '/clips/' },
	{ id: 'clip-cost', selector: '[data-tour~="clip-cost"]', title: 'GPU COST ESTIMATE', text: 'Shows estimated processing time and GPU credit cost based on frame count and recent job history. Helps you plan before submitting.', position: 'left', page: '/clips/' },
	{ id: 'clip-download', selector: '[data-tour~="clip-download"]', title: 'DOWNLOAD', text: 'After processing completes, download your keyed EXR sequence. Individual passes (FG, Matte, Comp) available as separate downloads.', position: 'left', page: '/clips/' },

	// Jobs page — comprehensive walkthrough
	{ id: 'jobs-sections', selector: '[data-tour~="jobs-sections"]', title: 'JOB DASHBOARD', text: 'All your processing jobs in one place. Organized into Running, Queued, and History sections.', position: 'bottom', page: '/jobs' },
	{ id: 'jobs-running', selector: '[data-tour~="jobs-running"]', title: 'JOB PROGRESS', text: 'Running jobs show real-time frame progress, FPS, and duration. Click any job to expand its error log or details.', position: 'bottom', page: '/jobs' },
	{ id: 'jobs-shards', selector: '[data-tour~="jobs-shards"]', title: 'SHARDED JOBS', text: 'Large clips are split across multiple GPUs. Click a shard group to expand and see each GPU\'s progress. The blue bar shows combined progress.', position: 'bottom', page: '/jobs' },
	{ id: 'jobs-queue', selector: '[data-tour~="jobs-queue"]', title: 'QUEUE POSITION', text: 'Queued jobs show your position (#1, #2...) and estimated wait time based on recent processing speeds.', position: 'bottom', page: '/jobs' },
	{ id: 'jobs-cancel', selector: '[data-tour~="jobs-cancel"]', title: 'CANCEL & MANAGE', text: 'Cancel running or queued jobs. Cancelled jobs still count GPU time used. Failed jobs can be retried.', position: 'bottom', page: '/jobs' },

	// Nodes page — comprehensive walkthrough
	{ id: 'nodes-overview', selector: '[data-tour~="nodes-overview"]', title: 'RENDER FARM', text: 'Your connected GPU nodes. Green = online and ready. Yellow = processing a job. Each node shows its GPU, reputation score, and status.', position: 'bottom', page: '/nodes' },
	{ id: 'nodes-token', selector: '[data-tour~="nodes-token"]', title: 'SETUP GUIDE', text: 'Click to open the node setup guide. Generate a token, copy the docker-compose config, and spin up a node in minutes.', position: 'bottom', page: '/nodes' },
	{ id: 'nodes-tokens', selector: '[data-tour~="nodes-tokens"]', title: 'NODE TOKENS', text: 'Each node needs a unique token to authenticate. Tokens are grouped by org. Revoke tokens to disconnect nodes.', position: 'bottom', page: '/nodes' },
	{ id: 'nodes-local-gpu', selector: '[data-tour~="nodes-local-gpu"]', title: 'LOCAL GPU', text: 'Toggle whether this server\'s own GPU processes jobs. Disable to reserve it, or set a claim delay to give remote nodes priority.', position: 'bottom', page: '/nodes' },
	{ id: 'nodes-reputation', selector: '[data-tour~="nodes-reputation"]', title: 'REPUTATION SCORE', text: 'Click any node\'s score to see the breakdown: success rate (50%), speed (20%), uptime (30%). Low scores mean the node drops jobs or goes offline frequently.', position: 'bottom', page: '/nodes' },

	// Settings page
	{ id: 'settings-outputs', selector: '[data-tour~="settings-outputs"]', title: 'DEFAULT SETTINGS', text: 'Set default inference parameters and output passes for all new jobs. These can be overridden per-clip on the clip detail page.', position: 'bottom', page: '/settings' },
];

/** Imperative handle mirroring the Svelte component's exported `reset()` function. */
export interface GuidedTourHandle {
	reset: () => void;
}

function loadDismissed(): Set<string> {
	try {
		const raw = localStorage.getItem(STORAGE_KEY);
		return raw ? new Set<string>(JSON.parse(raw) as string[]) : new Set<string>();
	} catch {
		return new Set<string>();
	}
}

function findVisibleTarget(selector: string): HTMLElement | null {
	const candidates = Array.from(document.querySelectorAll(selector));
	for (const candidate of candidates) {
		const rect = candidate.getBoundingClientRect();
		if (
			rect.width > 0 &&
			rect.height > 0 &&
			rect.right > 0 &&
			rect.left < window.innerWidth &&
			rect.bottom > 0 &&
			rect.top < window.innerHeight
		) {
			return candidate as HTMLElement;
		}
	}
	return null;
}

export default function GuidedTour({ ref }: { ref?: Ref<GuidedTourHandle> }) {
	const pathname = usePathname();
	const [currentStep, setCurrentStep] = useState<TourStep | null>(null);
	const [tooltipStyle, setTooltipStyle] = useState<{ top: string; left: string }>({
		top: '0px',
		left: '0px',
	});
	const dismissedRef = useRef<Set<string>>(new Set());

	function saveDismissed() {
		localStorage.setItem(STORAGE_KEY, JSON.stringify([...dismissedRef.current]));
	}

	const positionTooltip = useCallback((target: HTMLElement, position: string) => {
		const rect = target.getBoundingClientRect();
		const gap = 12;

		let top = 0;
		let left = 0;

		if (position === 'right') {
			top = rect.top + rect.height / 2;
			left = rect.right + gap;
		} else if (position === 'bottom') {
			top = rect.bottom + gap;
			left = rect.left + rect.width / 2;
		} else if (position === 'left') {
			top = rect.top + rect.height / 2;
			left = rect.left - gap;
		} else if (position === 'top') {
			top = rect.top - gap;
			left = rect.left + rect.width / 2;
		}

		setTooltipStyle({ top: `${top}px`, left: `${left}px` });
	}, []);

	const showNextStep = useCallback(() => {
		const currentPath = pathname;

		for (const step of ALL_STEPS) {
			if (dismissedRef.current.has(step.id)) continue;
			if (step.page && !currentPath.startsWith(step.page)) continue;

			const el = findVisibleTarget(step.selector);
			if (!el) continue;

			setCurrentStep(step);
			positionTooltip(el, step.position);
			return;
		}
		setCurrentStep(null);
	}, [pathname, positionTooltip]);

	// Keep the latest showNextStep reachable from deferred timers
	const showNextStepRef = useRef(showNextStep);
	useEffect(() => {
		showNextStepRef.current = showNextStep;
	}, [showNextStep]);

	useEffect(() => {
		dismissedRef.current = loadDismissed();
		// Small delay to ensure DOM is rendered
		const t = setTimeout(() => showNextStepRef.current(), 500);
		return () => clearTimeout(t);
	}, []);

	// Re-check when page changes — delay to let DOM render
	const lastPathRef = useRef('');
	useEffect(() => {
		if (pathname !== lastPathRef.current) {
			lastPathRef.current = pathname;
			// Wait for page DOM to render before looking for elements
			const t = setTimeout(() => showNextStepRef.current(), 600);
			return () => clearTimeout(t);
		}
	}, [pathname]);

	function dismissStep() {
		if (currentStep) {
			dismissedRef.current.add(currentStep.id);
			saveDismissed();
		}
		// Find next undismissed step for current page
		showNextStep();
	}

	function dismissAll() {
		for (const step of ALL_STEPS) dismissedRef.current.add(step.id);
		saveDismissed();
		setCurrentStep(null);
	}

	useImperativeHandle(ref, () => ({
		reset() {
			dismissedRef.current = new Set();
			localStorage.removeItem(STORAGE_KEY);
			setTimeout(() => showNextStepRef.current(), 100);
		},
	}));

	return (
		<>
			{currentStep && (
				<div className={styles['tour-overlay']} onClick={dismissAll}>
					<div
						className={`${styles['tour-tooltip']} ${styles[currentStep.position]}`}
						style={tooltipStyle}
						onClick={(e) => e.stopPropagation()}
					>
						<div className={styles['tour-header']}>
							<span className={`${styles['tour-title']} mono`}>{currentStep.title}</span>
							<button type="button" className={`${styles['tour-skip']} mono`} onClick={dismissAll}>
								SKIP TOUR
							</button>
						</div>
						<p className={styles['tour-text']}>{currentStep.text}</p>
						<button type="button" className={`${styles['tour-next']} mono`} onClick={dismissStep}>
							GOT IT
							<svg width="10" height="10" viewBox="0 0 14 14" fill="none">
								<path
									d="M3 7h8M8 4l3 3-3 3"
									stroke="currentColor"
									strokeWidth="1.5"
									strokeLinecap="round"
									strokeLinejoin="round"
								/>
							</svg>
						</button>
					</div>
				</div>
			)}
		</>
	);
}