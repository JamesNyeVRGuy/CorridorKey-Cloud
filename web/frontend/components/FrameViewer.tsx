'use client';

import { useEffect, useId, useRef, useState, useSyncExternalStore } from 'react';
import type { ChangeEvent, CSSProperties, PointerEvent, SyntheticEvent } from 'react';
import { api, authFetch, getFileTransferBase } from '@/lib/api';
import {
	formatFrameCounter,
	formatNotReadyHint,
	formatScrubberValueText,
	lastFrameIndex,
} from '@/lib/frames';
import { clampViewerPasses, PASS_LABELS } from '@/lib/passes';
import type { ViewerMode as Mode } from '@/lib/passes';
import type { RetentionNotice } from '@/lib/retention';
import {
	ArrowLeftRight,
	ChevronDown,
	ChevronFirst,
	ChevronLast,
	ChevronLeft,
	ChevronRight,
	Clapperboard,
	Columns2,
	Download,
	Film,
	SlidersHorizontal,
	Square,
	SquareSplitHorizontal,
	X,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
	DropdownMenu,
	DropdownMenuCheckboxItem,
	DropdownMenuContent,
	DropdownMenuItem,
	DropdownMenuLabel,
	DropdownMenuRadioGroup,
	DropdownMenuRadioItem,
	DropdownMenuSeparator,
	DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import Filmstrip from './Filmstrip';
import styles from './FrameViewer.module.css';

/** Keyboard shortcut hint shown at the end of a menu item. */
function Kbd({ children }: { children: string }) {
	return <kbd className="ml-auto tabular-nums text-[10px] text-muted-foreground">{children}</kbd>;
}

type CompareMode = 'split' | 'wipe';
type BgMode = 'checker' | 'black' | 'white' | 'green';

const OUTPUT_PASSES = new Set(['fg', 'matte', 'comp', 'processed']);

const BG_MODES: BgMode[] = ['checker', 'black', 'white', 'green'];
const BG_LABELS: Record<BgMode, string> = { checker: 'Checkerboard', black: 'Black', white: 'White', green: 'Green' };
const RESET_VIEW = { zoom: 1, panX: 0, panY: 0 };
const FILMSTRIP_STORAGE_KEY = 'corridorkey.filmstripOpen';

// The original was fully client-rendered (adapter-static). Next.js dynamic
// routes are server-rendered on demand, so everything that reads localStorage
// is deferred until after hydration.
const subscribeNoop = () => () => {};

function cx(...names: (string | false | null | undefined)[]): string {
	return names.filter(Boolean).join(' ');
}

function drawHistogram(histCanvas: HTMLCanvasElement | null, imgEl: HTMLImageElement) {
	if (!histCanvas) return;
	const ctx = histCanvas.getContext('2d');
	if (!ctx) return;

	const w = 256, h = 80;
	histCanvas.width = w;
	histCanvas.height = h;

	// Sample the image
	const tmp = document.createElement('canvas');
	tmp.width = imgEl.naturalWidth;
	tmp.height = imgEl.naturalHeight;
	const tctx = tmp.getContext('2d');
	if (!tctx) return;

	let data: Uint8ClampedArray;
	try {
		tctx.drawImage(imgEl, 0, 0);
		data = tctx.getImageData(0, 0, tmp.width, tmp.height).data;
	} catch {
		// Tainted canvas (CORS) or other error
		ctx.clearRect(0, 0, w, h);
		ctx.fillStyle = '#666';
		ctx.font = '10px monospace';
		ctx.fillText('Cannot read pixels', 10, 40);
		return;
	}

	const rHist = new Uint32Array(256);
	const gHist = new Uint32Array(256);
	const bHist = new Uint32Array(256);

	for (let i = 0; i < data.length; i += 16) { // sample every 4th pixel
		rHist[data[i]]++;
		gHist[data[i + 1]]++;
		bHist[data[i + 2]]++;
	}

	const maxVal = Math.max(...rHist, ...gHist, ...bHist) || 1;

	ctx.clearRect(0, 0, w, h);
	ctx.globalAlpha = 0.5;

	for (let i = 0; i < 256; i++) {
		ctx.fillStyle = '#ff4444';
		ctx.fillRect(i, h - (rHist[i] / maxVal) * h, 1, (rHist[i] / maxVal) * h);
		ctx.fillStyle = '#44ff44';
		ctx.fillRect(i, h - (gHist[i] / maxVal) * h, 1, (gHist[i] / maxVal) * h);
		ctx.fillStyle = '#4488ff';
		ctx.fillRect(i, h - (bHist[i] / maxVal) * h, 1, (bHist[i] / maxVal) * h);
	}
}

interface FrameViewerProps {
	clipName: string;
	previewRev?: string;
	frameCount?: number;
	availablePasses?: string[];
	completedFrames?: number;
	onCurrentFrameChange?: (frame: number) => void;
	/** Grow to fill the parent's height (the parent must be a flex column). */
	fill?: boolean;
	/** In/out marks (frame indices, inclusive); null when not set. */
	inPoint?: number | null;
	outPoint?: number | null;
	/** Marking is enabled when these are given (I / O keys, bar buttons). */
	onMarkIn?: (frame: number) => void;
	onMarkOut?: (frame: number) => void;
	onClearMarks?: () => void;
	/** Optional retention message shown above the Download action. */
	retentionNotice?: RetentionNotice | null;
}

export default function FrameViewer({
	clipName,
	previewRev,
	frameCount = 0,
	availablePasses = ['input'],
	completedFrames = -1,
	onCurrentFrameChange,
	fill = false,
	inPoint = null,
	outPoint = null,
	onMarkIn,
	onMarkOut,
	onClearMarks,
	retentionNotice = null,
}: FrameViewerProps) {
	const [currentFrame, setCurrentFrame] = useState(0);
	// Latest frame and mark handlers for the window key listener.
	const marksRef = useRef({ currentFrame, inPoint, outPoint, onMarkIn, onMarkOut, onClearMarks });
	useEffect(() => {
		marksRef.current = { currentFrame, inPoint, outPoint, onMarkIn, onMarkOut, onClearMarks };
	});
	const canMark = Boolean(onMarkIn && onMarkOut);
	const canCompare = availablePasses.length > 1;
	// selectLayout reads current state; the key listener calls the latest one.
	const selectLayoutRef = useRef<(next: 'single' | CompareMode) => void>(() => {});
	const availablePassesRef = useRef(availablePasses);
	useEffect(() => {
		selectLayoutRef.current = selectLayout;
		availablePassesRef.current = availablePasses;
	});
	const hasMarks = inPoint != null || outPoint != null;
	useEffect(() => { onCurrentFrameChange?.(currentFrame); }, [currentFrame, onCurrentFrameChange]);
	const [frameAspectRatio, setFrameAspectRatio] = useState(16 / 9);
	const [viewportHeight, setViewportHeight] = useState(0);
	const [viewerWidth, setViewerWidth] = useState(0);
	const [zoomFullRes, setZoomFullRes] = useState(false);
	const [fullResToggled, setFullResToggled] = useState(false);
	const [loadedFullResUrls, setLoadedFullResUrls] = useState<Set<string>>(() => new Set());
	const [selectedPassState, setSelectedPass] = useState('input');
	const [loading, setLoading] = useState(false);
	const [error, setError] = useState(false);
	const [modeState, setMode] = useState<Mode>('frame');
	const [compareMode, setCompareMode] = useState<CompareMode>('split');
	const [comparePassState, setComparePass] = useState('input');
	const { selectedPass, comparePass, mode } = clampViewerPasses(
		availablePasses,
		selectedPassState,
		comparePassState,
		modeState,
	);
	useEffect(() => {
		if (selectedPass !== selectedPassState) {
			setSelectedPass(selectedPass);
			setLoading(false);
			setError(false);
		}
		if (comparePass !== comparePassState) {
			setComparePass(comparePass);
		}
		if (mode !== modeState) {
			setMode(mode);
			setEncodeStatus('idle');
		}
	}, [selectedPass, selectedPassState, comparePass, comparePassState, mode, modeState]);
	const [bgMode, setBgMode] = useState<BgMode>('checker');
	const [onionSkin, setOnionSkin] = useState(false);
	const [showHistogram, setShowHistogram] = useState(false);
	const [playbackFps, setPlaybackFps] = useState(24);
	const [wipePos, setWipePos] = useState(50);
	// Video encode progress: idle, encoding, stitching, ready, error
	const [encodeStatus, setEncodeStatus] = useState('idle');
	const [encodeCurrent, setEncodeCurrent] = useState(0);
	const [encodeTotal, setEncodeTotal] = useState(0);
	const [view, setView] = useState(RESET_VIEW);
	const [settledStripKey, setSettledStripKey] = useState<string | null>(null);
	const [filmstripOpen, setFilmstripOpen] = useState<boolean | null>(null);
	const filmstripId = useId();
	const mounted = useSyncExternalStore(subscribeNoop, () => true, () => false);
	const stripKey = `${clipName}\0${selectedPass}\0${previewRev ?? ''}`;

	// Non-rendered values: refs, not state (read only inside handlers/effects).
	const wipeDragging = useRef(false);
	const isPanning = useRef(false);
	const panStart = useRef({ x: 0, y: 0, originX: 0, originY: 0 });
	const histCanvasRef = useRef<HTMLCanvasElement>(null);
	const mainImgRef = useRef<HTMLImageElement>(null);
	const viewportRef = useRef<HTMLDivElement>(null);
	const scrubInputRef = useRef<HTMLInputElement>(null);
	const previousFrame = useRef(currentFrame);
	const navigationDirection = useRef<-1 | 0 | 1>(0);

	const isZoomed = view.zoom > 1.05;

	function resetZoom() {
		setView(RESET_VIEW);
	}

	function beginEncode() {
		setEncodeStatus('encoding');
		setEncodeCurrent(0);
		setEncodeTotal(0);
	}

	function selectMode(next: Mode) {
		setMode(next);
		if (next === 'video') beginEncode();
		else setEncodeStatus('idle');
	}

	/** Single view, or compare two passes as a wipe or side by side. */
	function selectLayout(next: 'single' | CompareMode) {
		if (next === 'single') {
			selectMode('frame');
			return;
		}
		if (!canCompare) return;
		setCompareMode(next);
		if (mode !== 'compare') {
			// Comparing a pass with itself shows nothing: default B to another pass.
			if (comparePass === selectedPass) {
				const other = selectedPass !== 'input' && availablePasses.includes('input')
					? 'input'
					: availablePasses.find((pass) => pass !== selectedPass);
				if (other) setComparePass(other);
			}
			selectMode('compare');
		}
	}

	function swapComparePasses() {
		const a = selectedPass;
		setSelectedPass(comparePass);
		setComparePass(a);
	}

	function updateWipePos(e: PointerEvent<HTMLDivElement>) {
		const vp = viewportRef.current;
		if (!vp) return;
		const rect = vp.getBoundingClientRect();
		const x = Math.max(0, Math.min(e.clientX - rect.left, rect.width));
		setWipePos((x / rect.width) * 100);
	}

	function onWipePointerDown(e: PointerEvent<HTMLDivElement>) {
		wipeDragging.current = true;
		e.currentTarget.setPointerCapture(e.pointerId);
		updateWipePos(e);
	}

	function onWipePointerMove(e: PointerEvent<HTMLDivElement>) {
		if (!wipeDragging.current) return;
		updateWipePos(e);
	}

	function onWipePointerUp() {
		wipeDragging.current = false;
	}

	function onImgLoad(e: SyntheticEvent<HTMLImageElement>) {
		const { naturalWidth, naturalHeight } = e.currentTarget;
		if (naturalWidth > 0 && naturalHeight > 0) setFrameAspectRatio(naturalWidth / naturalHeight);
		setLoading(false);
		setError(false);
		if (showHistogram) drawHistogram(histCanvasRef.current, e.currentTarget);
	}

	function onMainImgLoad(e: SyntheticEvent<HTMLImageElement>) {
		onImgLoad(e);
		setSettledStripKey(stripKey);
	}

	function onMainImgError() {
		onImgError();
		setSettledStripKey(stripKey);
	}

	function toggleFilmstrip() {
		setFilmstripOpen((prev) => {
			const next = !(prev ?? false);
			try {
				window.localStorage.setItem(FILMSTRIP_STORAGE_KEY, next ? '1' : '0');
			} catch {
				// ignore storage errors
			}
			return next;
		});
	}

	function onVideoMetadata(e: SyntheticEvent<HTMLVideoElement>) {
		const { videoWidth, videoHeight } = e.currentTarget;
		if (videoWidth > 0 && videoHeight > 0) setFrameAspectRatio(videoWidth / videoHeight);
	}

	function onImgError() {
		setLoading(false);
		setError(true);
	}

	function onFrameChange(e: ChangeEvent<HTMLInputElement>) {
		setCurrentFrame(parseInt(e.target.value, 10));
		setLoading(true);
		setError(false);
	}

	function switchPass(pass: string) {
		setSelectedPass(pass);
		if (mode === 'frame') {
			setLoading(true);
			setError(false);
		}
		if (mode === 'video') beginEncode();
	}

	function changeFps(fps: number) {
		setPlaybackFps(fps);
		if (mode === 'video') beginEncode();
	}

	function onPanStart(e: PointerEvent<HTMLDivElement>) {
		// Let wipe handle capture its own events
		if ((e.target as Element).closest('[data-wipe-divider]')) return;
		if (!isZoomed) return;
		isPanning.current = true;
		panStart.current = { x: e.clientX, y: e.clientY, originX: view.panX, originY: view.panY };
		e.currentTarget.setPointerCapture(e.pointerId);
		e.preventDefault();
	}

	function onPanMove(e: PointerEvent<HTMLDivElement>) {
		if (!isPanning.current) return;
		const s = panStart.current;
		setView((v) => ({ ...v, panX: s.originX + (e.clientX - s.x), panY: s.originY + (e.clientY - s.y) }));
	}

	function onPanEnd() {
		isPanning.current = false;
	}

	// React registers `wheel` as passive, so attach natively with passive: false
	// to keep preventDefault() working (mirrors the Svelte onwheel handler).
	useEffect(() => {
		const el = viewportRef.current;
		if (!mounted || !el || mode === 'video') return;
		const handler = (e: WheelEvent) => {
			e.preventDefault();
			const rect = el.getBoundingClientRect();
			const mouseX = e.clientX - rect.left;
			const mouseY = e.clientY - rect.top;
			const factor = e.deltaY > 0 ? 0.9 : 1.1;
			setView((v) => {
				const zoom = Math.max(1, Math.min(10, v.zoom * factor));
				if (zoom <= 1) return RESET_VIEW;
				// Zoom toward cursor
				const scale = zoom / v.zoom;
				return {
					zoom,
					panX: mouseX - scale * (mouseX - v.panX),
					panY: mouseY - scale * (mouseY - v.panY),
				};
			});
		};
		el.addEventListener('wheel', handler, { passive: false });
		return () => el.removeEventListener('wheel', handler);
	}, [mounted, mode]);

	useEffect(() => {
		if (!mounted) return;
		const updateViewportHeight = () => setViewportHeight(window.innerHeight);
		updateViewportHeight();
		window.addEventListener('resize', updateViewportHeight);
		return () => window.removeEventListener('resize', updateViewportHeight);
	}, [mounted]);

	useEffect(() => {
		if (!mounted) return;
		try {
			const saved = window.localStorage.getItem(FILMSTRIP_STORAGE_KEY);
			if (saved === '1' || saved === '0') {
				setFilmstripOpen(saved === '1');
				return;
			}
		} catch {
			// ignore storage errors
		}
		setFilmstripOpen(!window.matchMedia('(max-width: 768px)').matches);
	}, [mounted]);

	useEffect(() => {
		const el = viewportRef.current;
		if (!mounted || !el) return;
		const updateWidth = () => setViewerWidth(el.getBoundingClientRect().width);
		updateWidth();
		const observer = new ResizeObserver(updateWidth);
		observer.observe(el);
		return () => observer.disconnect();
	}, [mounted]);

	useEffect(() => {
		if (view.zoom <= 1.05) {
			setZoomFullRes(false);
			return;
		}
		const timer = window.setTimeout(() => setZoomFullRes(true), 200);
		return () => window.clearTimeout(timer);
	}, [view.zoom]);

	useEffect(() => {
		const difference = currentFrame - previousFrame.current;
		if (difference) navigationDirection.current = difference > 0 ? 1 : -1;
		previousFrame.current = currentFrame;
	}, [currentFrame]);

	// svelte:window onkeydown — active even while the component renders null.
	useEffect(() => {
		if (mode === 'video') return;
		const handler = (e: KeyboardEvent) => {
			if (e.defaultPrevented) return;
			const target = e.target;
			const onOwnScrubber = scrubInputRef.current !== null && target === scrubInputRef.current;
			const isEditable =
				target instanceof HTMLInputElement ||
				target instanceof HTMLTextAreaElement ||
				target instanceof HTMLSelectElement ||
				(target instanceof HTMLElement && target.isContentEditable);
			if (isEditable && !onOwnScrubber) return;
			if (document.querySelector('[aria-modal="true"], [role="dialog"]:not([data-state="closed"]), [role="alertdialog"]:not([data-state="closed"])')) return;
			if (document.querySelector('[role="menu"]:not([data-state="closed"]), [role="listbox"]:not([data-state="closed"]), [data-slot="popover-content"]:not([data-state="closed"]), [data-radix-popover-content]:not([data-state="closed"])')) return;
			const isNavKey =
				e.key === 'ArrowLeft' ||
				e.key === 'ArrowRight' ||
				e.key === 'ArrowUp' ||
				e.key === 'ArrowDown' ||
				e.key === 'Home' ||
				e.key === 'End';
			if (isNavKey) {
				if (onOwnScrubber) return;
				if (target instanceof Element && target.closest('[data-slot="toggle-group"], [role="menu"], [role="listbox"], [role="radiogroup"]')) return;
			}
			const last = frameCount - 1;
			if (e.ctrlKey || e.metaKey) return;
			if (e.code === 'KeyX' && e.altKey) {
				const m = marksRef.current;
				if (m.onClearMarks) { e.preventDefault(); m.onClearMarks(); }
				return;
			}
			if (e.altKey) return;
			switch (e.key) {
				case 'ArrowLeft': e.preventDefault(); setCurrentFrame((f) => Math.max(0, f - 1)); break;
				case 'ArrowRight': e.preventDefault(); setCurrentFrame((f) => Math.min(last, f + 1)); break;
				case 'Home': e.preventDefault(); setCurrentFrame(0); break;
				case 'End': e.preventDefault(); setCurrentFrame(last); break;
				case '+': case '=': e.preventDefault(); setView((v) => ({ ...v, zoom: Math.min(10, v.zoom * 1.2) })); break;
				case '-': e.preventDefault(); setView((v) => {
					const z = Math.max(1, v.zoom * 0.8);
					return z <= 1.05 ? { zoom: z, panX: 0, panY: 0 } : { ...v, zoom: z };
				}); break;
				case '0': case '1': e.preventDefault(); setView(RESET_VIEW); break;
				case '2': e.preventDefault(); setView((v) => ({ ...v, zoom: 2 })); break;
				case '4': e.preventDefault(); setView((v) => ({ ...v, zoom: 4 })); break;
				case 'w': e.preventDefault(); if (mode === 'compare') setCompareMode((m) => (m === 'wipe' ? 'split' : 'wipe')); else if (availablePassesRef.current.length > 1) selectLayoutRef.current('wipe'); break;
				case 'b': e.preventDefault(); setBgMode((m) => BG_MODES[(BG_MODES.indexOf(m) + 1) % BG_MODES.length]); break;
				case 'h': e.preventDefault(); setShowHistogram((h) => !h); break;
				case 'n': e.preventDefault(); setOnionSkin((o) => !o); break;
				case 'i': case 'I': case 'o': case 'O': {
					const m = marksRef.current;
					if (!m.onMarkIn || !m.onMarkOut || frameCount <= 0) break;
					e.preventDefault();
					const isIn = e.key.toLowerCase() === 'i';
					const clampedFrame = Math.min(last, Math.max(0, m.currentFrame));
					if (e.shiftKey) {
						// Shift+I / Shift+O jump to the mark.
						const target = isIn ? m.inPoint : m.outPoint;
						if (target != null) setCurrentFrame(Math.min(last, Math.max(0, target)));
					} else if (isIn) m.onMarkIn(clampedFrame);
					else m.onMarkOut(clampedFrame);
					break;
				}

				case 'f': e.preventDefault(); setFullResToggled((enabled) => !enabled); break;
			}
		};
		window.addEventListener('keydown', handler);
		return () => window.removeEventListener('keydown', handler);
	}, [mode, frameCount]);

	// Redraw histogram when frame changes or histogram toggled
	useEffect(() => {
		const imgEl = mainImgRef.current;
		if (!imgEl || !showHistogram) return;
		const draw = () => drawHistogram(histCanvasRef.current, imgEl);
		if (imgEl.complete && imgEl.naturalWidth > 0) {
			draw();
		} else {
			// Image not loaded yet — wait for it
			imgEl.addEventListener('load', draw, { once: true });
			return () => imgEl.removeEventListener('load', draw);
		}
	}, [currentFrame, selectedPass, showHistogram]);

	// Poll video encode progress while the Play tab is open.
	useEffect(() => {
		if (mode !== 'video') return;
		let stopped = false;
		const timer = setInterval(async () => {
			try {
				const base = getFileTransferBase();
				const res = await authFetch(
					`${base}/api/preview/${encodeURIComponent(clipName)}/${selectedPass}/video/progress?fps=${playbackFps}`
				);
				const data = await res.json();
				if (stopped) return;
				setEncodeStatus(data.status);
				setEncodeCurrent(data.current ?? 0);
				setEncodeTotal(data.total ?? 0);
				if (data.status === 'ready' || data.status === 'error' || data.status === 'idle') {
					stopped = true;
					clearInterval(timer);
				}
			} catch {
				// ignore
			}
		}, 500);
		return () => {
			stopped = true;
			clearInterval(timer);
		};
	}, [mode, clipName, selectedPass, playbackFps]);

	const previewTier: 720 | 1280 = viewerWidth > 0 && mounted && viewerWidth * window.devicePixelRatio <= 720 ? 720 : 1280;
	const fullRes = zoomFullRes || fullResToggled;
	const imgUrl = mounted && viewerWidth > 0 && frameCount > 0
		? api.preview.url(clipName, selectedPass, currentFrame, { max: previewTier, fmt: 'webp', rev: previewRev })
		: null;
	const fullResImgUrl = mounted && frameCount > 0
		? api.preview.url(clipName, selectedPass, currentFrame, { rev: previewRev })
		: null;
	const compareUrl = mounted && viewerWidth > 0 && frameCount > 0
		? api.preview.url(clipName, comparePass, currentFrame, { max: previewTier, fmt: 'webp', rev: previewRev })
		: null;
	const fullResCompareUrl = mounted && frameCount > 0
		? api.preview.url(clipName, comparePass, currentFrame, { rev: previewRev })
		: null;
	useEffect(() => {
		setLoadedFullResUrls(new Set());
	}, [fullResImgUrl, fullResCompareUrl]);

	useEffect(() => {
		if (!mounted || viewerWidth <= 0 || mode === 'video' || frameCount < 2) return;
		const direction = navigationDirection.current;
		const offsets = direction > 0 ? [-2, -1, 1, 2, 3, 4] : direction < 0 ? [-4, -3, -2, -1, 1, 2] : [-2, -1, 1, 2];
		const passes = mode === 'compare' ? [...new Set([selectedPass, comparePass])] : [selectedPass];
		const requests = passes.flatMap((pass) => offsets
			.map((offset) => currentFrame + offset)
			.filter((frame) => frame >= 0 && frame < frameCount)
			.filter((frame) => !OUTPUT_PASSES.has(pass) || completedFrames < 0 || frame < completedFrames)
			.map((frame) => {
				const image = new Image();
				image.decoding = 'async';
				image.crossOrigin = 'use-credentials';
				image.src = api.preview.url(clipName, pass, frame, { max: previewTier, fmt: 'webp', rev: previewRev });
				return image;
			}));
		return () => requests.forEach((image) => image.removeAttribute('src'));
	}, [mounted, viewerWidth, mode, frameCount, currentFrame, selectedPass, comparePass, completedFrames, clipName, previewRev, previewTier]);

	if (!mounted) return null;

	const frameNotReady =
		completedFrames >= 0 && OUTPUT_PASSES.has(selectedPass) && currentFrame >= completedFrames;
	const compareNotReady =
		completedFrames >= 0 && OUTPUT_PASSES.has(comparePass) && currentFrame >= completedFrames;
	const progressPct =
		completedFrames >= 0 && frameCount > 0 ? Math.max(0, Math.min(100, (completedFrames / frameCount) * 100)) : -1;
	const lastFrame = lastFrameIndex(frameCount);
	const clampedFrame = Math.min(lastFrame, Math.max(0, currentFrame));
	const counter = formatFrameCounter(currentFrame, frameCount);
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

	const viewportStyle = {
		'--zoom-transform': `scale(${view.zoom}) translate(${view.panX / view.zoom}px, ${view.panY / view.zoom}px)`,
		'--frame-aspect-ratio': frameAspectRatio,
		'--frame-max-width': viewportHeight > 0 ? `${viewportHeight * 0.7 * frameAspectRatio}px` : '100%',
		'--bg': bgMode === 'black' ? '#000' : bgMode === 'white' ? '#fff' : bgMode === 'green' ? '#00b140' : '',
	} as CSSProperties;

	const prevFrameUrl =
		mounted && viewerWidth > 0 && onionSkin && currentFrame > 0 && frameCount > 0
			? api.preview.url(clipName, selectedPass, currentFrame - 1, { max: previewTier, fmt: 'webp', rev: previewRev })
			: null;
	const nextFrameUrl =
		mounted && viewerWidth > 0 && onionSkin && currentFrame < frameCount - 1 && frameCount > 0
			? api.preview.url(clipName, selectedPass, currentFrame + 1, { max: previewTier, fmt: 'webp', rev: previewRev })
			: null;
	const videoUrl =
		frameCount > 0
			? api.preview.videoUrl(clipName, selectedPass, playbackFps)
			: null;
	const downloadUrl =
		frameCount > 0
			? api.preview.downloadUrl(clipName, selectedPass)
			: null;

	const passLabel = PASS_LABELS[selectedPass] ?? selectedPass;
	const zoomIs = (z: number) => view.zoom >= z - 0.05 && view.zoom <= z + 0.05;
	const mainFullResLoaded = Boolean(fullRes && fullResImgUrl && loadedFullResUrls.has(fullResImgUrl));
	const compareFullResLoaded = Boolean(fullRes && fullResCompareUrl && loadedFullResUrls.has(fullResCompareUrl));
	const markFullResLoaded = (url: string) => {
		setLoadedFullResUrls((loaded) => new Set(loaded).add(url));
	};

	const viewport = (
		<div
			ref={viewportRef}
			className={cx(
				styles['viewer-viewport'],
				mode === 'compare' && compareMode === 'split' && styles.split,
				mode === 'compare' && compareMode === 'wipe' && styles.wipe,
				isZoomed && styles.zoomed
			)}
			onPointerDown={onPanStart}
			onPointerMove={onPanMove}
			onPointerUp={onPanEnd}
			onDoubleClick={resetZoom}
			style={viewportStyle}
		>
			{mode === 'compare' && compareMode === 'split' ? (
				<>
					<div className={styles['compare-side']}>
						{frameNotReady ? (
							<div className={styles['not-ready-overlay']}><span>Not yet rendered</span></div>
						) : imgUrl ? (
							<>
								<img src={imgUrl} crossOrigin="use-credentials" alt={`Frame ${currentFrame} — ${selectedPass}`} onLoad={onMainImgLoad} onError={() => setSettledStripKey(stripKey)} style={{ opacity: mainFullResLoaded ? 0 : undefined }} />
								{fullRes && fullResImgUrl && <img src={fullResImgUrl} crossOrigin="use-credentials" alt={`Frame ${currentFrame} — ${selectedPass} full resolution`} onLoad={() => markFullResLoaded(fullResImgUrl)} style={{ opacity: mainFullResLoaded ? 1 : 0, position: 'absolute', inset: 0 }} />}
							</>
						) : null}
						<span className={styles['compare-label']}>{PASS_LABELS[selectedPass] ?? selectedPass}</span>
					</div>
					<div className={styles['compare-divider']} />
					<div className={styles['compare-side']}>
						{compareNotReady ? (
							<div className={styles['not-ready-overlay']}><span>Not yet rendered</span></div>
						) : compareUrl ? (
							<>
								<img src={compareUrl} crossOrigin="use-credentials" alt={`Compare — ${comparePass}`} onLoad={onImgLoad} style={{ opacity: compareFullResLoaded ? 0 : undefined }} />
								{fullRes && fullResCompareUrl && <img src={fullResCompareUrl} crossOrigin="use-credentials" alt={`Compare — ${comparePass} full resolution`} onLoad={() => markFullResLoaded(fullResCompareUrl)} style={{ opacity: compareFullResLoaded ? 1 : 0, position: 'absolute', inset: 0 }} />}
							</>
						) : null}
						<span className={styles['compare-label']}>{PASS_LABELS[comparePass] ?? comparePass}</span>
					</div>
				</>
			) : mode === 'compare' && compareMode === 'wipe' ? (
				<>
					{/* Wipe: B layer (full, right side) */}
					<div className={cx(styles['wipe-layer'], styles['wipe-b'])}>
						{compareNotReady ? (
							<div className={styles['not-ready-overlay']}><span>Not yet rendered</span></div>
						) : compareUrl ? (
							<>
								<img src={compareUrl} crossOrigin="use-credentials" alt={`Compare — ${comparePass}`} onLoad={onImgLoad} style={{ opacity: compareFullResLoaded ? 0 : undefined }} />
								{fullRes && fullResCompareUrl && <img src={fullResCompareUrl} crossOrigin="use-credentials" alt={`Compare — ${comparePass} full resolution`} onLoad={() => markFullResLoaded(fullResCompareUrl)} style={{ opacity: compareFullResLoaded ? 1 : 0, position: 'absolute', inset: 0 }} />}
							</>
						) : null}
					</div>
					{/* Wipe: A layer (clipped, left side) */}
					<div className={cx(styles['wipe-layer'], styles['wipe-a'])} style={{ clipPath: `inset(0 ${100 - wipePos}% 0 0)` }}>
						{frameNotReady ? (
							<div className={styles['not-ready-overlay']}><span>Not yet rendered</span></div>
						) : imgUrl ? (
							<>
								<img src={imgUrl} crossOrigin="use-credentials" alt={`Frame ${currentFrame} — ${selectedPass}`} onLoad={onMainImgLoad} onError={() => setSettledStripKey(stripKey)} style={{ opacity: mainFullResLoaded ? 0 : undefined }} />
								{fullRes && fullResImgUrl && <img src={fullResImgUrl} crossOrigin="use-credentials" alt={`Frame ${currentFrame} — ${selectedPass} full resolution`} onLoad={() => markFullResLoaded(fullResImgUrl)} style={{ opacity: mainFullResLoaded ? 1 : 0, position: 'absolute', inset: 0 }} />}
							</>
						) : null}
					</div>
					{/* Wipe divider */}
					<div
						className={styles['wipe-divider']}
						data-wipe-divider=""
						style={{ left: `${wipePos}%` }}
						onPointerDown={onWipePointerDown}
						onPointerMove={onWipePointerMove}
						onPointerUp={onWipePointerUp}
					>
						<div className={styles['wipe-handle']}>
							<svg width="8" height="16" viewBox="0 0 8 16" fill="none"><path d="M2 4v8M6 4v8" stroke="currentColor" strokeWidth="1.2" strokeLinecap="round" /></svg>
						</div>
					</div>
					<span className={cx(styles['compare-label'], styles['wipe-label-a'])} style={{ left: '8px' }}>{PASS_LABELS[selectedPass] ?? selectedPass}</span>
					<span className={cx(styles['compare-label'], styles['wipe-label-b'])} style={{ right: '8px' }}>{PASS_LABELS[comparePass] ?? comparePass}</span>
				</>
			) : mode === 'video' && (encodeStatus === 'encoding' || encodeStatus === 'stitching') ? (
				<div className={styles['encode-progress']}>
					<div className={styles['encode-label']}>
						{encodeStatus === 'stitching'
							? 'Stitching video...'
							: <>Converting frames... {encodeCurrent} / {encodeTotal}</>}
					</div>
					<div className={styles['encode-bar']}>
						<div
							className={styles['encode-fill']}
							style={{ width: `${encodeTotal > 0 ? (encodeCurrent / encodeTotal) * 100 : 0}%` }}
						/>
					</div>
					{encodeTotal > 0 && (
						<span className={styles['encode-pct']}>{Math.round((encodeCurrent / encodeTotal) * 100)}%</span>
					)}
				</div>
			) : mode === 'video' && videoUrl ? (
				<video src={videoUrl} crossOrigin="use-credentials" controls loop autoPlay className={styles['video-player']} onLoadedMetadata={onVideoMetadata} />
			) : frameNotReady ? (
				<div className={styles['not-ready-overlay']}>
					<span>Not yet rendered</span>
					<span className={styles['not-ready-hint']}>{formatNotReadyHint(currentFrame, completedFrames)}</span>
				</div>
			) : imgUrl && !error ? (
				<>
					{prevFrameUrl && <img src={prevFrameUrl} crossOrigin="use-credentials" alt="Previous frame" className={styles['onion-prev']} />}
					{nextFrameUrl && <img src={nextFrameUrl} crossOrigin="use-credentials" alt="Next frame" className={styles['onion-next']} />}
					<img
						ref={mainImgRef}
						src={imgUrl}
						alt={`Frame ${currentFrame} — ${selectedPass}`}
						className={loading ? styles.loading : undefined}
						crossOrigin="use-credentials"
						onLoad={onMainImgLoad}
						onError={onMainImgError}
					/>
					{fullRes && fullResImgUrl && (
						<img
							src={fullResImgUrl}
							alt={`Frame ${currentFrame} — ${selectedPass} full resolution`}
							crossOrigin="use-credentials"
							onLoad={() => markFullResLoaded(fullResImgUrl)}
							style={{ opacity: mainFullResLoaded ? 1 : 0, position: 'absolute', inset: 0 }}
						/>
					)}
				</>
			) : null}
			{loading && mode === 'frame' && (
				<div className={styles.overlay}><div className={styles.spinner} /></div>
			)}
			{error && mode === 'frame' && (
				<div className={styles.overlay}><span>Frame unavailable</span></div>
			)}
			{frameCount === 0 && !videoUrl && (
				<div className={styles.overlay}><span>No frames</span></div>
			)}
			{isZoomed && (
				<button type="button" className={styles['zoom-badge']} onClick={resetZoom} title="Reset zoom (0)">
					{Math.round(view.zoom * 100)}%
				</button>
			)}
			{showHistogram && <canvas ref={histCanvasRef} className={styles['histogram-overlay']} />}
		</div>
	);

	return (
		<div className={cx(styles.viewer, fill && styles.fill)} data-tour="clip-viewer">
			{fill ? <div className={styles.stage}>{viewport}</div> : viewport}

			<div className={styles['viewer-bar']}>
				{(mode === 'frame' || mode === 'compare') && frameCount > 1 && (
					<div className={styles.transport}>
						<Button variant="ghost" size="icon-sm" className="size-7" onClick={() => setCurrentFrame(0)} title="First frame (Home)" aria-label="First frame">
							<ChevronFirst aria-hidden="true" />
						</Button>
						<Button variant="ghost" size="icon-sm" className="size-7" onClick={() => setCurrentFrame(Math.max(0, currentFrame - 1))} title="Previous frame (←)" aria-label="Previous frame">
							<ChevronLeft aria-hidden="true" />
						</Button>
						<Button variant="ghost" size="icon-sm" className="size-7" onClick={() => setCurrentFrame(Math.min(frameCount - 1, currentFrame + 1))} title="Next frame (→)" aria-label="Next frame">
							<ChevronRight aria-hidden="true" />
						</Button>
						<Button variant="ghost" size="icon-sm" className="size-7" onClick={() => setCurrentFrame(frameCount - 1)} title="Last frame (End)" aria-label="Last frame">
							<ChevronLast aria-hidden="true" />
						</Button>
						{canMark && (
							<>
								<Button variant="ghost" size="sm" className={cx('h-7 px-1.5 tabular-nums text-[11px]', inPoint != null && 'text-primary')} onClick={() => onMarkIn?.(clampedFrame)} title={inPoint != null ? `Mark in at this frame (I) · in is ${inPoint}, Shift+I jumps there` : 'Mark in at this frame (I)'} aria-label="Mark in">
									[I
								</Button>
								<Button variant="ghost" size="sm" className={cx('h-7 px-1.5 tabular-nums text-[11px]', outPoint != null && 'text-primary')} onClick={() => onMarkOut?.(clampedFrame)} title={outPoint != null ? `Mark out at this frame (O) · out is ${outPoint}, Shift+O jumps there` : 'Mark out at this frame (O)'} aria-label="Mark out">
									O]
								</Button>
								{hasMarks && (
									<Button variant="ghost" size="icon-sm" className="size-7 text-muted-foreground" onClick={() => onClearMarks?.()} title="Clear in/out (Alt+X)" aria-label="Clear in and out">
										<X aria-hidden="true" />
									</Button>
								)}
							</>
						)}
						<div className={styles['scrub-wrap']}>
							{progressPct >= 0 && <div className={styles['scrub-progress']} style={{ width: `${progressPct}%` }} />}
							{showRange && (
								<div
									className={styles['scrub-range']}
									style={{
										'--range-start': rangeStart,
										'--range-end': rangeEnd,
									} as CSSProperties}
									aria-hidden="true"
								/>
							)}
							<input
								ref={scrubInputRef}
								type="range"
								min={0}
								max={frameCount - 1}
								value={currentFrame}
								onChange={onFrameChange}
								className={styles['scrub-slider']}
								aria-label="Frame"
								aria-valuetext={formatScrubberValueText(currentFrame, frameCount)}
							/>
						</div>
						<span className={styles.counter} title="Current frame / last frame (frame numbers start at 0)">
							{counter.current}
							<span className={styles['counter-total']}> / {counter.total}</span>
						</span>
					</div>
				)}
				{mode === 'video' && frameCount > 1 && (
					<div className={styles.transport}>
						<span className={styles['bar-label']}>Preview video</span>
						<Select value={String(playbackFps)} onValueChange={(v) => changeFps(Number(v))}>
							<SelectTrigger size="sm" className="h-7 w-[86px] px-2 text-xs" aria-label="Playback FPS" title="Changing FPS re-encodes the preview">
								<SelectValue />
							</SelectTrigger>
							<SelectContent>
								{[8, 12, 24, 30].map((fps) => (
									<SelectItem key={fps} value={String(fps)}>{fps} fps</SelectItem>
								))}
							</SelectContent>
						</Select>
					</div>
				)}

				<div className={styles.tools}>
					<Select value={selectedPass} onValueChange={switchPass}>
						<SelectTrigger
							size="sm"
							className={cx('h-7 w-[118px] px-2 text-xs max-md:w-auto max-md:min-w-[96px]', mode === 'compare' && 'max-md:flex-1')}
							aria-label={mode === 'compare' ? 'Pass A' : 'Pass to view'}
							title={mode === 'compare' ? 'Pass A (left)' : 'Pass to view'}
						>
							{mode === 'compare' ? (
								<span className="flex min-w-0 items-center gap-1.5 *:data-[slot=select-value]:line-clamp-1">
									<span className={styles['bar-label']} aria-hidden="true">A</span>
									<SelectValue />
								</span>
							) : (
								<SelectValue />
							)}
						</SelectTrigger>
						<SelectContent>
							{availablePasses.map((pass) => (
								<SelectItem key={pass} value={pass}>{PASS_LABELS[pass] ?? pass}</SelectItem>
							))}
						</SelectContent>
					</Select>
					{mode === 'compare' && (
						<>
							<Button variant="ghost" size="icon-sm" className="size-7" onClick={swapComparePasses} title="Swap A and B" aria-label="Swap compared passes">
								<ArrowLeftRight aria-hidden="true" />
							</Button>
							<Select value={comparePass} onValueChange={setComparePass}>
								<SelectTrigger size="sm" className="h-7 w-[118px] px-2 text-xs max-md:w-auto max-md:min-w-[96px] max-md:flex-1" aria-label="Pass B" title="Pass B (right)">
									<span className="flex min-w-0 items-center gap-1.5 *:data-[slot=select-value]:line-clamp-1">
										<span className={styles['bar-label']} aria-hidden="true">B</span>
										<SelectValue />
									</span>
								</SelectTrigger>
								<SelectContent>
									{availablePasses.map((pass) => (
										<SelectItem key={pass} value={pass}>{PASS_LABELS[pass] ?? pass}</SelectItem>
									))}
								</SelectContent>
							</Select>
						</>
					)}
					{(frameCount > 1 || canCompare) && (
						<ToggleGroup
							type="single"
							className="w-auto"
							value={mode === 'video' ? '' : mode === 'compare' ? compareMode : 'single'}
							onValueChange={(v) => { if (v) selectLayout(v as 'single' | CompareMode); }}
							aria-label="Viewer layout"
						>
							<ToggleGroupItem value="single" className="px-2" title="Single view" aria-label="Single view"><Square className="size-3.5" aria-hidden="true" /></ToggleGroupItem>
							<span className="inline-flex" title={canCompare ? 'Wipe: drag to compare two passes (W)' : 'Compare needs a second pass: key the clip first'}>
								<ToggleGroupItem value="wipe" className="px-2" disabled={!canCompare} aria-label="Wipe compare"><SquareSplitHorizontal className="size-3.5" aria-hidden="true" /></ToggleGroupItem>
							</span>
							<span className="inline-flex" title={canCompare ? 'Side by side: compare two passes' : 'Compare needs a second pass: key the clip first'}>
								<ToggleGroupItem value="split" className="px-2" disabled={!canCompare} aria-label="Side by side compare"><Columns2 className="size-3.5" aria-hidden="true" /></ToggleGroupItem>
							</span>
						</ToggleGroup>
					)}
					{frameCount > 1 && (mode === 'frame' || mode === 'compare') && (
						<Button
							variant="ghost"
							size="icon-sm"
							className={cx('size-7', filmstripOpen === true && 'bg-primary text-primary-foreground hover:bg-primary/90 hover:text-primary-foreground')}
							aria-pressed={filmstripOpen === true}
							aria-expanded={filmstripOpen === true}
							aria-controls={filmstripOpen === true ? filmstripId : undefined}
							onClick={toggleFilmstrip}
							title={filmstripOpen === true ? 'Hide filmstrip' : 'Show filmstrip'}
							aria-label="Filmstrip"
						>
							<Film aria-hidden="true" />
						</Button>
					)}
					{frameCount > 1 && (
						<Button
							variant="ghost"
							size="icon-sm"
							className={cx('size-7', mode === 'video' && 'bg-primary text-primary-foreground hover:bg-primary/90 hover:text-primary-foreground')}
							aria-pressed={mode === 'video'}
							onClick={() => selectMode(mode === 'video' ? 'frame' : 'video')}
							title={mode === 'video' ? 'Back to frames' : 'Play an encoded preview video'}
							aria-label="Preview video"
						>
							<Clapperboard aria-hidden="true" />
						</Button>
					)}
					<DropdownMenu>
						<DropdownMenuTrigger asChild>
							<Button variant="ghost" size="sm" className="h-7 gap-1 px-2 tabular-nums text-[11px]" title="Zoom" aria-label="Zoom">
								{isZoomed ? `${Math.round(view.zoom * 100)}%` : 'Fit'}
								{(fullRes || fullResToggled) && <span className="text-primary">·HD</span>}
								<ChevronDown className="size-3 opacity-60" aria-hidden="true" />
							</Button>
						</DropdownMenuTrigger>
						<DropdownMenuContent align="end" side="top" className="w-48">
							<DropdownMenuLabel>Zoom</DropdownMenuLabel>
							<DropdownMenuRadioGroup
								value={zoomIs(1) ? '1' : zoomIs(2) ? '2' : zoomIs(4) ? '4' : ''}
								onValueChange={(v) => setView(v === '1' ? RESET_VIEW : (cur) => ({ ...cur, zoom: Number(v) }))}
							>
								<DropdownMenuRadioItem value="1">Fit <Kbd>1</Kbd></DropdownMenuRadioItem>
								<DropdownMenuRadioItem value="2">200% <Kbd>2</Kbd></DropdownMenuRadioItem>
								<DropdownMenuRadioItem value="4">400% <Kbd>4</Kbd></DropdownMenuRadioItem>
							</DropdownMenuRadioGroup>
							<DropdownMenuSeparator />
							<DropdownMenuCheckboxItem
								checked={fullRes || fullResToggled}
								onCheckedChange={(checked) => setFullResToggled(Boolean(checked))}
							>
								Full resolution <Kbd>F</Kbd>
							</DropdownMenuCheckboxItem>
						</DropdownMenuContent>
					</DropdownMenu>
					<DropdownMenu>
						<DropdownMenuTrigger asChild>
							<Button variant="ghost" size="icon-sm" className="size-7" title="View options" aria-label="View options">
								<SlidersHorizontal aria-hidden="true" />
							</Button>
						</DropdownMenuTrigger>
						<DropdownMenuContent align="end" side="top" className="w-56">
							<DropdownMenuLabel className="flex items-center">Background <Kbd>B</Kbd></DropdownMenuLabel>
							<DropdownMenuRadioGroup value={bgMode} onValueChange={(v) => setBgMode(v as BgMode)}>
								{BG_MODES.map((m) => (
									<DropdownMenuRadioItem key={m} value={m}>{BG_LABELS[m]}</DropdownMenuRadioItem>
								))}
							</DropdownMenuRadioGroup>
							<DropdownMenuSeparator />
							<DropdownMenuCheckboxItem checked={showHistogram} onCheckedChange={(c) => setShowHistogram(Boolean(c))}>
								RGB histogram <Kbd>H</Kbd>
							</DropdownMenuCheckboxItem>
							{frameCount > 1 && (
								<DropdownMenuCheckboxItem checked={onionSkin} onCheckedChange={(c) => setOnionSkin(Boolean(c))}>
									Onion skin <Kbd>N</Kbd>
								</DropdownMenuCheckboxItem>
							)}
							{downloadUrl && (
								<>
									<DropdownMenuSeparator />
									{retentionNotice && (
										<p
											className={cx(
												'px-2 pt-1 pb-1.5 text-xs leading-snug',
												retentionNotice.urgent
													? 'text-[var(--state-raw)]'
													: 'text-muted-foreground',
											)}
										>
											{retentionNotice.text}
										</p>
									)}
									<DropdownMenuItem asChild>
										<a href={downloadUrl}>
											<Download aria-hidden="true" />
											Download {passLabel} (ZIP)
										</a>
									</DropdownMenuItem>
								</>
							)}
						</DropdownMenuContent>
					</DropdownMenu>
				</div>
			</div>
			{(mode === 'frame' || mode === 'compare') && frameCount > 1 && viewerWidth > 0 && filmstripOpen === true && (
				<Filmstrip
					key={stripKey}
					id={filmstripId}
					clipName={clipName}
					passName={selectedPass}
					previewRev={previewRev}
					frameCount={frameCount}
					currentFrame={clampedFrame}
					completedFrames={completedFrames}
					inPoint={inPoint}
					outPoint={outPoint}
					viewerWidth={viewerWidth}
					ready={settledStripKey === stripKey || frameNotReady}
					onSeek={(frame) => {
						if (frame === currentFrame) return;
						const targetNotReady =
							completedFrames >= 0 && OUTPUT_PASSES.has(selectedPass) && frame >= completedFrames;
						setCurrentFrame(frame);
						setLoading(!targetNotReady);
						setError(false);
					}}
				/>
			)}
		</div>
	);
}
