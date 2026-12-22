'use client';

import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import type { ChangeEvent, CSSProperties, PointerEvent, SyntheticEvent } from 'react';
import { api, getFileTransferBase } from '@/lib/api';
import styles from './FrameViewer.module.css';

type Mode = 'frame' | 'video' | 'compare';
type CompareMode = 'split' | 'wipe';
type BgMode = 'checker' | 'black' | 'white' | 'green';

const OUTPUT_PASSES = new Set(['fg', 'matte', 'comp', 'processed']);

const PASS_LABELS: Record<string, string> = {
	input: 'Input',
	alpha: 'Alpha Hint',
	fg: 'FG',
	matte: 'Matte',
	comp: 'Comp',
	processed: 'Processed',
};

const BG_MODES: BgMode[] = ['checker', 'black', 'white', 'green'];
const BG_GLYPHS: Record<BgMode, string> = { checker: 'BG ▦', black: 'BG ■', white: 'BG □', green: 'BG ●' };
const RESET_VIEW = { zoom: 1, panX: 0, panY: 0 };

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
}

export default function FrameViewer({
	clipName,
	previewRev,
	frameCount = 0,
	availablePasses = ['input'],
	completedFrames = -1,
	onCurrentFrameChange,
	fill = false,
}: FrameViewerProps) {
	const [currentFrame, setCurrentFrame] = useState(0);
	useEffect(() => { onCurrentFrameChange?.(currentFrame); }, [currentFrame, onCurrentFrameChange]);
	const [frameAspectRatio, setFrameAspectRatio] = useState(16 / 9);
	const [viewportHeight, setViewportHeight] = useState(0);
	const [viewerWidth, setViewerWidth] = useState(0);
	const [zoomFullRes, setZoomFullRes] = useState(false);
	const [fullResToggled, setFullResToggled] = useState(false);
	const [loadedFullResUrls, setLoadedFullResUrls] = useState<Set<string>>(() => new Set());
	const [selectedPass, setSelectedPass] = useState('input');
	const [loading, setLoading] = useState(false);
	const [error, setError] = useState(false);
	const [mode, setMode] = useState<Mode>('frame');
	const [compareMode, setCompareMode] = useState<CompareMode>('split');
	const [comparePass, setComparePass] = useState('input');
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
	const mounted = useSyncExternalStore(subscribeNoop, () => true, () => false);

	// Non-rendered values: refs, not state (read only inside handlers/effects).
	const wipeDragging = useRef(false);
	const isPanning = useRef(false);
	const panStart = useRef({ x: 0, y: 0, originX: 0, originY: 0 });
	const histCanvasRef = useRef<HTMLCanvasElement>(null);
	const mainImgRef = useRef<HTMLImageElement>(null);
	const viewportRef = useRef<HTMLDivElement>(null);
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
			if (e.target instanceof HTMLInputElement || e.target instanceof HTMLSelectElement) return;
			const last = frameCount - 1;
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
				case 'w': e.preventDefault(); if (mode === 'compare') setCompareMode((m) => (m === 'wipe' ? 'split' : 'wipe')); break;
				case 'b': e.preventDefault(); setBgMode((m) => BG_MODES[(BG_MODES.indexOf(m) + 1) % BG_MODES.length]); break;
				case 'h': e.preventDefault(); setShowHistogram((h) => !h); break;
				case 'o': e.preventDefault(); setOnionSkin((o) => !o); break;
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
				const headers: Record<string, string> = {};
				const tk = localStorage.getItem('ck:auth_token');
				if (tk) headers['Authorization'] = `Bearer ${tk}`;
				const orgId = localStorage.getItem('ck:active_org');
				if (orgId) headers['X-Org-Id'] = orgId;
				const base = getFileTransferBase();
				const res = await fetch(
					`${base}/api/preview/${encodeURIComponent(clipName)}/${selectedPass}/video/progress?fps=${playbackFps}`,
					{ headers }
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
		completedFrames >= 0 && frameCount > 0 ? (completedFrames / frameCount) * 100 : -1;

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
						{compareNotReady ? (
							<div className={styles['not-ready-overlay']}><span className="mono">Not yet rendered</span></div>
						) : compareUrl ? (
							<>
								<img src={compareUrl} crossOrigin="use-credentials" alt={`Compare — ${comparePass}`} onLoad={onImgLoad} style={{ opacity: compareFullResLoaded ? 0 : undefined }} />
								{fullRes && fullResCompareUrl && <img src={fullResCompareUrl} crossOrigin="use-credentials" alt={`Compare — ${comparePass} full resolution`} onLoad={() => markFullResLoaded(fullResCompareUrl)} style={{ opacity: compareFullResLoaded ? 1 : 0, position: 'absolute', inset: 0 }} />}
							</>
						) : null}
						<span className={cx(styles['compare-label'], 'mono')}>{PASS_LABELS[comparePass] ?? comparePass}</span>
					</div>
					<div className={styles['compare-divider']} />
					<div className={styles['compare-side']}>
						{frameNotReady ? (
							<div className={styles['not-ready-overlay']}><span className="mono">Not yet rendered</span></div>
						) : imgUrl ? (
							<>
								<img src={imgUrl} crossOrigin="use-credentials" alt={`Frame ${currentFrame} — ${selectedPass}`} onLoad={onImgLoad} style={{ opacity: mainFullResLoaded ? 0 : undefined }} />
								{fullRes && fullResImgUrl && <img src={fullResImgUrl} crossOrigin="use-credentials" alt={`Frame ${currentFrame} — ${selectedPass} full resolution`} onLoad={() => markFullResLoaded(fullResImgUrl)} style={{ opacity: mainFullResLoaded ? 1 : 0, position: 'absolute', inset: 0 }} />}
							</>
						) : null}
						<span className={cx(styles['compare-label'], 'mono')}>{PASS_LABELS[selectedPass] ?? selectedPass}</span>
					</div>
				</>
			) : mode === 'compare' && compareMode === 'wipe' ? (
				<>
					{/* Wipe: B layer (full) */}
					<div className={cx(styles['wipe-layer'], styles['wipe-b'])}>
						{frameNotReady ? (
							<div className={styles['not-ready-overlay']}><span className="mono">Not yet rendered</span></div>
						) : imgUrl ? (
							<>
								<img src={imgUrl} crossOrigin="use-credentials" alt={`Frame ${currentFrame} — ${selectedPass}`} onLoad={onImgLoad} style={{ opacity: mainFullResLoaded ? 0 : undefined }} />
								{fullRes && fullResImgUrl && <img src={fullResImgUrl} crossOrigin="use-credentials" alt={`Frame ${currentFrame} — ${selectedPass} full resolution`} onLoad={() => markFullResLoaded(fullResImgUrl)} style={{ opacity: mainFullResLoaded ? 1 : 0, position: 'absolute', inset: 0 }} />}
							</>
						) : null}
					</div>
					{/* Wipe: A layer (clipped) */}
					<div className={cx(styles['wipe-layer'], styles['wipe-a'])} style={{ clipPath: `inset(0 ${100 - wipePos}% 0 0)` }}>
						{compareNotReady ? (
							<div className={styles['not-ready-overlay']}><span className="mono">Not yet rendered</span></div>
						) : compareUrl ? (
							<>
								<img src={compareUrl} crossOrigin="use-credentials" alt={`Compare — ${comparePass}`} onLoad={onImgLoad} style={{ opacity: compareFullResLoaded ? 0 : undefined }} />
								{fullRes && fullResCompareUrl && <img src={fullResCompareUrl} crossOrigin="use-credentials" alt={`Compare — ${comparePass} full resolution`} onLoad={() => markFullResLoaded(fullResCompareUrl)} style={{ opacity: compareFullResLoaded ? 1 : 0, position: 'absolute', inset: 0 }} />}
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
					<span className={cx(styles['compare-label'], 'mono', styles['wipe-label-a'])} style={{ left: '8px' }}>{PASS_LABELS[comparePass] ?? comparePass}</span>
					<span className={cx(styles['compare-label'], 'mono', styles['wipe-label-b'])} style={{ right: '8px' }}>{PASS_LABELS[selectedPass] ?? selectedPass}</span>
				</>
			) : mode === 'video' && (encodeStatus === 'encoding' || encodeStatus === 'stitching') ? (
				<div className={styles['encode-progress']}>
					<div className={cx(styles['encode-label'], 'mono')}>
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
						<span className={cx(styles['encode-pct'], 'mono')}>{Math.round((encodeCurrent / encodeTotal) * 100)}%</span>
					)}
				</div>
			) : mode === 'video' && videoUrl ? (
				<video src={videoUrl} crossOrigin="use-credentials" controls loop autoPlay className={styles['video-player']} onLoadedMetadata={onVideoMetadata} />
			) : frameNotReady ? (
				<div className={styles['not-ready-overlay']}>
					<span className="mono">Not yet rendered</span>
					<span className={cx(styles['not-ready-hint'], 'mono')}>Frame {currentFrame + 1} — processing up to {completedFrames}</span>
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
						onLoad={onImgLoad}
						onError={onImgError}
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
				<div className={styles.overlay}><span className="mono">Frame unavailable</span></div>
			)}
			{frameCount === 0 && !videoUrl && (
				<div className={styles.overlay}><span className="mono">No frames</span></div>
			)}
			{mode !== 'video' && frameCount > 0 && (
				<div className={cx(styles['frame-counter'], 'mono')}>{currentFrame + 1} / {frameCount}</div>
			)}
			{isZoomed && (
				<button type="button" className={cx(styles['zoom-badge'], 'mono')} onClick={resetZoom} title="Reset zoom (0)">
					{Math.round(view.zoom * 100)}%
				</button>
			)}
			{showHistogram && <canvas ref={histCanvasRef} className={styles['histogram-overlay']} />}
		</div>
	);

	return (
		<div className={cx(styles.viewer, fill && styles.fill)} data-tour="clip-viewer">
			{fill ? <div className={styles.stage}>{viewport}</div> : viewport}

			<div className={styles['viewer-controls']}>
				<div className={styles['controls-row']}>
					<div className={styles['pass-tabs']}>
						{availablePasses.map((pass) => (
							<button
								key={pass}
								type="button"
								className={cx(styles['pass-tab'], 'mono', selectedPass === pass && styles.active)}
								onClick={() => switchPass(pass)}
							>
								{PASS_LABELS[pass] ?? pass}
							</button>
						))}
					</div>

					<div className={styles['mode-actions']}>
						{frameCount > 1 && (
							<>
								<div className={styles['mode-toggle']}>
									<button type="button" className={cx(styles['mode-btn'], 'mono', mode === 'frame' && styles.active)} onClick={() => selectMode('frame')}>Frames</button>
									<button type="button" className={cx(styles['mode-btn'], 'mono', mode === 'video' && styles.active)} onClick={() => selectMode('video')}>Play</button>
									<button type="button" className={cx(styles['mode-btn'], 'mono', mode === 'compare' && styles.active)} onClick={() => selectMode('compare')}>A/B</button>
								</div>
								{mode === 'compare' && (
									<div className={styles['mode-toggle']}>
										<button type="button" className={cx(styles['mode-btn'], 'mono', compareMode === 'split' && styles.active)} onClick={() => setCompareMode('split')} title="Side by side">
											<svg width="14" height="10" viewBox="0 0 14 10" fill="none"><rect x="0.5" y="0.5" width="5.5" height="9" rx="0.5" stroke="currentColor" strokeWidth="1" /><rect x="8" y="0.5" width="5.5" height="9" rx="0.5" stroke="currentColor" strokeWidth="1" /></svg>
										</button>
										<button type="button" className={cx(styles['mode-btn'], 'mono', compareMode === 'wipe' && styles.active)} onClick={() => setCompareMode('wipe')} title="Wipe">
											<svg width="14" height="10" viewBox="0 0 14 10" fill="none"><rect x="0.5" y="0.5" width="13" height="9" rx="0.5" stroke="currentColor" strokeWidth="1" /><line x1="7" y1="0" x2="7" y2="10" stroke="currentColor" strokeWidth="1.5" /></svg>
										</button>
									</div>
								)}
							</>
						)}
						{downloadUrl && (
							<a href={downloadUrl} className={cx(styles['dl-btn'], 'mono')} title={`Download ${passLabel} as ZIP`}>
								<svg width="12" height="12" viewBox="0 0 14 14" fill="none">
									<path d="M7 2v7M3 9l4 3 4-3" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round" />
									<path d="M2 12h10" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" />
								</svg>
								{passLabel}
							</a>
						)}
						<div className={styles['mode-toggle']}>
							<button type="button" className={cx(styles['mode-btn'], 'mono', zoomIs(1) && styles.active)} onClick={() => setView(RESET_VIEW)} title="100% (1)">1x</button>
							<button type="button" className={cx(styles['mode-btn'], 'mono', zoomIs(2) && styles.active)} onClick={() => setView((v) => ({ ...v, zoom: 2 }))} title="200% (2)">2x</button>
							<button type="button" className={cx(styles['mode-btn'], 'mono', zoomIs(4) && styles.active)} onClick={() => setView((v) => ({ ...v, zoom: 4 }))} title="400% (4)">4x</button>
						</div>
						<button
							type="button"
							className={cx(styles['mode-btn'], styles['full-res-toggle'], 'mono', (fullRes || fullResToggled) && styles.active)}
							aria-pressed={fullRes || fullResToggled}
							onClick={() => setFullResToggled((enabled) => !enabled)}
							title="Full resolution (F)"
						>
							Full res
						</button>
						<button
							type="button"
							className={cx(styles['mode-btn'], 'mono', styles['bg-toggle'])}
							onClick={() => setBgMode((m) => BG_MODES[(BG_MODES.indexOf(m) + 1) % BG_MODES.length])}
							title={`Background (${bgMode}) (B)`}
						>
							{BG_GLYPHS[bgMode]}
						</button>
						<button
							type="button"
							className={cx(styles['mode-btn'], 'mono', styles['bg-toggle'], showHistogram && styles.active)}
							onClick={() => setShowHistogram((h) => !h)}
							title="Histogram (H)"
						>
							RGB
						</button>
						{frameCount > 1 && (
							<button
								type="button"
								className={cx(styles['mode-btn'], 'mono', styles['bg-toggle'], onionSkin && styles.active)}
								onClick={() => setOnionSkin((o) => !o)}
								title="Onion skin (O)"
							>
								ON
							</button>
						)}
					</div>
				</div>

				{(mode === 'frame' || mode === 'compare') && frameCount > 1 && (
					<div className={styles['scrub-row']}>
						<button type="button" className={styles.tbtn} onClick={() => setCurrentFrame(Math.max(0, currentFrame - 1))} title="Previous frame">
							<svg width="12" height="12" viewBox="0 0 12 12" fill="none"><path d="M4 6l4-3v6z" fill="currentColor" /></svg>
						</button>
						<div className={styles['scrub-wrap']}>
							{progressPct >= 0 && <div className={styles['scrub-progress']} style={{ width: `${progressPct}%` }} />}
							<input
								type="range"
								min={0}
								max={frameCount - 1}
								value={currentFrame}
								onChange={onFrameChange}
								className={styles['scrub-slider']}
							/>
						</div>
						<button type="button" className={styles.tbtn} onClick={() => setCurrentFrame(Math.min(frameCount - 1, currentFrame + 1))} title="Next frame">
							<svg width="12" height="12" viewBox="0 0 12 12" fill="none"><path d="M8 6l-4-3v6z" fill="currentColor" /></svg>
						</button>
					</div>
				)}

				{mode === 'compare' && (
					<div className={styles['compare-controls']}>
						<span className={cx(styles['compare-ctrl-label'], 'mono')}>COMPARE LEFT</span>
						<div className={styles['pass-tabs']}>
							{availablePasses.map((pass) => (
								<button
									key={pass}
									type="button"
									className={cx(styles['pass-tab'], 'mono', comparePass === pass && styles.active)}
									onClick={() => setComparePass(pass)}
								>
									{PASS_LABELS[pass] ?? pass}
								</button>
							))}
						</div>
					</div>
				)}

				{mode === 'video' && frameCount > 1 && (
					<div className={styles['fps-row']}>
						<span className={cx(styles['fps-label'], 'mono')}>FPS</span>
						<select
							value={playbackFps}
							onChange={(e) => changeFps(Number(e.target.value))}
							className={cx(styles['fps-select'], 'mono')}
						>
							<option value={8}>8</option>
							<option value={12}>12</option>
							<option value={24}>24</option>
							<option value={30}>30</option>
						</select>
						<span className={cx(styles['fps-hint'], 'mono')}>Change FPS to re-encode preview</span>
					</div>
				)}
			</div>
		</div>
	);
}
