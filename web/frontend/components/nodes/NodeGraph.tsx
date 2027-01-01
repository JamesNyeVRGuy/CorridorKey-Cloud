'use client';

import { useEffect, useRef, useState } from 'react';
import * as THREE from 'three';
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
import type { Job } from '@/lib/api';
import type { NodeInfo } from '@/lib/stores/nodes';
import {
	CENTER_COLOR,
	CENTER_RADIUS,
	IDLE_EDGE_OPACITY,
	IDLE_ORBIT_DELAY_MS,
	PHASE_COLOR_FALLBACK,
	PHASE_COLOR_VAR,
	PHASE_LABEL,
	STATUS_COLOR_FALLBACK,
	STATUS_COLOR_VAR,
	buildGraphAriaLabel,
	computeOrbitLayouts,
	computePanelViewOffset,
	distributeLedsAcrossUnits,
	getNodeGpuCount,
	getNodePositionAtTime,
	getNodeStatus,
	getNodeStatusLabel,
	getNodeVramSummary,
	getPhaseAnimationState,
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
	onSelectNode: (nodeId: string | null) => void;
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
	unitCount: number;
	ledCount: number;
	totalHeight: number;
	group: THREE.Group;
	serverGroup: THREE.Group;
	pickMesh: THREE.Mesh;
	innerSolidMat: THREE.MeshBasicMaterial;
	edgeLineMat: THREE.LineBasicMaterial;
	bayLineMat: THREE.LineBasicMaterial;
	ledMats: THREE.MeshBasicMaterial[];
	selectBox: THREE.LineSegments;
	selectBoxMat: THREE.LineBasicMaterial;
	progressArc: THREE.Mesh;
	line: THREE.Line;
	lineMaterial: THREE.LineBasicMaterial;
	linePositions: Float32Array;
	particles: THREE.Points;
	particleMaterial: THREE.PointsMaterial;
	particlePositions: Float32Array;
	dirMarker: THREE.Mesh;
	dirMarkerMaterial: THREE.MeshBasicMaterial;
	labelSprite: THREE.Sprite;
	labelMat: THREE.SpriteMaterial;
	labelTexture: THREE.CanvasTexture;
	labelText: string;
	disposableGeometries: THREE.BufferGeometry[];
	disposableMaterials: THREE.Material[];
	currentColor: THREE.Color;
	brightColor: THREE.Color;
	phaseColor: THREE.Color;
	ledColor: THREE.Color;
	animation: ReturnType<typeof getPhaseAnimationState>;
}

const PARTICLE_COUNT = 6;
const PANEL_SHIFT_DURATION_MS = 280;
const WHITE = new THREE.Color('#ffffff');
const LED_OFF_COLOR = new THREE.Color('#3b3d42');

// Wireframe rack-server proportions (roughly 2 : 0.55 : 1.4 width : height : depth)
const SERVER_W = 1.6;
const SERVER_H = 0.44;
const SERVER_D = 1.12;
const SERVER_GAP = 0.1;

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

function createCenterLabelTexture(): THREE.CanvasTexture {
	const width = 512;
	const height = 256;
	const canvas = document.createElement('canvas');
	canvas.width = width;
	canvas.height = height;
	const ctx = canvas.getContext('2d');
	if (ctx) {
		ctx.clearRect(0, 0, width, height);
		ctx.textAlign = 'center';
		ctx.textBaseline = 'middle';
		ctx.font = '700 66px Outfit, -apple-system, BlinkMacSystemFont, sans-serif';
		ctx.lineJoin = 'round';
		ctx.lineWidth = 8;
		ctx.strokeStyle = 'rgba(0, 0, 0, 0.52)';
		ctx.shadowColor = 'rgba(0, 0, 0, 0.9)';
		ctx.shadowBlur = 14;
		ctx.shadowOffsetX = 0;
		ctx.shadowOffsetY = 3;

		ctx.strokeText('CorridorKey', width / 2, height / 2 - 36);
		ctx.strokeText('Cloud', width / 2, height / 2 + 38);

		ctx.fillStyle = '#ffffff';
		ctx.fillText('CorridorKey', width / 2, height / 2 - 36);
		ctx.fillText('Cloud', width / 2, height / 2 + 38);
	}
	const texture = new THREE.CanvasTexture(canvas);
	texture.colorSpace = THREE.SRGBColorSpace;
	return texture;
}

function truncateLabel(name: string, maxChars = 18): string {
	return name.length > maxChars ? `${name.slice(0, maxChars - 1)}…` : name;
}

function createNodeLabelTexture(name: string): THREE.CanvasTexture {
	const width = 320;
	const height = 72;
	const canvas = document.createElement('canvas');
	canvas.width = width;
	canvas.height = height;
	const ctx = canvas.getContext('2d');
	if (ctx) {
		ctx.clearRect(0, 0, width, height);
		ctx.font = '500 30px "JetBrains Mono", "SF Mono", "Fira Code", monospace';
		ctx.textAlign = 'center';
		ctx.textBaseline = 'middle';
		ctx.shadowColor = 'rgba(0, 0, 0, 0.85)';
		ctx.shadowBlur = 8;
		ctx.shadowOffsetX = 0;
		ctx.shadowOffsetY = 2;
		ctx.fillStyle = 'rgba(255, 255, 255, 0.72)';
		ctx.fillText(truncateLabel(name), width / 2, height / 2);
	}
	const texture = new THREE.CanvasTexture(canvas);
	texture.colorSpace = THREE.SRGBColorSpace;
	return texture;
}

function createUniqueVerticesGeometry(source: THREE.BufferGeometry): THREE.BufferGeometry {
	const pos = source.getAttribute('position');
	const seen = new Set<string>();
	const coords: number[] = [];
	for (let i = 0; i < pos.count; i++) {
		const x = pos.getX(i);
		const y = pos.getY(i);
		const z = pos.getZ(i);
		const key = `${x.toFixed(3)},${y.toFixed(3)},${z.toFixed(3)}`;
		if (!seen.has(key)) {
			seen.add(key);
			coords.push(x, y, z);
		}
	}
	const geo = new THREE.BufferGeometry();
	geo.setAttribute('position', new THREE.Float32BufferAttribute(coords, 3));
	return geo;
}

function createDriveBayLinesGeometry(): THREE.BufferGeometry {
	const z = SERVER_D / 2 + 0.012;
	const leftX = -SERVER_W / 2 + 0.14;
	const rightX = 0.08;
	const yOffsets = [-0.11, 0, 0.11];
	const verts: number[] = [];
	for (const y of yOffsets) {
		verts.push(leftX, y, z, rightX, y, z);
	}
	const geo = new THREE.BufferGeometry();
	geo.setAttribute('position', new THREE.Float32BufferAttribute(verts, 3));
	return geo;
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
	const syncPanelOffsetRef = useRef<(() => void) | null>(null);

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
		syncPanelOffsetRef.current?.();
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
		canvas.tabIndex = -1;
		canvas.setAttribute('data-node-graph-canvas', 'true');
		canvas.setAttribute('role', 'img');
		canvas.setAttribute('aria-label', buildGraphAriaLabel(nodesRef.current));

		const scene = new THREE.Scene();

		const aspect = width / height;
		const isPortrait = aspect < 1.1;
		const camera = new THREE.PerspectiveCamera(44, aspect, 0.2, 160);
		camera.position.set(0, isPortrait ? 12.6 : 9.2, isPortrait ? 28.5 : 17.6);

		const controls = new OrbitControls(camera, canvas);
		controls.enableDamping = true;
		controls.dampingFactor = 0.06;
		controls.enablePan = false;
		controls.minDistance = 5.5;
		controls.maxDistance = 32;
		controls.target.set(0, isPortrait ? -1.5 : -0.2, 0);

		let viewWidth = width;
		let viewHeight = height;
		let hasViewOffset = false;
		let panelTargetFactor = selectedNodeIdRef.current ? 1 : 0;
		let panelFactor = panelTargetFactor;
		let panelFromFactor = panelTargetFactor;
		let panelAnimStartMs = 0;
		let panelAnimating = false;

		function applyCameraViewOffset(forceProjectionUpdate = false) {
			const { offsetX, offsetY } = computePanelViewOffset(viewWidth, viewHeight, panelFactor);
			if (offsetX === 0 && offsetY === 0) {
				if (hasViewOffset) {
					camera.clearViewOffset();
					hasViewOffset = false;
				} else if (forceProjectionUpdate) {
					camera.updateProjectionMatrix();
				}
			} else {
				camera.setViewOffset(viewWidth, viewHeight, offsetX, offsetY, viewWidth, viewHeight);
				hasViewOffset = true;
			}
		}

		function updatePanelTarget(nextTarget: number, immediate: boolean) {
			if (nextTarget === panelTargetFactor) {
				if (immediate && panelAnimating) {
					panelFactor = panelTargetFactor;
					panelAnimating = false;
					applyCameraViewOffset();
				}
				return;
			}
			panelTargetFactor = nextTarget;
			if (immediate) {
				panelFactor = nextTarget;
				panelFromFactor = nextTarget;
				panelAnimating = false;
				applyCameraViewOffset();
				return;
			}
			panelFromFactor = panelFactor;
			panelAnimStartMs = performance.now();
			panelAnimating = true;
		}

		applyCameraViewOffset();

		// Shared textures & geometries (all disposed on unmount)
		const disposableSharedGeos: THREE.BufferGeometry[] = [];
		const disposableSharedMats: THREE.Material[] = [];
		const trackGeo = <T extends THREE.BufferGeometry>(g: T): T => {
			disposableSharedGeos.push(g);
			return g;
		};
		const trackMat = <T extends THREE.Material>(m: T): T => {
			disposableSharedMats.push(m);
			return m;
		};

		const glowTexture = createGlowTexture();
		const centerLabelTexture = createCenterLabelTexture();

		// Centre icosahedron geometries
		const centerIcoBaseGeo = new THREE.IcosahedronGeometry(1, 0);
		const centerIcoEdgesGeo = trackGeo(new THREE.EdgesGeometry(centerIcoBaseGeo));
		const centerIcoSolidGeo = trackGeo(new THREE.IcosahedronGeometry(0.98, 0));
		const centerIcoVertsGeo = trackGeo(createUniqueVerticesGeometry(centerIcoBaseGeo));
		centerIcoBaseGeo.dispose();

		// Wireframe rack-server geometries
		const unitBoxBaseGeo = new THREE.BoxGeometry(SERVER_W, SERVER_H, SERVER_D);
		const serverUnitEdgesGeo = trackGeo(new THREE.EdgesGeometry(unitBoxBaseGeo));
		const serverUnitSolidGeo = trackGeo(new THREE.BoxGeometry(SERVER_W - 0.04, SERVER_H - 0.04, SERVER_D - 0.04));
		unitBoxBaseGeo.dispose();
		const driveBayLinesGeo = trackGeo(createDriveBayLinesGeometry());
		const ledDotGeo = trackGeo(new THREE.CircleGeometry(0.052, 14));
		const unitHitGeo = trackGeo(new THREE.BoxGeometry(1, 1, 1));
		const selectUnitBaseGeo = new THREE.BoxGeometry(1, 1, 1);
		const selectBoxEdgesGeo = trackGeo(new THREE.EdgesGeometry(selectUnitBaseGeo));
		selectUnitBaseGeo.dispose();

		const coneGeo = trackGeo(new THREE.ConeGeometry(0.16, 0.42, 10));
		coneGeo.rotateX(Math.PI / 2);

		// Centre wireframe icosahedron hub + centred "CorridorKey Cloud" label
		const centerColorCss = readCssColor('--secondary', CENTER_COLOR);
		const centerColor = new THREE.Color(centerColorCss);
		const centerBrightColor = centerColor.clone().lerp(WHITE, 0.45);
		const centerGroup = new THREE.Group();
		scene.add(centerGroup);

		const centerWireGroup = new THREE.Group();
		centerGroup.add(centerWireGroup);
		const centerScale = CENTER_RADIUS * 1.12;

		const centerWireSolidMat = trackMat(
			new THREE.MeshBasicMaterial({
				color: centerColor,
				transparent: true,
				opacity: 0.24,
				depthWrite: false,
			}),
		);
		const centerPickMesh = new THREE.Mesh(centerIcoSolidGeo, centerWireSolidMat);
		centerPickMesh.scale.setScalar(centerScale);
		centerPickMesh.userData = { kind: 'center' };
		centerWireGroup.add(centerPickMesh);

		const centerWireMat = trackMat(
			new THREE.LineBasicMaterial({
				color: centerBrightColor,
				transparent: true,
				opacity: 0.9,
			}),
		);
		const centerWireLines = new THREE.LineSegments(centerIcoEdgesGeo, centerWireMat);
		centerWireLines.scale.setScalar(centerScale);
		centerWireGroup.add(centerWireLines);

		const centerVertMat = trackMat(
			new THREE.PointsMaterial({
				color: '#ffffff',
				size: 0.19,
				transparent: true,
				opacity: 0.9,
			}),
		);
		const centerVerts = new THREE.Points(centerIcoVertsGeo, centerVertMat);
		centerVerts.scale.setScalar(centerScale);
		centerWireGroup.add(centerVerts);

		// Centred "CorridorKey Cloud" label directly over the centre icosahedron (no pill background)
		const centerLabelMat = trackMat(
			new THREE.SpriteMaterial({
				map: centerLabelTexture,
				transparent: true,
				depthTest: false,
				depthWrite: false,
			}),
		);
		const centerLabelSprite = new THREE.Sprite(centerLabelMat);
		centerLabelSprite.renderOrder = 50;
		centerLabelSprite.position.set(0, 0, 0);
		centerLabelSprite.scale.set(CENTER_RADIUS * 1.72, CENTER_RADIUS * 0.86, 1);
		centerGroup.add(centerLabelSprite);

		const nodesGroup = new THREE.Group();
		scene.add(nodesGroup);
		const linksGroup = new THREE.Group();
		scene.add(linksGroup);

		const visuals = new Map<string, NodeVisual>();
		const clickableMeshes: THREE.Object3D[] = [centerPickMesh];

		function disposeVisual(v: NodeVisual) {
			nodesGroup.remove(v.group);
			linksGroup.remove(v.line);
			linksGroup.remove(v.particles);
			linksGroup.remove(v.dirMarker);
			for (const g of v.disposableGeometries) g.dispose();
			for (const m of v.disposableMaterials) m.dispose();
			v.labelTexture.dispose();
			v.labelMat.dispose();
			v.progressArc.geometry.dispose();
			v.line.geometry.dispose();
			v.lineMaterial.dispose();
			v.particles.geometry.dispose();
			v.particleMaterial.dispose();
			v.dirMarkerMaterial.dispose();
		}

		function getStatusColor(status: NodeVisualStatus): THREE.Color {
			return new THREE.Color(readCssColor(STATUS_COLOR_VAR[status], STATUS_COLOR_FALLBACK[status]));
		}

		function getPhaseColor(phase: NodePhase, fallbackStatusColor: THREE.Color): THREE.Color {
			if (!phase) return fallbackStatusColor.clone();
			return new THREE.Color(readCssColor(PHASE_COLOR_VAR[phase], PHASE_COLOR_FALLBACK[phase]));
		}

		function buildServerVisual(
			node: NodeInfo,
			layout: NodeOrbitLayout,
			status: NodeVisualStatus,
			color: THREE.Color,
			brightColor: THREE.Color,
			phaseColor: THREE.Color,
		): NodeVisual {
			const group = new THREE.Group();
			const serverGroup = new THREE.Group();
			group.add(serverGroup);

			const disposableGeometries: THREE.BufferGeometry[] = [];
			const disposableMaterials: THREE.Material[] = [];
			const keepMat = <T extends THREE.Material>(m: T): T => {
				disposableMaterials.push(m);
				return m;
			};

			const unitCount = layout.unitCount;
			const ledCount = layout.ledCount;
			const totalHeight = unitCount * SERVER_H + (unitCount - 1) * SERVER_GAP;
			const ledsPerUnit = distributeLedsAcrossUnits(ledCount, unitCount);

			const innerSolidMat = keepMat(
				new THREE.MeshBasicMaterial({
					color: color.clone(),
					transparent: true,
					opacity: 0.14,
					depthWrite: false,
				}),
			);
			const edgeLineMat = keepMat(
				new THREE.LineBasicMaterial({
					color: brightColor.clone(),
					transparent: true,
					opacity: 0.92,
				}),
			);
			const bayLineMat = keepMat(
				new THREE.LineBasicMaterial({
					color: color.clone(),
					transparent: true,
					opacity: 0.62,
				}),
			);

			const ledMats: THREE.MeshBasicMaterial[] = [];
			for (let u = 0; u < unitCount; u++) {
				const unitY = -totalHeight / 2 + SERVER_H / 2 + u * (SERVER_H + SERVER_GAP);

				const solid = new THREE.Mesh(serverUnitSolidGeo, innerSolidMat);
				solid.position.y = unitY;
				serverGroup.add(solid);

				const edges = new THREE.LineSegments(serverUnitEdgesGeo, edgeLineMat);
				edges.position.y = unitY;
				serverGroup.add(edges);

				const bays = new THREE.LineSegments(driveBayLinesGeo, bayLineMat);
				bays.position.y = unitY;
				serverGroup.add(bays);

				// Front-panel LED dots on the right side of each unit
				const unitLeds = ledsPerUnit[u] ?? 0;
				const ledZ = SERVER_D / 2 + 0.015;
				const startX = 0.24;
				const spacingX = 0.16;
				for (let l = 0; l < unitLeds; l++) {
					const ledMat = keepMat(
						new THREE.MeshBasicMaterial({
							color: brightColor.clone(),
							transparent: true,
							opacity: 0.95,
							side: THREE.DoubleSide,
						}),
					);
					ledMats.push(ledMat);
					const led = new THREE.Mesh(ledDotGeo, ledMat);
					led.position.set(startX + l * spacingX, unitY, ledZ);
					serverGroup.add(led);
				}
			}

			// Invisible hit box enclosing the full stacked server for reliable raycasting
			const hitMat = keepMat(
				new THREE.MeshBasicMaterial({
					transparent: true,
					opacity: 0,
					depthWrite: false,
				}),
			);
			const pickMesh = new THREE.Mesh(unitHitGeo, hitMat);
			pickMesh.scale.set(SERVER_W + 0.2, Math.max(0.55, totalHeight + 0.18), SERVER_D + 0.2);
			pickMesh.userData = { kind: 'node', nodeId: node.node_id };
			serverGroup.add(pickMesh);

			// Selection wireframe highlight box around the server
			const selectBoxMat = keepMat(
				new THREE.LineBasicMaterial({
					color: '#fff203',
					transparent: true,
					opacity: 0.95,
				}),
			);
			const selectBox = new THREE.LineSegments(selectBoxEdgesGeo, selectBoxMat);
			selectBox.scale.set(SERVER_W + 0.34, totalHeight + 0.28, SERVER_D + 0.34);
			selectBox.visible = false;
			serverGroup.add(selectBox);

			const arcGeo = new THREE.RingGeometry(1.18, 1.28, 32, 1, Math.PI / 2, 0.01);
			const arcMat = keepMat(
				new THREE.MeshBasicMaterial({
					color: phaseColor.clone(),
					transparent: true,
					opacity: 0.9,
					side: THREE.DoubleSide,
				}),
			);
			const progressArc = new THREE.Mesh(arcGeo, arcMat);
			progressArc.visible = false;
			group.add(progressArc);

			// Node name label beneath the server
			const labelTexture = createNodeLabelTexture(node.name);
			const labelMat = new THREE.SpriteMaterial({
				map: labelTexture,
				transparent: true,
				depthTest: false,
				depthWrite: false,
			});
			const labelSprite = new THREE.Sprite(labelMat);
			labelSprite.renderOrder = 25;
			labelSprite.scale.set(2.35, 0.53, 1);
			group.add(labelSprite);

			nodesGroup.add(group);

			const linePositions = new Float32Array(6);
			const lineGeo = new THREE.BufferGeometry();
			lineGeo.setAttribute('position', new THREE.BufferAttribute(linePositions, 3));
			const lineMaterial = new THREE.LineBasicMaterial({
				color: phaseColor.clone(),
				transparent: true,
				opacity: IDLE_EDGE_OPACITY,
			});
			const line = new THREE.Line(lineGeo, lineMaterial);
			linksGroup.add(line);

			const particlePositions = new Float32Array(PARTICLE_COUNT * 3);
			const particleGeo = new THREE.BufferGeometry();
			particleGeo.setAttribute('position', new THREE.BufferAttribute(particlePositions, 3));
			const particleMaterial = new THREE.PointsMaterial({
				map: glowTexture,
				color: phaseColor.clone(),
				size: 0.56,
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

			return {
				nodeId: node.node_id,
				node,
				status,
				phase: null,
				progressRatio: null,
				layout,
				unitCount,
				ledCount,
				totalHeight,
				group,
				serverGroup,
				pickMesh,
				innerSolidMat,
				edgeLineMat,
				bayLineMat,
				ledMats,
				selectBox,
				selectBoxMat,
				progressArc,
				line,
				lineMaterial,
				linePositions,
				particles,
				particleMaterial,
				particlePositions,
				dirMarker,
				dirMarkerMaterial,
				labelSprite,
				labelMat,
				labelTexture,
				labelText: node.name,
				disposableGeometries,
				disposableMaterials,
				currentColor: color.clone(),
				brightColor: brightColor.clone(),
				phaseColor: phaseColor.clone(),
				ledColor: color.clone(),
				animation: getPhaseAnimationState(status, { phase: null, current: 0, total: 0 }, false),
			};
		}

		function syncScene() {
			const rawNodes = nodesRef.current.filter((n) => !isLocalGpuNode(n));
			const jobs = runningJobsRef.current;
			const reduced = reducedMotionRef.current;
			const selId = selectedNodeIdRef.current;

			canvas.setAttribute('aria-label', buildGraphAriaLabel(rawNodes));

			const layouts = computeOrbitLayouts(rawNodes);

			const activeIds = new Set(rawNodes.map((n) => n.node_id));
			for (const [id, vis] of visuals.entries()) {
				if (!activeIds.has(id)) {
					disposeVisual(vis);
					visuals.delete(id);
				}
			}

			// Adjust max zoom distance for larger multi-ring fleets
			const maxRing = Math.max(0, ...[...layouts.values()].map((l) => l.ringIndex));
			controls.maxDistance = Math.max(32, 18 + maxRing * 7.5);

			clickableMeshes.length = 0;
			clickableMeshes.push(centerPickMesh);

			for (const node of rawNodes) {
				const layout = layouts.get(node.node_id);
				if (!layout) continue;

				const status = getNodeStatus(node);
				const progress = resolveNodePhase(node, jobs);
				const animation = getPhaseAnimationState(status, progress, reduced);
				const color = getStatusColor(status);
				const brightColor = color.clone().lerp(WHITE, 0.36);
				const phaseColor = getPhaseColor(progress.phase, color);
				const ledColor = status === 'offline' ? LED_OFF_COLOR.clone() : progress.phase ? phaseColor.clone() : color.clone();

				let vis = visuals.get(node.node_id);
				if (vis && (vis.unitCount !== layout.unitCount || vis.ledCount !== layout.ledCount)) {
					disposeVisual(vis);
					visuals.delete(node.node_id);
					vis = undefined;
				}

				if (!vis) {
					vis = buildServerVisual(node, layout, status, color, brightColor, phaseColor);
					visuals.set(node.node_id, vis);
				}

				vis.node = node;
				vis.status = status;
				vis.phase = progress.phase;
				vis.progressRatio = animation.progressRatio;
				vis.layout = layout;
				vis.currentColor = color;
				vis.brightColor = brightColor;
				vis.phaseColor = phaseColor;
				vis.ledColor = ledColor;
				vis.animation = animation;

				if (vis.labelText !== node.name) {
					vis.labelTexture.dispose();
					const nextTex = createNodeLabelTexture(node.name);
					vis.labelTexture = nextTex;
					vis.labelMat.map = nextTex;
					vis.labelMat.needsUpdate = true;
					vis.labelText = node.name;
				}

				// Apply base server material properties
				vis.innerSolidMat.color.copy(color);
				vis.innerSolidMat.opacity = status === 'offline' ? 0.05 : status === 'paused' ? 0.09 : 0.14;
				vis.edgeLineMat.color.copy(status === 'offline' ? color : brightColor);
				vis.edgeLineMat.opacity = status === 'offline' ? 0.34 : status === 'paused' ? 0.65 : 0.92;
				vis.bayLineMat.color.copy(color);
				vis.bayLineMat.opacity = status === 'offline' ? 0.2 : 0.6;

				for (const ledMat of vis.ledMats) {
					ledMat.color.copy(ledColor);
					ledMat.opacity = status === 'offline' ? 0.2 : 0.95;
				}

				vis.selectBox.visible = selId === node.node_id;

				const scaledHalfH = (vis.totalHeight * layout.scale) / 2;
				const scaledHalfD = (SERVER_D * layout.scale) / 2;
				const labelOffsetY = Math.max(scaledHalfH + scaledHalfD * 0.6 + 0.84, layout.scale * 1.72);
				vis.labelSprite.position.set(0, -labelOffsetY, 0);

				if (animation.progressRatio !== null && animation.lineActive) {
					const arcAngle = Math.max(0.08, animation.progressRatio * Math.PI * 2);
					vis.progressArc.geometry.dispose();
					vis.progressArc.geometry = new THREE.RingGeometry(1.16, 1.25, 32, 1, Math.PI / 2, -arcAngle);
					vis.progressArc.scale.setScalar(layout.scale * 0.92);
					(vis.progressArc.material as THREE.MeshBasicMaterial).color.copy(phaseColor);
					vis.progressArc.visible = true;
				} else {
					vis.progressArc.visible = false;
				}

				vis.line.visible = true;
				if (animation.lineActive) {
					vis.lineMaterial.color.copy(phaseColor);
					vis.lineMaterial.opacity = animation.flowDirection === 'none' ? 0.68 : 0.6;
				} else {
					vis.lineMaterial.color.copy(color);
					vis.lineMaterial.opacity = status === 'offline' ? 0.08 : IDLE_EDGE_OPACITY;
				}

				vis.particles.visible = animation.lineActive && animation.flowDirection !== 'none' && !reduced;
				vis.particleMaterial.color.copy(phaseColor);

				vis.dirMarker.visible = animation.lineActive && animation.flowDirection !== 'none' && reduced;
				vis.dirMarkerMaterial.color.copy(phaseColor);

				clickableMeshes.push(vis.pickMesh);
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

		syncPanelOffsetRef.current = () => {
			updatePanelTarget(
				selectedNodeIdRef.current ? 1 : 0,
				reducedMotionRef.current || contextLost || !isVisible || !isTabVisible,
			);
		};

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
			} else if (hoveredId !== null || hoveredCenter) {
				hoveredId = null;
				hoveredCenter = false;
				canvas.style.cursor = 'grab';
				setTooltip(null);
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
			if (Math.hypot(dx, dy) > 6) return;

			const hit = pickAtClientPos(ev.clientX, ev.clientY);
			if (hit?.kind === 'node') {
				hoveredId = hit.vis.nodeId;
				setTooltip(null);
				onSelectNodeRef.current(hit.vis.nodeId);
			} else {
				hoveredId = null;
				setTooltip(null);
				onSelectNodeRef.current(null);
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
				viewWidth = w;
				viewHeight = h;
				camera.aspect = w / h;
				applyCameraViewOffset(true);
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
		const tmpQuat = new THREE.Quaternion();
		const pulseColor = new THREE.Color();

		function renderFrame(nowMs: number) {
			rafId = requestAnimationFrame(renderFrame);
			if (panelAnimating) {
				const t = Math.min(1, Math.max(0, (nowMs - panelAnimStartMs) / PANEL_SHIFT_DURATION_MS));
				const eased = 1 - (1 - t) ** 3;
				panelFactor = panelFromFactor + (panelTargetFactor - panelFromFactor) * eased;
				if (t >= 1 || reducedMotionRef.current || contextLost || !isVisible || !isTabVisible) {
					panelFactor = panelTargetFactor;
					panelAnimating = false;
				}
				if (!contextLost) {
					applyCameraViewOffset();
				}
			}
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

			const idleForMs = Date.now() - lastInteractionMs;
			controls.autoRotate = !reduced && idleForMs >= IDLE_ORBIT_DELAY_MS;
			controls.autoRotateSpeed = 0.45;
			controls.update();

			// Centre icosahedron slow rotation and soft glow pulse
			if (!reduced) {
				centerWireGroup.rotation.y += dt * 0.16;
				centerWireGroup.rotation.x += dt * 0.08;
			}
			centerWireSolidMat.opacity = reduced ? 0.22 : 0.2 + Math.sin(elapsedSec * 1.4) * 0.05;

			tmpQuat.copy(camera.quaternion);

			for (const vis of visuals.values()) {
				const speedMult = vis.status === 'offline' ? 0.35 : 1;
				const [x, y, z] = getNodePositionAtTime(vis.layout, elapsedSec, reduced, speedMult);
				vis.group.position.set(x, y, z);

				vis.progressArc.quaternion.copy(tmpQuat);

				// Rack servers face roughly toward camera with a gentle slow yaw sway (no spinning)
				vis.serverGroup.lookAt(camera.position.x, y, camera.position.z);
				if (!reduced) {
					vis.serverGroup.rotateY(Math.sin(elapsedSec * 0.65 + vis.layout.bobPhase) * 0.24);
				}

				const isHovered = hoveredId === vis.nodeId;
				const isSelected = selectedNodeIdRef.current === vis.nodeId;
				const pulseWave = vis.animation.pulse
					? 0.5 + 0.5 * Math.sin(elapsedSec * vis.animation.pulseSpeed + vis.layout.bobPhase)
					: 0;
				const scaleMult = (isHovered ? 1.12 : isSelected ? 1.07 : 1) * (1 + pulseWave * vis.animation.pulseStrength * 0.04);
				vis.serverGroup.scale.setScalar(vis.layout.scale * scaleMult);

				// Inner solid pulse glow
				const baseInner = vis.status === 'offline' ? 0.05 : vis.status === 'paused' ? 0.09 : 0.14;
				vis.innerSolidMat.opacity = vis.animation.pulse
					? baseInner + pulseWave * vis.animation.pulseStrength * 0.36
					: isHovered || isSelected
						? baseInner + 0.18
						: baseInner;

				// Wireframe outline brightness
				if (vis.animation.pulse) {
					pulseColor.copy(vis.brightColor).lerp(WHITE, pulseWave * 0.42);
					vis.edgeLineMat.color.copy(pulseColor);
					vis.edgeLineMat.opacity = 0.78 + pulseWave * 0.22;
				} else {
					vis.edgeLineMat.color.copy(vis.status === 'offline' ? vis.currentColor : vis.brightColor);
					vis.edgeLineMat.opacity = isHovered || isSelected ? 1 : vis.status === 'offline' ? 0.34 : 0.9;
				}

				// Front-panel GPU LED pulse (off/dim on offline)
				for (const ledMat of vis.ledMats) {
					if (vis.status === 'offline') {
						ledMat.color.copy(LED_OFF_COLOR);
						ledMat.opacity = 0.2;
					} else if (vis.animation.pulse) {
						pulseColor.copy(vis.ledColor).lerp(WHITE, 0.2 + pulseWave * 0.7);
						ledMat.color.copy(pulseColor);
						ledMat.opacity = 0.55 + pulseWave * 0.45;
					} else {
						ledMat.color.copy(vis.ledColor);
						ledMat.opacity = isHovered || isSelected ? 1 : 0.92;
					}
				}

				// Keep selection wireframe bright while panel is open
				vis.selectBox.visible = isSelected;

				// Edge position
				vis.linePositions[0] = 0;
				vis.linePositions[1] = 0;
				vis.linePositions[2] = 0;
				vis.linePositions[3] = x;
				vis.linePositions[4] = y;
				vis.linePositions[5] = z;
				vis.line.geometry.attributes.position.needsUpdate = true;

				// Flowing particles along active centre ↔ node link
				if (vis.animation.lineActive) {
					if (vis.animation.flowDirection !== 'none' && !reduced) {
						const dir = vis.animation.flowDirection === 'out' ? 1 : -1;
						for (let p = 0; p < PARTICLE_COUNT; p++) {
							const rawT = (p / PARTICLE_COUNT + elapsedSec * vis.animation.flowSpeed * dir) % 1;
							const t = rawT < 0 ? rawT + 1 : rawT;
							const mapped = 0.24 + t * 0.72;
							vis.particlePositions[p * 3] = x * mapped;
							vis.particlePositions[p * 3 + 1] = y * mapped;
							vis.particlePositions[p * 3 + 2] = z * mapped;
						}
						vis.particles.geometry.attributes.position.needsUpdate = true;
					} else if (vis.animation.flowDirection !== 'none' && reduced) {
						tmpTarget.set(x, y, z);
						tmpMid.copy(tmpTarget).multiplyScalar(0.56);
						vis.dirMarker.position.copy(tmpMid);
						if (vis.animation.flowDirection === 'out') {
							vis.dirMarker.lookAt(tmpTarget);
						} else {
							vis.dirMarker.lookAt(0, 0, 0);
						}
					}
				}
			}

			renderer.render(scene, camera);
		}

		rafId = requestAnimationFrame(renderFrame);

		return () => {
			cancelAnimationFrame(rafId);
			syncSceneRef.current = null;
			syncPanelOffsetRef.current = null;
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

			for (const geo of disposableSharedGeos) geo.dispose();
			for (const mat of disposableSharedMats) mat.dispose();
			glowTexture.dispose();
			centerLabelTexture.dispose();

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

			{!selectedNodeId && (
				<div className={`${styles.hint} mono`} aria-hidden="true">
					Drag to orbit · Scroll to zoom · Click a node for details
				</div>
			)}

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
						</>
					)}
				</div>
			)}
		</div>
	);
}
