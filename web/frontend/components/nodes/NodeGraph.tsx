'use client';

import { useEffect, useRef, useState } from 'react';
import * as THREE from 'three';
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
import type { Job } from '@/lib/api';
import type { NodeInfo } from '@/lib/stores/nodes';
import {
	CENTER_COLOR,
	CENTER_RADIUS,
	IDLE_ORBIT_DELAY_MS,
	PHASE_COLOR_FALLBACK,
	PHASE_COLOR_VAR,
	PHASE_LABEL,
	STATUS_COLOR_FALLBACK,
	STATUS_COLOR_VAR,
	buildGraphAriaLabel,
	computeOrbitLayouts,
	getNodeGpuCount,
	getNodePositionAtTime,
	getNodeStatus,
	getNodeStatusLabel,
	getNodeVramSummary,
	getPhaseAnimationState,
	getRingTilt,
	isLocalGpuNode,
	resolveNodePhase,
	type NodeOrbitLayout,
	type NodePhase,
	type NodeVisualStatus,
} from '@/lib/nodeGraph';
import styles from './NodeGraph.module.css';

export interface NodeGraphProps {
	nodes: NodeInfo[];
	runningJobs: Job[];
	localGpuCount?: number;
	selectedNodeId?: string | null;
	onSelectNode: (nodeId: string) => void;
	onWebGLUnavailable?: () => void;
}

interface TooltipData {
	kind: 'node' | 'center';
	nodeId?: string;
	name: string;
	status?: NodeVisualStatus;
	reputation: number | null;
	gpuCount: number;
	vramUsedGb: number;
	vramTotalGb: number;
	vramPct: number;
	phase: NodePhase;
	progressRatio: number | null;
	x: number;
	y: number;
	interactive?: boolean;
}

interface NodeVisual {
	nodeId: string;
	node: NodeInfo;
	status: NodeVisualStatus;
	phase: NodePhase;
	progressRatio: number | null;
	layout: NodeOrbitLayout;
	group: THREE.Group;
	sphere: THREE.Mesh;
	material: THREE.MeshStandardMaterial;
	halo: THREE.Sprite;
	haloMaterial: THREE.SpriteMaterial;
	gpuRing: THREE.Mesh | null;
	selectRing: THREE.Mesh;
	progressArc: THREE.Mesh;
	line: THREE.Line;
	lineMaterial: THREE.LineBasicMaterial;
	linePositions: Float32Array;
	particles: THREE.Points;
	particleMaterial: THREE.PointsMaterial;
	particlePositions: Float32Array;
	dirMarker: THREE.Mesh;
	dirMarkerMaterial: THREE.MeshBasicMaterial;
	currentColor: THREE.Color;
	phaseColor: THREE.Color;
	animation: ReturnType<typeof getPhaseAnimationState>;
}

const PARTICLE_COUNT = 6;

function readCssColor(varName: string, fallback: string): string {
	if (typeof window === 'undefined') return fallback;
	const value = getComputedStyle(document.documentElement).getPropertyValue(varName).trim();
	return value || fallback;
}

function createGlowTexture(): THREE.CanvasTexture {
	const size = 128;
	const canvas = document.createElement('canvas');
	canvas.width = size;
	canvas.height = size;
	const ctx = canvas.getContext('2d');
	if (ctx) {
		const half = size / 2;
		const grad = ctx.createRadialGradient(half, half, 0, half, half, half);
		grad.addColorStop(0, 'rgba(255, 255, 255, 1)');
		grad.addColorStop(0.28, 'rgba(255, 255, 255, 0.55)');
		grad.addColorStop(0.65, 'rgba(255, 255, 255, 0.14)');
		grad.addColorStop(1, 'rgba(255, 255, 255, 0)');
		ctx.fillStyle = grad;
		ctx.fillRect(0, 0, size, size);
	}
	const texture = new THREE.CanvasTexture(canvas);
	texture.colorSpace = THREE.SRGBColorSpace;
	return texture;
}

function createCenterLabelTexture(text: string): THREE.CanvasTexture {
	const width = 512;
	const height = 104;
	const canvas = document.createElement('canvas');
	canvas.width = width;
	canvas.height = height;
	const ctx = canvas.getContext('2d');
	if (ctx) {
		ctx.clearRect(0, 0, width, height);
		// Pill background
		const rx = 28;
		const ry = 20;
		const rw = width - 56;
		const rh = height - 40;
		const radius = rh / 2;
		ctx.beginPath();
		ctx.moveTo(rx + radius, ry);
		ctx.arcTo(rx + rw, ry, rx + rw, ry + rh, radius);
		ctx.arcTo(rx + rw, ry + rh, rx, ry + rh, radius);
		ctx.arcTo(rx, ry + rh, rx, ry, radius);
		ctx.arcTo(rx, ry, rx + rw, ry, radius);
		ctx.closePath();
		ctx.fillStyle = 'rgba(8, 12, 18, 0.78)';
		ctx.fill();
		ctx.lineWidth = 2;
		ctx.strokeStyle = 'rgba(0, 154, 218, 0.6)';
		ctx.stroke();

		ctx.font = '600 32px Outfit, -apple-system, BlinkMacSystemFont, sans-serif';
		ctx.fillStyle = '#f0efe8';
		ctx.textAlign = 'center';
		ctx.textBaseline = 'middle';
		ctx.fillText(text, width / 2, height / 2 + 1);
	}
	const texture = new THREE.CanvasTexture(canvas);
	texture.colorSpace = THREE.SRGBColorSpace;
	return texture;
}

function buildOrbitRingGeometry(radius: number, tiltX: number, tiltZ: number): THREE.BufferGeometry {
	const segments = 96;
	const points: THREE.Vector3[] = [];
	const cosX = Math.cos(tiltX);
	const sinX = Math.sin(tiltX);
	const cosZ = Math.cos(tiltZ);
	const sinZ = Math.sin(tiltZ);
	for (let i = 0; i < segments; i++) {
		const theta = (i / segments) * Math.PI * 2;
		const x0 = Math.cos(theta) * radius;
		const z0 = Math.sin(theta) * radius;
		const y1 = -z0 * sinX;
		const z1 = z0 * cosX;
		const x2 = x0 * cosZ - y1 * sinZ;
		const y2 = x0 * sinZ + y1 * cosZ;
		points.push(new THREE.Vector3(x2, y2, z1));
	}
	return new THREE.BufferGeometry().setFromPoints(points);
}

function detectWebGLAvailable(): boolean {
	try {
		const canvas = document.createElement('canvas');
		const gl = canvas.getContext('webgl2') || canvas.getContext('webgl') || canvas.getContext('experimental-webgl');
		return Boolean(gl);
	} catch {
		return false;
	}
}

export default function NodeGraph({
	nodes,
	runningJobs,
	localGpuCount = 0,
	selectedNodeId = null,
	onSelectNode,
	onWebGLUnavailable,
}: NodeGraphProps) {
	const containerRef = useRef<HTMLDivElement | null>(null);
	const canvasHostRef = useRef<HTMLDivElement | null>(null);
	const [tooltip, setTooltip] = useState<TooltipData | null>(null);
	const [reducedMotion, setReducedMotion] = useState(false);

	const nodesRef = useRef(nodes);
	const runningJobsRef = useRef(runningJobs);
	const localGpuCountRef = useRef(localGpuCount);
	const selectedNodeIdRef = useRef(selectedNodeId);
	const reducedMotionRef = useRef(reducedMotion);
	const onSelectNodeRef = useRef(onSelectNode);
	const onWebGLUnavailableRef = useRef(onWebGLUnavailable);
	const syncSceneRef = useRef<(() => void) | null>(null);

	useEffect(() => {
		onSelectNodeRef.current = onSelectNode;
		onWebGLUnavailableRef.current = onWebGLUnavailable;
	}, [onSelectNode, onWebGLUnavailable]);

	useEffect(() => {
		const mq = window.matchMedia('(prefers-reduced-motion: reduce)');
		setReducedMotion(mq.matches);
		const onChange = (ev: MediaQueryListEvent) => setReducedMotion(ev.matches);
		mq.addEventListener('change', onChange);
		return () => mq.removeEventListener('change', onChange);
	}, []);

	useEffect(() => {
		nodesRef.current = nodes;
		runningJobsRef.current = runningJobs;
		localGpuCountRef.current = localGpuCount;
		selectedNodeIdRef.current = selectedNodeId;
		reducedMotionRef.current = reducedMotion;
		syncSceneRef.current?.();
	}, [nodes, runningJobs, localGpuCount, selectedNodeId, reducedMotion]);

	useEffect(() => {
		const container = containerRef.current;
		const host = canvasHostRef.current;
		if (!container || !host) return;

		if (!detectWebGLAvailable()) {
			onWebGLUnavailableRef.current?.();
			return;
		}

		let renderer: THREE.WebGLRenderer;
		try {
			renderer = new THREE.WebGLRenderer({
				antialias: true,
				alpha: true,
				powerPreference: 'high-performance',
			});
		} catch {
			onWebGLUnavailableRef.current?.();
			return;
		}

		const width = Math.max(container.clientWidth, 1);
		const height = Math.max(container.clientHeight, 1);
		renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
		renderer.setSize(width, height, false);
		renderer.toneMapping = THREE.ACESFilmicToneMapping;
		renderer.toneMappingExposure = 1.08;
		host.appendChild(renderer.domElement);

		const canvas = renderer.domElement;
		canvas.setAttribute('role', 'img');
		canvas.setAttribute('aria-label', buildGraphAriaLabel(nodesRef.current));

		const scene = new THREE.Scene();

		const aspect = width / height;
		const isPortrait = aspect < 1.1;
		const camera = new THREE.PerspectiveCamera(44, aspect, 0.2, 160);
		camera.position.set(0, isPortrait ? 12.2 : 9.4, isPortrait ? 27.5 : 17.2);

		const controls = new OrbitControls(camera, canvas);
		controls.enableDamping = true;
		controls.dampingFactor = 0.06;
		controls.enablePan = false;
		controls.minDistance = 5.5;
		controls.maxDistance = 32;
		controls.target.set(0, isPortrait ? -1.4 : -0.25, 0);

		// Lighting
		const ambientLight = new THREE.AmbientLight('#b8d4e8', 0.85);
		scene.add(ambientLight);
		const keyLight = new THREE.DirectionalLight('#ffffff', 1.25);
		keyLight.position.set(10, 14, 12);
		scene.add(keyLight);
		const rimLight = new THREE.DirectionalLight('#009ADA', 0.85);
		rimLight.position.set(-10, -4, -12);
		scene.add(rimLight);
		const coreLight = new THREE.PointLight('#009ADA', 14, 24, 1.5);
		coreLight.position.set(0, 0, 0);
		scene.add(coreLight);

		// Shared textures & geometries (disposed cleanly on unmount)
		const glowTexture = createGlowTexture();
		const labelTexture = createCenterLabelTexture('CorridorKey Cloud');
		const unitSphereGeo = new THREE.SphereGeometry(1, 32, 24);
		const multiGpuRingGeo = new THREE.RingGeometry(1.28, 1.42, 48);
		const selectRingGeo = new THREE.RingGeometry(1.52, 1.68, 48);
		const coneGeo = new THREE.ConeGeometry(0.16, 0.42, 10);
		coneGeo.rotateX(Math.PI / 2);

		// Subtle background starfield
		const starCount = 220;
		const starPositions = new Float32Array(starCount * 3);
		for (let i = 0; i < starCount; i++) {
			const r = 24 + Math.random() * 34;
			const theta = Math.random() * Math.PI * 2;
			const phi = Math.acos(2 * Math.random() - 1);
			starPositions[i * 3] = r * Math.sin(phi) * Math.cos(theta);
			starPositions[i * 3 + 1] = r * Math.cos(phi);
			starPositions[i * 3 + 2] = r * Math.sin(phi) * Math.sin(theta);
		}
		const starGeo = new THREE.BufferGeometry();
		starGeo.setAttribute('position', new THREE.BufferAttribute(starPositions, 3));
		const starMat = new THREE.PointsMaterial({
			color: '#9ad6f2',
			size: 0.14,
			transparent: true,
			opacity: 0.32,
			depthWrite: false,
		});
		const stars = new THREE.Points(starGeo, starMat);
		scene.add(stars);

		// Centre "CorridorKey Cloud" node
		const centerColorCss = readCssColor('--secondary', CENTER_COLOR);
		const centerColor = new THREE.Color(centerColorCss);
		const centerGroup = new THREE.Group();
		scene.add(centerGroup);

		const centerMat = new THREE.MeshStandardMaterial({
			color: centerColor,
			emissive: centerColor,
			emissiveIntensity: 0.55,
			roughness: 0.25,
			metalness: 0.35,
		});
		const centerSphere = new THREE.Mesh(unitSphereGeo, centerMat);
		centerSphere.scale.setScalar(CENTER_RADIUS);
		centerSphere.userData = { kind: 'center' };
		centerGroup.add(centerSphere);

		const centerHaloMat = new THREE.SpriteMaterial({
			map: glowTexture,
			color: centerColor,
			transparent: true,
			opacity: 0.55,
			blending: THREE.AdditiveBlending,
			depthWrite: false,
		});
		const centerHalo = new THREE.Sprite(centerHaloMat);
		centerHalo.scale.setScalar(CENTER_RADIUS * 4.4);
		centerGroup.add(centerHalo);

		// Subtle inner ring representing local server GPU capacity inside the hub
		const localRingGeo = new THREE.TorusGeometry(CENTER_RADIUS + 0.36, 0.025, 10, 72);
		const localRingMat = new THREE.MeshBasicMaterial({
			color: centerColor,
			transparent: true,
			opacity: 0.45,
		});
		const localRing = new THREE.Mesh(localRingGeo, localRingMat);
		localRing.rotation.x = Math.PI * 0.42;
		localRing.visible = localGpuCountRef.current > 0;
		centerGroup.add(localRing);

		const labelMat = new THREE.SpriteMaterial({
			map: labelTexture,
			transparent: true,
			depthWrite: false,
		});
		const labelSprite = new THREE.Sprite(labelMat);
		labelSprite.scale.set(4.5, 0.92, 1);
		labelSprite.position.set(0, CENTER_RADIUS + 1.08, 0);
		centerGroup.add(labelSprite);

		// Dynamic ring lines and node visuals
		const ringsGroup = new THREE.Group();
		scene.add(ringsGroup);
		const nodesGroup = new THREE.Group();
		scene.add(nodesGroup);
		const linksGroup = new THREE.Group();
		scene.add(linksGroup);

		const ringObjects = new Map<number, { line: THREE.LineLoop; geo: THREE.BufferGeometry; mat: THREE.LineBasicMaterial }>();
		const visuals = new Map<string, NodeVisual>();
		const clickableMeshes: THREE.Object3D[] = [centerSphere];

		function disposeVisual(v: NodeVisual) {
			nodesGroup.remove(v.group);
			linksGroup.remove(v.line);
			linksGroup.remove(v.particles);
			linksGroup.remove(v.dirMarker);
			v.material.dispose();
			v.haloMaterial.dispose();
			if (v.gpuRing) (v.gpuRing.material as THREE.Material).dispose();
			(v.selectRing.material as THREE.Material).dispose();
			v.progressArc.geometry.dispose();
			(v.progressArc.material as THREE.Material).dispose();
			v.line.geometry.dispose();
			v.lineMaterial.dispose();
			v.particles.geometry.dispose();
			v.particleMaterial.dispose();
			v.dirMarkerMaterial.dispose();
		}

		function rebuildRings(layouts: Map<string, NodeOrbitLayout>) {
			const needed = new Map<number, number>();
			for (const layout of layouts.values()) {
				const existing = needed.get(layout.ringIndex);
				if (existing === undefined) needed.set(layout.ringIndex, layout.ringRadius);
			}
			// Always show at least the first ring so an empty fleet still reads as a hub
			if (needed.size === 0) {
				needed.set(0, 5.2);
			}
			for (const [idx, obj] of ringObjects.entries()) {
				if (!needed.has(idx)) {
					ringsGroup.remove(obj.line);
					obj.geo.dispose();
					obj.mat.dispose();
					ringObjects.delete(idx);
				}
			}
			for (const [idx, radius] of needed.entries()) {
				if (!ringObjects.has(idx)) {
					const { tiltX, tiltZ } = getRingTilt(idx);
					const geo = buildOrbitRingGeometry(radius, tiltX, tiltZ);
					const mat = new THREE.LineBasicMaterial({
						color: '#009ADA',
						transparent: true,
						opacity: Math.max(0.11, 0.28 - idx * 0.04),
					});
					const line = new THREE.LineLoop(geo, mat);
					ringsGroup.add(line);
					ringObjects.set(idx, { line, geo, mat });
				}
			}

			// Adjust max zoom distance gracefully for larger multi-ring fleets
			const maxRing = Math.max(0, ...needed.keys());
			controls.maxDistance = Math.max(32, 18 + maxRing * 7);
		}

		function getStatusColor(status: NodeVisualStatus): THREE.Color {
			return new THREE.Color(readCssColor(STATUS_COLOR_VAR[status], STATUS_COLOR_FALLBACK[status]));
		}

		function getPhaseColor(phase: NodePhase, fallbackStatusColor: THREE.Color): THREE.Color {
			if (!phase) return fallbackStatusColor.clone();
			return new THREE.Color(readCssColor(PHASE_COLOR_VAR[phase], PHASE_COLOR_FALLBACK[phase]));
		}

		function syncScene() {
			const rawNodes = nodesRef.current.filter((n) => !isLocalGpuNode(n));
			const jobs = runningJobsRef.current;
			const reduced = reducedMotionRef.current;
			const selId = selectedNodeIdRef.current;

			canvas.setAttribute('aria-label', buildGraphAriaLabel(rawNodes));
			localRing.visible = localGpuCountRef.current > 0;

			const layouts = computeOrbitLayouts(rawNodes);
			rebuildRings(layouts);

			const activeIds = new Set(rawNodes.map((n) => n.node_id));
			for (const [id, vis] of visuals.entries()) {
				if (!activeIds.has(id)) {
					disposeVisual(vis);
					visuals.delete(id);
				}
			}

			clickableMeshes.length = 0;
			clickableMeshes.push(centerSphere);

			for (const node of rawNodes) {
				const layout = layouts.get(node.node_id);
				if (!layout) continue;

				const status = getNodeStatus(node);
				const progress = resolveNodePhase(node, jobs);
				const animation = getPhaseAnimationState(status, progress, reduced);
				const color = getStatusColor(status);
				const phaseColor = getPhaseColor(progress.phase, color);
				const gpuCount = getNodeGpuCount(node);

				let vis = visuals.get(node.node_id);
				if (!vis) {
					const group = new THREE.Group();
					const material = new THREE.MeshStandardMaterial({
						color: color.clone(),
						emissive: color.clone(),
						emissiveIntensity: 0.35,
						roughness: 0.32,
						metalness: 0.25,
						transparent: true,
						opacity: 1,
					});
					const sphere = new THREE.Mesh(unitSphereGeo, material);
					sphere.userData = { kind: 'node', nodeId: node.node_id };
					group.add(sphere);

					const haloMaterial = new THREE.SpriteMaterial({
						map: glowTexture,
						color: color.clone(),
						transparent: true,
						opacity: 0.45,
						blending: THREE.AdditiveBlending,
						depthWrite: false,
					});
					const halo = new THREE.Sprite(haloMaterial);
					group.add(halo);

					let gpuRing: THREE.Mesh | null = null;
					if (gpuCount > 1) {
						const ringMat = new THREE.MeshBasicMaterial({
							color: color.clone(),
							transparent: true,
							opacity: 0.42,
							side: THREE.DoubleSide,
						});
						gpuRing = new THREE.Mesh(multiGpuRingGeo, ringMat);
						gpuRing.rotation.x = Math.PI / 2;
						group.add(gpuRing);
					}

					const selectMat = new THREE.MeshBasicMaterial({
						color: '#fff203',
						transparent: true,
						opacity: 0.85,
						side: THREE.DoubleSide,
					});
					const selectRing = new THREE.Mesh(selectRingGeo, selectMat);
					selectRing.visible = false;
					group.add(selectRing);

					const arcGeo = new THREE.RingGeometry(1.18, 1.32, 32, 1, Math.PI / 2, 0.01);
					const arcMat = new THREE.MeshBasicMaterial({
						color: phaseColor.clone(),
						transparent: true,
						opacity: 0.9,
						side: THREE.DoubleSide,
					});
					const progressArc = new THREE.Mesh(arcGeo, arcMat);
					progressArc.visible = false;
					group.add(progressArc);

					nodesGroup.add(group);

					const linePositions = new Float32Array(6);
					const lineGeo = new THREE.BufferGeometry();
					lineGeo.setAttribute('position', new THREE.BufferAttribute(linePositions, 3));
					const lineMaterial = new THREE.LineBasicMaterial({
						color: phaseColor.clone(),
						transparent: true,
						opacity: 0.48,
					});
					const line = new THREE.Line(lineGeo, lineMaterial);
					line.visible = false;
					linksGroup.add(line);

					const particlePositions = new Float32Array(PARTICLE_COUNT * 3);
					const particleGeo = new THREE.BufferGeometry();
					particleGeo.setAttribute('position', new THREE.BufferAttribute(particlePositions, 3));
					const particleMaterial = new THREE.PointsMaterial({
						map: glowTexture,
						color: phaseColor.clone(),
						size: 0.58,
						transparent: true,
						opacity: 0.98,
						blending: THREE.AdditiveBlending,
						depthWrite: false,
					});
					const particles = new THREE.Points(particleGeo, particleMaterial);
					particles.visible = false;
					linksGroup.add(particles);

					const dirMarkerMaterial = new THREE.MeshBasicMaterial({
						color: phaseColor.clone(),
						transparent: true,
						opacity: 0.9,
					});
					const dirMarker = new THREE.Mesh(coneGeo, dirMarkerMaterial);
					dirMarker.visible = false;
					linksGroup.add(dirMarker);

					vis = {
						nodeId: node.node_id,
						node,
						status,
						phase: progress.phase,
						progressRatio: animation.progressRatio,
						layout,
						group,
						sphere,
						material,
						halo,
						haloMaterial,
						gpuRing,
						selectRing,
						progressArc,
						line,
						lineMaterial,
						linePositions,
						particles,
						particleMaterial,
						particlePositions,
						dirMarker,
						dirMarkerMaterial,
						currentColor: color,
						phaseColor,
						animation,
					};
					visuals.set(node.node_id, vis);
				} else {
					vis.node = node;
					vis.status = status;
					vis.phase = progress.phase;
					vis.progressRatio = animation.progressRatio;
					vis.layout = layout;
					vis.currentColor = color;
					vis.phaseColor = phaseColor;
					vis.animation = animation;
				}

				// Apply visual properties
				vis.sphere.scale.setScalar(layout.radius);
				vis.material.color.copy(color);
				vis.material.emissive.copy(color);
				vis.material.opacity = animation.dimFactor;
				vis.material.emissiveIntensity = status === 'offline' ? 0.08 : status === 'paused' ? 0.16 : 0.35;

				vis.haloMaterial.color.copy(color);
				vis.haloMaterial.opacity = status === 'offline' ? 0.08 : status === 'paused' ? 0.18 : 0.42;
				vis.halo.scale.setScalar(layout.radius * 3.4);

				if (vis.gpuRing) {
					vis.gpuRing.scale.setScalar(layout.radius);
					(vis.gpuRing.material as THREE.MeshBasicMaterial).color.copy(color);
				}

				vis.selectRing.scale.setScalar(layout.radius);
				vis.selectRing.visible = selId === node.node_id;

				// Progress arc around node when determinate progress is known
				if (animation.progressRatio !== null && animation.lineActive) {
					const arcAngle = Math.max(0.08, animation.progressRatio * Math.PI * 2);
					vis.progressArc.geometry.dispose();
					vis.progressArc.geometry = new THREE.RingGeometry(1.18, 1.32, 32, 1, Math.PI / 2, -arcAngle);
					vis.progressArc.scale.setScalar(layout.radius);
					(vis.progressArc.material as THREE.MeshBasicMaterial).color.copy(phaseColor);
					vis.progressArc.visible = true;
				} else {
					vis.progressArc.visible = false;
				}

				vis.line.visible = animation.lineActive;
				vis.lineMaterial.color.copy(phaseColor);
				vis.lineMaterial.opacity = animation.flowDirection === 'none' ? 0.65 : 0.54;

				vis.particles.visible = animation.lineActive && animation.flowDirection !== 'none' && !reduced;
				vis.particleMaterial.color.copy(phaseColor);

				vis.dirMarker.visible = animation.lineActive && animation.flowDirection !== 'none' && reduced;
				vis.dirMarkerMaterial.color.copy(phaseColor);

				clickableMeshes.push(vis.sphere);
			}
		}

		syncSceneRef.current = syncScene;
		syncScene();

		// Interaction & hover tracking
		const raycaster = new THREE.Raycaster();
		const pointer = new THREE.Vector2(-10, -10);
		let hoveredId: string | null = null;
		let hoveredCenter = false;
		let lastPointerX = 0;
		let lastPointerY = 0;
		let pointerDownX = 0;
		let pointerDownY = 0;
		let lastInteractionMs = Date.now();
		let isVisible = true;
		let isTabVisible = !document.hidden;
		let contextLost = false;
		let rafId = 0;

		function markInteraction() {
			lastInteractionMs = Date.now();
		}

		function buildTooltipForVisual(vis: NodeVisual, x: number, y: number, interactive: boolean): TooltipData {
			const vram = getNodeVramSummary(vis.node);
			const rect = container!.getBoundingClientRect();
			const clampedX = Math.min(Math.max(12, x + 16), Math.max(12, rect.width - 256));
			const clampedY = Math.min(Math.max(12, y - 12), Math.max(12, rect.height - 175));
			return {
				kind: 'node',
				nodeId: vis.nodeId,
				name: vis.node.name,
				status: vis.status,
				reputation: vis.node.reputation?.score ?? null,
				gpuCount: getNodeGpuCount(vis.node),
				vramUsedGb: vram.usedGb,
				vramTotalGb: vram.totalGb,
				vramPct: vram.usedPct,
				phase: vis.phase,
				progressRatio: vis.progressRatio,
				x: clampedX,
				y: clampedY,
				interactive,
			};
		}

		function pickAtClientPos(clientX: number, clientY: number): { kind: 'node'; vis: NodeVisual } | { kind: 'center' } | null {
			const rect = canvas.getBoundingClientRect();
			if (rect.width === 0 || rect.height === 0) return null;
			pointer.x = ((clientX - rect.left) / rect.width) * 2 - 1;
			pointer.y = -((clientY - rect.top) / rect.height) * 2 + 1;
			raycaster.setFromCamera(pointer, camera);
			const hits = raycaster.intersectObjects(clickableMeshes, false);
			if (hits.length === 0) return null;
			const data = hits[0].object.userData as { kind?: string; nodeId?: string };
			if (data.kind === 'center') return { kind: 'center' };
			if (data.kind === 'node' && data.nodeId) {
				const vis = visuals.get(data.nodeId);
				if (vis) return { kind: 'node', vis };
			}
			return null;
		}

		function onPointerMove(ev: PointerEvent) {
			if (ev.pointerType === 'touch') return;
			const rect = canvas.getBoundingClientRect();
			lastPointerX = ev.clientX - rect.left;
			lastPointerY = ev.clientY - rect.top;
			const hit = pickAtClientPos(ev.clientX, ev.clientY);
			if (hit?.kind === 'node') {
				hoveredId = hit.vis.nodeId;
				hoveredCenter = false;
				canvas.style.cursor = 'pointer';
				setTooltip(buildTooltipForVisual(hit.vis, lastPointerX, lastPointerY, false));
			} else if (hit?.kind === 'center') {
				hoveredId = null;
				hoveredCenter = true;
				canvas.style.cursor = 'default';
				const clampedX = Math.min(Math.max(12, lastPointerX + 16), Math.max(12, rect.width - 240));
				const clampedY = Math.min(Math.max(12, lastPointerY - 12), Math.max(12, rect.height - 130));
				setTooltip({
					kind: 'center',
					name: 'CorridorKey Cloud',
					reputation: null,
					gpuCount: localGpuCountRef.current,
					vramUsedGb: 0,
					vramTotalGb: 0,
					vramPct: 0,
					phase: null,
					progressRatio: null,
					x: clampedX,
					y: clampedY,
				});
			} else {
				if (hoveredId !== null || hoveredCenter) {
					hoveredId = null;
					hoveredCenter = false;
					canvas.style.cursor = 'grab';
					setTooltip(null);
				}
			}
		}

		function onPointerDown(ev: PointerEvent) {
			markInteraction();
			pointerDownX = ev.clientX;
			pointerDownY = ev.clientY;
		}

		function onPointerUp(ev: PointerEvent) {
			markInteraction();
			const dx = ev.clientX - pointerDownX;
			const dy = ev.clientY - pointerDownY;
			if (Math.hypot(dx, dy) > 6) return; // Drag, not tap/click

			const rect = canvas.getBoundingClientRect();
			const hit = pickAtClientPos(ev.clientX, ev.clientY);
			if (ev.pointerType === 'touch') {
				if (hit?.kind === 'node') {
					hoveredId = hit.vis.nodeId;
					setTooltip(buildTooltipForVisual(hit.vis, ev.clientX - rect.left, ev.clientY - rect.top, true));
				} else {
					hoveredId = null;
					setTooltip(null);
				}
				return;
			}
			if (hit?.kind === 'node') {
				onSelectNodeRef.current(hit.vis.nodeId);
			}
		}

		function onPointerLeave() {
			hoveredId = null;
			hoveredCenter = false;
			setTooltip(null);
		}

		function onWheel() {
			markInteraction();
		}

		function onKeyDown() {
			markInteraction();
		}

		function onContextLost(ev: Event) {
			ev.preventDefault();
			contextLost = true;
			onWebGLUnavailableRef.current?.();
		}

		function onVisibilityChange() {
			isTabVisible = !document.hidden;
		}

		canvas.addEventListener('pointermove', onPointerMove);
		canvas.addEventListener('pointerdown', onPointerDown);
		canvas.addEventListener('pointerup', onPointerUp);
		canvas.addEventListener('pointerleave', onPointerLeave);
		canvas.addEventListener('wheel', onWheel, { passive: true });
		canvas.addEventListener('keydown', onKeyDown);
		canvas.addEventListener('webglcontextlost', onContextLost);
		document.addEventListener('visibilitychange', onVisibilityChange);
		controls.addEventListener('start', markInteraction);

		const resizeObserver = new ResizeObserver((entries) => {
			for (const entry of entries) {
				const w = Math.max(Math.round(entry.contentRect.width), 1);
				const h = Math.max(Math.round(entry.contentRect.height), 1);
				camera.aspect = w / h;
				camera.updateProjectionMatrix();
				renderer.setSize(w, h, false);
			}
		});
		resizeObserver.observe(container);

		const intersectionObserver = new IntersectionObserver(
			(entries) => {
				isVisible = entries.some((entry) => entry.isIntersecting);
			},
			{ threshold: 0.01 },
		);
		intersectionObserver.observe(container);

		// Render loop
		let elapsedSec = 0;
		let lastFrameMs = performance.now();
		const tmpTarget = new THREE.Vector3();
		const tmpMid = new THREE.Vector3();
		const upDir = new THREE.Vector3(0, 1, 0);
		const tmpQuat = new THREE.Quaternion();

		function renderFrame(nowMs: number) {
			rafId = requestAnimationFrame(renderFrame);
			if (contextLost || !isVisible || !isTabVisible) {
				lastFrameMs = nowMs;
				return;
			}

			const dt = Math.min(0.05, Math.max(0, (nowMs - lastFrameMs) / 1000));
			lastFrameMs = nowMs;
			const reduced = reducedMotionRef.current;

			if (!reduced) {
				elapsedSec += dt;
			}

			// Slow camera auto-orbit when idle for IDLE_ORBIT_DELAY_MS
			const idleForMs = Date.now() - lastInteractionMs;
			controls.autoRotate = !reduced && idleForMs >= IDLE_ORBIT_DELAY_MS;
			controls.autoRotateSpeed = 0.45;
			controls.update();

			// Gentle center glow pulse
			const centerPulse = reduced ? 0.55 : 0.52 + Math.sin(elapsedSec * 1.4) * 0.1;
			centerMat.emissiveIntensity = centerPulse;
			centerHaloMat.opacity = reduced ? 0.5 : 0.48 + Math.sin(elapsedSec * 1.4) * 0.1;
			if (!reduced) {
				localRing.rotation.z += dt * 0.22;
				stars.rotation.y += dt * 0.01;
			}

			// Update orbiting nodes and active transfer lines/particles
			for (const vis of visuals.values()) {
				const speedMult = vis.status === 'offline' ? 0.35 : 1;
				const [x, y, z] = getNodePositionAtTime(vis.layout, elapsedSec, reduced, speedMult);
				vis.group.position.set(x, y, z);

				// Keep billboarded selection ring and progress arc facing camera
				tmpQuat.copy(camera.quaternion);
				vis.selectRing.quaternion.copy(tmpQuat);
				vis.progressArc.quaternion.copy(tmpQuat);
				if (vis.gpuRing && !reduced) {
					vis.gpuRing.rotation.z += dt * 0.35;
				}

				const isHovered = hoveredId === vis.nodeId;
				const hoverScale = isHovered ? 1.24 : 1;
				vis.sphere.scale.setScalar(vis.layout.radius * hoverScale);

				// Pulse busy/processing nodes in their status color
				if (vis.animation.pulse) {
					const wave = 0.5 + 0.5 * Math.sin(elapsedSec * vis.animation.pulseSpeed + vis.layout.bobPhase);
					vis.material.emissiveIntensity = 0.32 + wave * vis.animation.pulseStrength * 1.15;
					vis.haloMaterial.opacity = 0.34 + wave * vis.animation.pulseStrength * 0.52;
					vis.halo.scale.setScalar(vis.layout.radius * (3.2 + wave * vis.animation.pulseStrength * 1.1));
				} else {
					const baseGlow = vis.status === 'offline' ? 0.08 : vis.status === 'paused' ? 0.16 : 0.32;
					vis.material.emissiveIntensity = isHovered ? baseGlow + 0.35 : baseGlow;
					vis.haloMaterial.opacity = isHovered
						? 0.72
						: vis.status === 'offline'
							? 0.08
							: vis.status === 'paused'
								? 0.18
								: 0.38;
					vis.halo.scale.setScalar(vis.layout.radius * (isHovered ? 4.0 : 3.2));
				}

				// Update transfer line between center and orbiting node
				if (vis.animation.lineActive) {
					vis.linePositions[0] = 0;
					vis.linePositions[1] = 0;
					vis.linePositions[2] = 0;
					vis.linePositions[3] = x;
					vis.linePositions[4] = y;
					vis.linePositions[5] = z;
					vis.line.geometry.attributes.position.needsUpdate = true;

					// Flowing particles along center ↔ node
					if (vis.animation.flowDirection !== 'none' && !reduced) {
						const dir = vis.animation.flowDirection === 'out' ? 1 : -1;
						for (let p = 0; p < PARTICLE_COUNT; p++) {
							const rawT = (p / PARTICLE_COUNT + elapsedSec * vis.animation.flowSpeed * dir) % 1;
							const t = rawT < 0 ? rawT + 1 : rawT;
							// Keep particles outside the center core surface
							const mapped = 0.24 + t * 0.72;
							vis.particlePositions[p * 3] = x * mapped;
							vis.particlePositions[p * 3 + 1] = y * mapped;
							vis.particlePositions[p * 3 + 2] = z * mapped;
						}
						vis.particles.geometry.attributes.position.needsUpdate = true;
					} else if (vis.animation.flowDirection !== 'none' && reduced) {
						// Static directional cone marker under reduced motion
						tmpTarget.set(x, y, z);
						tmpMid.copy(tmpTarget).multiplyScalar(0.56);
						vis.dirMarker.position.copy(tmpMid);
						if (vis.animation.flowDirection === 'out') {
							vis.dirMarker.lookAt(tmpTarget);
						} else {
							vis.dirMarker.lookAt(0, 0, 0);
						}
						void upDir;
					}
				}
			}

			renderer.render(scene, camera);
		}

		rafId = requestAnimationFrame(renderFrame);

		return () => {
			cancelAnimationFrame(rafId);
			syncSceneRef.current = null;
			resizeObserver.disconnect();
			intersectionObserver.disconnect();
			canvas.removeEventListener('pointermove', onPointerMove);
			canvas.removeEventListener('pointerdown', onPointerDown);
			canvas.removeEventListener('pointerup', onPointerUp);
			canvas.removeEventListener('pointerleave', onPointerLeave);
			canvas.removeEventListener('wheel', onWheel);
			canvas.removeEventListener('keydown', onKeyDown);
			canvas.removeEventListener('webglcontextlost', onContextLost);
			document.removeEventListener('visibilitychange', onVisibilityChange);
			controls.removeEventListener('start', markInteraction);
			controls.dispose();

			for (const vis of visuals.values()) {
				disposeVisual(vis);
			}
			visuals.clear();
			for (const obj of ringObjects.values()) {
				obj.geo.dispose();
				obj.mat.dispose();
			}
			ringObjects.clear();

			starGeo.dispose();
			starMat.dispose();
			centerMat.dispose();
			centerHaloMat.dispose();
			localRingGeo.dispose();
			localRingMat.dispose();
			labelMat.dispose();
			unitSphereGeo.dispose();
			multiGpuRingGeo.dispose();
			selectRingGeo.dispose();
			coneGeo.dispose();
			glowTexture.dispose();
			labelTexture.dispose();

			renderer.dispose();
			if (canvas.parentNode === host) {
				host.removeChild(canvas);
			}
		};
	}, []);

	const remoteNodes = nodes.filter((n) => !isLocalGpuNode(n));
	const summary = buildGraphAriaLabel(remoteNodes);

	return (
		<div ref={containerRef} className={styles.container} data-graph-summary={summary}>
			<div ref={canvasHostRef} className={styles.canvasHost} />

			<div className={`${styles.legend} mono`} aria-hidden="true">
				<span className={styles.legendItem}><span className={`${styles.legendSwatch} ${styles.online}`} /> Online</span>
				<span className={styles.legendItem}><span className={`${styles.legendSwatch} ${styles.busy}`} /> Processing</span>
				<span className={styles.legendItem}><span className={`${styles.legendSwatch} ${styles.downloading}`} /> Downloading</span>
				<span className={styles.legendItem}><span className={`${styles.legendSwatch} ${styles.uploading}`} /> Uploading</span>
				<span className={styles.legendItem}><span className={`${styles.legendSwatch} ${styles.offline}`} /> Offline</span>
			</div>

			<div className={`${styles.hint} mono`} aria-hidden="true">
				Drag to orbit · Scroll to zoom · Click a node to open its card
			</div>

			{tooltip && (
				<div
					className={`${styles.tooltip} ${tooltip.interactive ? styles.tooltipInteractive : ''}`}
					style={{ left: tooltip.x, top: tooltip.y }}
					role="status"
				>
					<div className={styles.tooltipHeader}>
						<span className={`${styles.tooltipDot} ${tooltip.kind === 'center' ? styles.center : styles[tooltip.status ?? 'online']}`} />
						<span className={styles.tooltipTitle}>{tooltip.name}</span>
						<span className={`${styles.tooltipStatus} mono ${tooltip.kind === 'center' ? styles.center : styles[tooltip.status ?? 'online']}`}>
							{tooltip.kind === 'center' ? 'HUB' : getNodeStatusLabel(tooltip.status ?? 'online')}
						</span>
					</div>

					{tooltip.kind === 'center' ? (
						<div className={`${styles.tooltipRows} mono`}>
							<div className={styles.tooltipRow}>
								<span className={styles.tooltipLabel}>Connected</span>
								<span className={styles.tooltipValue}>{remoteNodes.length} node{remoteNodes.length === 1 ? '' : 's'}</span>
							</div>
							<div className={styles.tooltipRow}>
								<span className={styles.tooltipLabel}>Local GPUs</span>
								<span className={styles.tooltipValue}>{tooltip.gpuCount}</span>
							</div>
						</div>
					) : (
						<>
							<div className={`${styles.tooltipRows} mono`}>
								<div className={styles.tooltipRow}>
									<span className={styles.tooltipLabel}>Reputation</span>
									<span className={styles.tooltipValue}>{tooltip.reputation ?? '—'}</span>
								</div>
								<div className={styles.tooltipRow}>
									<span className={styles.tooltipLabel}>GPUs</span>
									<span className={styles.tooltipValue}>{tooltip.gpuCount}</span>
								</div>
								<div className={styles.tooltipRow}>
									<span className={styles.tooltipLabel}>VRAM</span>
									<span className={styles.tooltipValue}>
										{tooltip.vramUsedGb.toFixed(1)} / {tooltip.vramTotalGb.toFixed(1)} GB
									</span>
								</div>
								<div className={styles.vramBar}>
									<div className={styles.vramFill} style={{ width: `${tooltip.vramPct}%` }} />
								</div>
							</div>

							{tooltip.phase && (
								<div className={`${styles.tooltipPhase} ${styles[tooltip.phase]} mono`}>
									{PHASE_LABEL[tooltip.phase]}
									{tooltip.progressRatio !== null ? ` · ${Math.round(tooltip.progressRatio * 100)}%` : ''}
								</div>
							)}

							{tooltip.interactive && tooltip.nodeId && (
								<button
									type="button"
									className={`${styles.tooltipAction} mono`}
									onClick={() => onSelectNode(tooltip.nodeId!)}
								>
									View node card
								</button>
							)}
						</>
					)}
				</div>
			)}
		</div>
	);
}
