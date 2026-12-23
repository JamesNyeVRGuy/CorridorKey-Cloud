'use client';

import { useEffect, useRef, useState } from 'react';
import * as THREE from 'three';
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
import type { Job } from '@/lib/api';
import type { NodeInfo } from '@/lib/stores/nodes';
import {
	CENTER_COLOR,
	CENTER_RADIUS,
	DEFAULT_GRAPH_STYLE,
	IDLE_ORBIT_DELAY_MS,
	PHASE_COLOR_FALLBACK,
	PHASE_COLOR_VAR,
	PHASE_LABEL,
	STATUS_COLOR_FALLBACK,
	STATUS_COLOR_VAR,
	buildGraphAriaLabel,
	computeOrbitLayouts,
	getBlockSlabCount,
	getGraphStyleConfig,
	getNodeGpuCount,
	getNodePositionAtTime,
	getNodeStatus,
	getNodeStatusLabel,
	getNodeVramSummary,
	getPhaseAnimationState,
	getRingTilt,
	isLocalGpuNode,
	resolveNodePhase,
	type GraphStyle,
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
	graphStyle?: GraphStyle;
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
	slabCount: number;
	group: THREE.Group;
	visualGroup: THREE.Group;
	pickMesh: THREE.Mesh;
	sphereMat: THREE.MeshStandardMaterial | null;
	basicFillMat: THREE.MeshBasicMaterial | null;
	outlineMat: THREE.MeshBasicMaterial | null;
	outlineMesh: THREE.Mesh | null;
	wireLineMat: THREE.LineBasicMaterial | null;
	wirePointsMat: THREE.PointsMaterial | null;
	wirePoints: THREE.Points | null;
	blockBodyMat: THREE.MeshStandardMaterial | null;
	blockLedMats: THREE.MeshBasicMaterial[];
	halo: THREE.Sprite | null;
	haloMaterial: THREE.SpriteMaterial | null;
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
	labelSprite: THREE.Sprite | null;
	labelMat: THREE.SpriteMaterial | null;
	labelTexture: THREE.CanvasTexture | null;
	labelText: string;
	disposableMaterials: THREE.Material[];
	currentColor: THREE.Color;
	brightColor: THREE.Color;
	phaseColor: THREE.Color;
	animation: ReturnType<typeof getPhaseAnimationState>;
}

const PARTICLE_COUNT = 6;
const WHITE = new THREE.Color('#ffffff');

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

/**
 * Centred label drawn directly over the centre shape (no pill background).
 * Uses two crisp lines so the text fits comfortably inside the shape width.
 */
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

function createRoundedRectShape(width: number, depth: number, radius: number): THREE.Shape {
	const shape = new THREE.Shape();
	const hw = width / 2;
	const hd = depth / 2;
	const r = Math.min(radius, hw, hd);
	shape.moveTo(-hw + r, -hd);
	shape.lineTo(hw - r, -hd);
	shape.quadraticCurveTo(hw, -hd, hw, -hd + r);
	shape.lineTo(hw, hd - r);
	shape.quadraticCurveTo(hw, hd, hw - r, hd);
	shape.lineTo(-hw + r, hd);
	shape.quadraticCurveTo(-hw, hd, -hw, hd - r);
	shape.lineTo(-hw, -hd + r);
	shape.quadraticCurveTo(-hw, -hd, -hw + r, -hd);
	return shape;
}

function createRoundedSlabGeometry(width: number, height: number, depth: number, cornerRadius: number): THREE.BufferGeometry {
	const shape = createRoundedRectShape(width, depth, cornerRadius);
	const geo = new THREE.ExtrudeGeometry(shape, {
		depth: height,
		bevelEnabled: true,
		bevelThickness: Math.min(0.025, height * 0.2),
		bevelSize: Math.min(0.025, cornerRadius * 0.25),
		bevelSegments: 2,
	});
	// Rotate so extruded thickness runs along Y, then centre at origin
	geo.rotateX(-Math.PI / 2);
	geo.center();
	return geo;
}

function createUniqueVerticesGeometry(source: THREE.BufferGeometry, scale = 1): THREE.BufferGeometry {
	const pos = source.getAttribute('position');
	const seen = new Set<string>();
	const coords: number[] = [];
	for (let i = 0; i < pos.count; i++) {
		const x = pos.getX(i) * scale;
		const y = pos.getY(i) * scale;
		const z = pos.getZ(i) * scale;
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
	graphStyle = DEFAULT_GRAPH_STYLE,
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
	}, [nodes, runningJobs, localGpuCount, selectedNodeId, reducedMotion, graphStyle]);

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

		const styleCfg = getGraphStyleConfig(graphStyle);
		const width = Math.max(container.clientWidth, 1);
		const height = Math.max(container.clientHeight, 1);
		renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
		renderer.setSize(width, height, false);
		renderer.toneMapping = graphStyle === 'network' || graphStyle === 'hex' ? THREE.NoToneMapping : THREE.ACESFilmicToneMapping;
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

		// Lighting (used by lit styles: orbit and blocks)
		const ambientLight = new THREE.AmbientLight('#b8d4e8', graphStyle === 'blocks' ? 1.1 : 0.85);
		scene.add(ambientLight);
		const keyLight = new THREE.DirectionalLight('#ffffff', graphStyle === 'blocks' ? 1.45 : 1.25);
		keyLight.position.set(10, 14, 12);
		scene.add(keyLight);
		const rimLight = new THREE.DirectionalLight('#009ADA', 0.9);
		rimLight.position.set(-10, -4, -12);
		scene.add(rimLight);
		if (graphStyle === 'orbit') {
			const coreLight = new THREE.PointLight('#009ADA', 14, 24, 1.5);
			coreLight.position.set(0, 0, 0);
			scene.add(coreLight);
		}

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

		const unitSphereGeo = trackGeo(new THREE.SphereGeometry(1, 32, 24));
		const unitCircleGeo = trackGeo(new THREE.CircleGeometry(1, 48));
		const unitCircleOutlineGeo = trackGeo(new THREE.RingGeometry(1.0, 1.09, 48));
		const unitHexGeo = trackGeo(new THREE.CircleGeometry(1, 6));
		unitHexGeo.rotateZ(Math.PI / 6);
		const unitHexOutlineGeo = trackGeo(new THREE.RingGeometry(1.0, 1.1, 6));
		unitHexOutlineGeo.rotateZ(Math.PI / 6);

		const unitIcoBaseGeo = new THREE.IcosahedronGeometry(1, 0);
		const unitIcoEdgesGeo = trackGeo(new THREE.EdgesGeometry(unitIcoBaseGeo));
		const unitIcoSolidGeo = trackGeo(new THREE.IcosahedronGeometry(0.98, 0));
		const unitIcoVertsGeo = trackGeo(createUniqueVerticesGeometry(unitIcoBaseGeo, 1));
		unitIcoBaseGeo.dispose();

		const SLAB_W = 1.08;
		const SLAB_H = 0.17;
		const SLAB_D = 0.72;
		const SLAB_GAP = 0.11;
		const blockSlabGeo = trackGeo(createRoundedSlabGeometry(SLAB_W, SLAB_H, SLAB_D, 0.12));
		const blockLedGeo = trackGeo(new THREE.BoxGeometry(SLAB_W * 0.78, SLAB_H * 0.44, 0.035));
		const blockHitGeo = trackGeo(new THREE.BoxGeometry(1, 1, 1));
		const centerBlockGeo = trackGeo(createRoundedSlabGeometry(CENTER_RADIUS * 1.65, CENTER_RADIUS * 1.18, CENTER_RADIUS * 1.5, 0.34));
		const centerBlockBandGeo = trackGeo(createRoundedSlabGeometry(CENTER_RADIUS * 1.69, 0.11, CENTER_RADIUS * 1.54, 0.35));

		const multiGpuRingGeo = trackGeo(new THREE.RingGeometry(1.28, 1.42, 48));
		const selectRingGeo = trackGeo(new THREE.RingGeometry(1.48, 1.62, graphStyle === 'hex' ? 6 : 48));
		if (graphStyle === 'hex') selectRingGeo.rotateZ(Math.PI / 6);
		const coneGeo = trackGeo(new THREE.ConeGeometry(0.16, 0.42, 10));
		coneGeo.rotateX(Math.PI / 2);

		// Subtle background starfield (orbit style only)
		let stars: THREE.Points | null = null;
		if (styleCfg.showStarfield) {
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
			const starGeo = trackGeo(new THREE.BufferGeometry());
			starGeo.setAttribute('position', new THREE.BufferAttribute(starPositions, 3));
			const starMat = trackMat(
				new THREE.PointsMaterial({
					color: '#9ad6f2',
					size: 0.14,
					transparent: true,
					opacity: 0.32,
					depthWrite: false,
				}),
			);
			stars = new THREE.Points(starGeo, starMat);
			scene.add(stars);
		}

		// Centre "CorridorKey Cloud" hub
		const centerColorCss = readCssColor('--secondary', CENTER_COLOR);
		const centerColor = new THREE.Color(centerColorCss);
		const centerBrightColor = centerColor.clone().lerp(WHITE, 0.45);
		const centerGroup = new THREE.Group();
		scene.add(centerGroup);

		let centerPickMesh: THREE.Mesh;
		let centerBillboardGroup: THREE.Group | null = null;
		let centerOrbitMat: THREE.MeshStandardMaterial | null = null;
		let centerHaloMat: THREE.SpriteMaterial | null = null;
		let centerLocalRing: THREE.Mesh | null = null;
		let centerWireGroup: THREE.Group | null = null;
		let centerWireSolidMat: THREE.MeshBasicMaterial | null = null;
		let centerFlatFillMat: THREE.MeshBasicMaterial | null = null;
		let centerBlockBandMat: THREE.MeshBasicMaterial | null = null;

		if (graphStyle === 'orbit') {
			centerOrbitMat = trackMat(
				new THREE.MeshStandardMaterial({
					color: centerColor,
					emissive: centerColor,
					emissiveIntensity: 0.55,
					roughness: 0.25,
					metalness: 0.35,
				}),
			);
			centerPickMesh = new THREE.Mesh(unitSphereGeo, centerOrbitMat);
			centerPickMesh.scale.setScalar(CENTER_RADIUS);
			centerGroup.add(centerPickMesh);

			centerHaloMat = trackMat(
				new THREE.SpriteMaterial({
					map: glowTexture,
					color: centerColor,
					transparent: true,
					opacity: 0.55,
					blending: THREE.AdditiveBlending,
					depthWrite: false,
				}),
			);
			const centerHalo = new THREE.Sprite(centerHaloMat);
			centerHalo.scale.setScalar(CENTER_RADIUS * 4.4);
			centerGroup.add(centerHalo);

			const localRingGeo = trackGeo(new THREE.TorusGeometry(CENTER_RADIUS + 0.36, 0.025, 10, 72));
			const localRingMat = trackMat(
				new THREE.MeshBasicMaterial({
					color: centerColor,
					transparent: true,
					opacity: 0.45,
				}),
			);
			centerLocalRing = new THREE.Mesh(localRingGeo, localRingMat);
			centerLocalRing.rotation.x = Math.PI * 0.42;
			centerLocalRing.visible = localGpuCountRef.current > 0;
			centerGroup.add(centerLocalRing);
		} else if (graphStyle === 'network' || graphStyle === 'hex') {
			centerBillboardGroup = new THREE.Group();
			centerGroup.add(centerBillboardGroup);
			const fillGeo = graphStyle === 'hex' ? unitHexGeo : unitCircleGeo;
			const outlineGeo = graphStyle === 'hex' ? unitHexOutlineGeo : unitCircleOutlineGeo;
			const scale = graphStyle === 'hex' ? CENTER_RADIUS * 1.12 : CENTER_RADIUS * 1.05;

			centerFlatFillMat = trackMat(
				new THREE.MeshBasicMaterial({
					color: centerColor.clone().multiplyScalar(0.88),
					side: THREE.DoubleSide,
				}),
			);
			centerPickMesh = new THREE.Mesh(fillGeo, centerFlatFillMat);
			centerPickMesh.scale.setScalar(scale);
			centerBillboardGroup.add(centerPickMesh);

			const outlineMat = trackMat(
				new THREE.MeshBasicMaterial({
					color: centerBrightColor,
					transparent: true,
					opacity: 0.92,
					side: THREE.DoubleSide,
				}),
			);
			const outlineMesh = new THREE.Mesh(outlineGeo, outlineMat);
			outlineMesh.scale.setScalar(scale);
			centerBillboardGroup.add(outlineMesh);

			const innerRingGeo = trackGeo(
				new THREE.RingGeometry(scale * 1.2, scale * 1.24, graphStyle === 'hex' ? 6 : 48),
			);
			if (graphStyle === 'hex') innerRingGeo.rotateZ(Math.PI / 6);
			const innerRingMat = trackMat(
				new THREE.MeshBasicMaterial({
					color: centerColor,
					transparent: true,
					opacity: 0.35,
					side: THREE.DoubleSide,
				}),
			);
			centerLocalRing = new THREE.Mesh(innerRingGeo, innerRingMat);
			centerLocalRing.visible = localGpuCountRef.current > 0;
			centerBillboardGroup.add(centerLocalRing);
		} else if (graphStyle === 'wire') {
			centerWireGroup = new THREE.Group();
			centerGroup.add(centerWireGroup);
			const scale = CENTER_RADIUS * 1.12;

			centerWireSolidMat = trackMat(
				new THREE.MeshBasicMaterial({
					color: centerColor,
					transparent: true,
					opacity: 0.24,
					depthWrite: false,
				}),
			);
			centerPickMesh = new THREE.Mesh(unitIcoSolidGeo, centerWireSolidMat);
			centerPickMesh.scale.setScalar(scale);
			centerWireGroup.add(centerPickMesh);

			const wireMat = trackMat(
				new THREE.LineBasicMaterial({
					color: centerBrightColor,
					transparent: true,
					opacity: 0.9,
				}),
			);
			const wireLines = new THREE.LineSegments(unitIcoEdgesGeo, wireMat);
			wireLines.scale.setScalar(scale);
			centerWireGroup.add(wireLines);

			const vertMat = trackMat(
				new THREE.PointsMaterial({
					color: '#ffffff',
					size: 0.19,
					transparent: true,
					opacity: 0.9,
				}),
			);
			const verts = new THREE.Points(unitIcoVertsGeo, vertMat);
			verts.scale.setScalar(scale);
			centerWireGroup.add(verts);
		} else {
			// blocks hub: rounded cube/chassis with glowing accent band
			const hubBodyMat = trackMat(
				new THREE.MeshStandardMaterial({
					color: '#1a242c',
					emissive: centerColor,
					emissiveIntensity: 0.16,
					roughness: 0.38,
					metalness: 0.45,
				}),
			);
			centerPickMesh = new THREE.Mesh(centerBlockGeo, hubBodyMat);
			centerGroup.add(centerPickMesh);

			centerBlockBandMat = trackMat(
				new THREE.MeshBasicMaterial({
					color: centerBrightColor,
					transparent: true,
					opacity: 0.92,
				}),
			);
			const band = new THREE.Mesh(centerBlockBandGeo, centerBlockBandMat);
			centerGroup.add(band);
		}

		centerPickMesh.userData = { kind: 'center' };

		// Centred "CorridorKey Cloud" label ON the centre shape (all styles, no pill background)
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

		// Dynamic ring lines, node visuals, and edges
		const ringsGroup = new THREE.Group();
		scene.add(ringsGroup);
		const nodesGroup = new THREE.Group();
		scene.add(nodesGroup);
		const linksGroup = new THREE.Group();
		scene.add(linksGroup);

		const ringObjects = new Map<number, { line: THREE.LineLoop; geo: THREE.BufferGeometry; mat: THREE.LineBasicMaterial }>();
		const visuals = new Map<string, NodeVisual>();
		const clickableMeshes: THREE.Object3D[] = [centerPickMesh];

		function disposeVisual(v: NodeVisual) {
			nodesGroup.remove(v.group);
			linksGroup.remove(v.line);
			linksGroup.remove(v.particles);
			linksGroup.remove(v.dirMarker);
			for (const mat of v.disposableMaterials) {
				mat.dispose();
			}
			v.labelTexture?.dispose();
			v.labelMat?.dispose();
			v.progressArc.geometry.dispose();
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
			if (styleCfg.showOrbitRings) {
				if (needed.size === 0) needed.set(0, 5.2);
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
			}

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

		function buildNodeVisual(
			node: NodeInfo,
			layout: NodeOrbitLayout,
			status: NodeVisualStatus,
			color: THREE.Color,
			brightColor: THREE.Color,
			phaseColor: THREE.Color,
			gpuCount: number,
			slabCount: number,
		): NodeVisual {
			const group = new THREE.Group();
			const visualGroup = new THREE.Group();
			group.add(visualGroup);

			const disposableMaterials: THREE.Material[] = [];
			const keepMat = <T extends THREE.Material>(m: T): T => {
				disposableMaterials.push(m);
				return m;
			};

			let pickMesh: THREE.Mesh;
			let sphereMat: THREE.MeshStandardMaterial | null = null;
			let basicFillMat: THREE.MeshBasicMaterial | null = null;
			let outlineMat: THREE.MeshBasicMaterial | null = null;
			let outlineMesh: THREE.Mesh | null = null;
			let wireLineMat: THREE.LineBasicMaterial | null = null;
			let wirePointsMat: THREE.PointsMaterial | null = null;
			let wirePoints: THREE.Points | null = null;
			let blockBodyMat: THREE.MeshStandardMaterial | null = null;
			const blockLedMats: THREE.MeshBasicMaterial[] = [];
			let halo: THREE.Sprite | null = null;
			let haloMaterial: THREE.SpriteMaterial | null = null;
			let gpuRing: THREE.Mesh | null = null;

			if (graphStyle === 'orbit') {
				sphereMat = keepMat(
					new THREE.MeshStandardMaterial({
						color: color.clone(),
						emissive: color.clone(),
						emissiveIntensity: 0.35,
						roughness: 0.32,
						metalness: 0.25,
						transparent: true,
						opacity: 1,
					}),
				);
				pickMesh = new THREE.Mesh(unitSphereGeo, sphereMat);
				visualGroup.add(pickMesh);

				haloMaterial = keepMat(
					new THREE.SpriteMaterial({
						map: glowTexture,
						color: color.clone(),
						transparent: true,
						opacity: 0.45,
						blending: THREE.AdditiveBlending,
						depthWrite: false,
					}),
				);
				halo = new THREE.Sprite(haloMaterial);
				group.add(halo);

				if (gpuCount > 1) {
					const ringMat = keepMat(
						new THREE.MeshBasicMaterial({
							color: color.clone(),
							transparent: true,
							opacity: 0.42,
							side: THREE.DoubleSide,
						}),
					);
					gpuRing = new THREE.Mesh(multiGpuRingGeo, ringMat);
					gpuRing.rotation.x = Math.PI / 2;
					group.add(gpuRing);
				}
			} else if (graphStyle === 'network' || graphStyle === 'hex') {
				const fillGeo = graphStyle === 'hex' ? unitHexGeo : unitCircleGeo;
				const outlineGeo = graphStyle === 'hex' ? unitHexOutlineGeo : unitCircleOutlineGeo;

				basicFillMat = keepMat(
					new THREE.MeshBasicMaterial({
						color: color.clone(),
						transparent: true,
						opacity: 0.92,
						side: THREE.DoubleSide,
					}),
				);
				pickMesh = new THREE.Mesh(fillGeo, basicFillMat);
				visualGroup.add(pickMesh);

				outlineMat = keepMat(
					new THREE.MeshBasicMaterial({
						color: brightColor.clone(),
						transparent: true,
						opacity: 0.95,
						side: THREE.DoubleSide,
					}),
				);
				outlineMesh = new THREE.Mesh(outlineGeo, outlineMat);
				visualGroup.add(outlineMesh);
			} else if (graphStyle === 'wire') {
				basicFillMat = keepMat(
					new THREE.MeshBasicMaterial({
						color: color.clone(),
						transparent: true,
						opacity: 0.16,
						depthWrite: false,
					}),
				);
				pickMesh = new THREE.Mesh(unitIcoSolidGeo, basicFillMat);
				visualGroup.add(pickMesh);

				wireLineMat = keepMat(
					new THREE.LineBasicMaterial({
						color: brightColor.clone(),
						transparent: true,
						opacity: 0.9,
					}),
				);
				const wireLines = new THREE.LineSegments(unitIcoEdgesGeo, wireLineMat);
				visualGroup.add(wireLines);

				wirePointsMat = keepMat(
					new THREE.PointsMaterial({
						color: brightColor.clone(),
						size: 0.16,
						transparent: true,
						opacity: 0.95,
					}),
				);
				wirePoints = new THREE.Points(unitIcoVertsGeo, wirePointsMat);
				visualGroup.add(wirePoints);
			} else {
				// blocks: stacked rounded slabs (1 per GPU, max 4)
				blockBodyMat = keepMat(
					new THREE.MeshStandardMaterial({
						color: '#1e2026',
						emissive: color.clone(),
						emissiveIntensity: 0.14,
						roughness: 0.36,
						metalness: 0.5,
						transparent: true,
						opacity: 1,
					}),
				);
				const totalH = slabCount * SLAB_H + (slabCount - 1) * SLAB_GAP;
				for (let i = 0; i < slabCount; i++) {
					const y = -totalH / 2 + SLAB_H / 2 + i * (SLAB_H + SLAB_GAP);
					const slab = new THREE.Mesh(blockSlabGeo, blockBodyMat);
					slab.position.y = y;
					visualGroup.add(slab);

					const ledMat = keepMat(
						new THREE.MeshBasicMaterial({
							color: brightColor.clone(),
							transparent: true,
							opacity: 0.95,
						}),
					);
					blockLedMats.push(ledMat);
					const led = new THREE.Mesh(blockLedGeo, ledMat);
					led.position.set(0, y, SLAB_D / 2 + 0.02);
					visualGroup.add(led);
				}

				const hitMat = keepMat(
					new THREE.MeshBasicMaterial({
						transparent: true,
						opacity: 0,
						depthWrite: false,
					}),
				);
				pickMesh = new THREE.Mesh(blockHitGeo, hitMat);
				pickMesh.scale.set(SLAB_W + 0.16, Math.max(0.45, totalH + 0.14), SLAB_D + 0.16);
				visualGroup.add(pickMesh);
			}

			pickMesh.userData = { kind: 'node', nodeId: node.node_id };

			const selectMat = keepMat(
				new THREE.MeshBasicMaterial({
					color: '#fff203',
					transparent: true,
					opacity: 0.85,
					side: THREE.DoubleSide,
				}),
			);
			const selectRing = new THREE.Mesh(selectRingGeo, selectMat);
			selectRing.visible = false;
			group.add(selectRing);

			const arcGeo = new THREE.RingGeometry(1.18, 1.32, graphStyle === 'hex' ? 6 : 32, 1, Math.PI / 2, 0.01);
			if (graphStyle === 'hex') arcGeo.rotateZ(Math.PI / 6);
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

			// Node name label underneath each node for non-orbit styles
			let labelSprite: THREE.Sprite | null = null;
			let labelMat: THREE.SpriteMaterial | null = null;
			let labelTexture: THREE.CanvasTexture | null = null;
			if (styleCfg.showNodeLabels) {
				labelTexture = createNodeLabelTexture(node.name);
				labelMat = new THREE.SpriteMaterial({
					map: labelTexture,
					transparent: true,
					depthTest: false,
					depthWrite: false,
				});
				labelSprite = new THREE.Sprite(labelMat);
				labelSprite.renderOrder = 25;
				labelSprite.scale.set(2.3, 0.52, 1);
				group.add(labelSprite);
			}

			nodesGroup.add(group);

			const linePositions = new Float32Array(6);
			const lineGeo = new THREE.BufferGeometry();
			lineGeo.setAttribute('position', new THREE.BufferAttribute(linePositions, 3));
			const lineMaterial = new THREE.LineBasicMaterial({
				color: phaseColor.clone(),
				transparent: true,
				opacity: 0.5,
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

			return {
				nodeId: node.node_id,
				node,
				status,
				phase: null,
				progressRatio: null,
				layout,
				slabCount,
				group,
				visualGroup,
				pickMesh,
				sphereMat,
				basicFillMat,
				outlineMat,
				outlineMesh,
				wireLineMat,
				wirePointsMat,
				wirePoints,
				blockBodyMat,
				blockLedMats,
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
				labelSprite,
				labelMat,
				labelTexture,
				labelText: node.name,
				disposableMaterials,
				currentColor: color.clone(),
				brightColor: brightColor.clone(),
				phaseColor: phaseColor.clone(),
				animation: getPhaseAnimationState(status, { phase: null, current: 0, total: 0 }, false),
			};
		}

		function syncScene() {
			const rawNodes = nodesRef.current.filter((n) => !isLocalGpuNode(n));
			const jobs = runningJobsRef.current;
			const reduced = reducedMotionRef.current;
			const selId = selectedNodeIdRef.current;

			canvas.setAttribute('aria-label', buildGraphAriaLabel(rawNodes));
			if (centerLocalRing) {
				centerLocalRing.visible = localGpuCountRef.current > 0;
			}

			const layouts = computeOrbitLayouts(rawNodes, graphStyle);
			rebuildRings(layouts);

			const activeIds = new Set(rawNodes.map((n) => n.node_id));
			for (const [id, vis] of visuals.entries()) {
				if (!activeIds.has(id)) {
					disposeVisual(vis);
					visuals.delete(id);
				}
			}

			clickableMeshes.length = 0;
			clickableMeshes.push(centerPickMesh);

			for (const node of rawNodes) {
				const layout = layouts.get(node.node_id);
				if (!layout) continue;

				const status = getNodeStatus(node);
				const progress = resolveNodePhase(node, jobs);
				const animation = getPhaseAnimationState(status, progress, reduced);
				const color = getStatusColor(status);
				const brightColor = color.clone().lerp(WHITE, 0.42);
				const phaseColor = getPhaseColor(progress.phase, color);
				const gpuCount = getNodeGpuCount(node);
				const slabCount = getBlockSlabCount(gpuCount);

				let vis = visuals.get(node.node_id);
				// Rebuild blocks visual if GPU slab count changed
				if (vis && graphStyle === 'blocks' && vis.slabCount !== slabCount) {
					disposeVisual(vis);
					visuals.delete(node.node_id);
					vis = undefined;
				}

				if (!vis) {
					vis = buildNodeVisual(node, layout, status, color, brightColor, phaseColor, gpuCount, slabCount);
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
				vis.animation = animation;

				// Refresh node label sprite only if the node's display name changed
				if (vis.labelSprite && vis.labelMat && vis.labelText !== node.name) {
					vis.labelTexture?.dispose();
					const nextTex = createNodeLabelTexture(node.name);
					vis.labelTexture = nextTex;
					vis.labelMat.map = nextTex;
					vis.labelMat.needsUpdate = true;
					vis.labelText = node.name;
				}

				// Apply base visual styling per style
				if (graphStyle === 'blocks') {
					const totalH = vis.slabCount * SLAB_H + (vis.slabCount - 1) * SLAB_GAP;
					vis.visualGroup.scale.setScalar(1);
					if (vis.blockBodyMat) {
						vis.blockBodyMat.emissive.copy(color);
						vis.blockBodyMat.opacity = animation.dimFactor;
						vis.blockBodyMat.emissiveIntensity = status === 'offline' ? 0.04 : status === 'paused' ? 0.09 : 0.16;
					}
					for (const ledMat of vis.blockLedMats) {
						ledMat.color.copy(status === 'offline' ? color : brightColor);
						ledMat.opacity = status === 'offline' ? 0.35 : 0.95;
					}
					if (vis.labelSprite) {
						vis.labelSprite.position.set(0, -(totalH / 2 + 0.62), 0);
					}
					vis.selectRing.scale.setScalar(0.84);
				} else {
					vis.visualGroup.scale.setScalar(layout.radius);
					if (vis.sphereMat) {
						vis.sphereMat.color.copy(color);
						vis.sphereMat.emissive.copy(color);
						vis.sphereMat.opacity = animation.dimFactor;
						vis.sphereMat.emissiveIntensity = status === 'offline' ? 0.08 : status === 'paused' ? 0.16 : 0.35;
					}
					if (vis.haloMaterial && vis.halo) {
						vis.haloMaterial.color.copy(color);
						vis.haloMaterial.opacity = status === 'offline' ? 0.08 : status === 'paused' ? 0.18 : 0.42;
						vis.halo.scale.setScalar(layout.radius * 3.4);
					}
					if (vis.gpuRing) {
						vis.gpuRing.scale.setScalar(layout.radius);
						(vis.gpuRing.material as THREE.MeshBasicMaterial).color.copy(color);
					}
					if (vis.basicFillMat) {
						vis.basicFillMat.color.copy(color);
						vis.basicFillMat.opacity =
							graphStyle === 'wire'
								? status === 'offline'
									? 0.06
									: 0.16
								: status === 'offline'
									? 0.38
									: status === 'paused'
										? 0.68
										: 0.92;
					}
					if (vis.outlineMat) {
						vis.outlineMat.color.copy(status === 'offline' ? color : brightColor);
						vis.outlineMat.opacity = status === 'offline' ? 0.38 : 0.95;
					}
					if (vis.wireLineMat) {
						vis.wireLineMat.color.copy(status === 'offline' ? color : brightColor);
						vis.wireLineMat.opacity = status === 'offline' ? 0.35 : 0.9;
					}
					if (vis.wirePointsMat) {
						vis.wirePointsMat.color.copy(status === 'offline' ? color : brightColor);
						vis.wirePointsMat.opacity = status === 'offline' ? 0.35 : 0.95;
					}
					if (vis.labelSprite) {
						vis.labelSprite.position.set(0, -(layout.radius * 1.28 + 0.42), 0);
					}
					vis.selectRing.scale.setScalar(layout.radius);
				}

				vis.selectRing.visible = selId === node.node_id;

				// Progress arc around node when determinate progress is known
				if (animation.progressRatio !== null && animation.lineActive) {
					const arcAngle = Math.max(0.08, animation.progressRatio * Math.PI * 2);
					vis.progressArc.geometry.dispose();
					const arcGeo = new THREE.RingGeometry(1.22, 1.32, graphStyle === 'hex' ? 6 : 32, 1, Math.PI / 2, -arcAngle);
					if (graphStyle === 'hex') arcGeo.rotateZ(Math.PI / 6);
					vis.progressArc.geometry = arcGeo;
					vis.progressArc.scale.setScalar(graphStyle === 'blocks' ? 0.82 : layout.radius);
					(vis.progressArc.material as THREE.MeshBasicMaterial).color.copy(phaseColor);
					vis.progressArc.visible = true;
				} else {
					vis.progressArc.visible = false;
				}

				// Edge visibility: orbit shows only during transfers; other styles always show faint edges
				const showEdge = styleCfg.showIdleEdges || animation.lineActive;
				vis.line.visible = showEdge;
				if (animation.lineActive) {
					vis.lineMaterial.color.copy(phaseColor);
					vis.lineMaterial.opacity = animation.flowDirection === 'none' ? 0.68 : 0.6;
				} else {
					vis.lineMaterial.color.copy(color);
					vis.lineMaterial.opacity = status === 'offline' ? 0.08 : styleCfg.idleEdgeOpacity;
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
		const tmpQuat = new THREE.Quaternion();
		const pulseColor = new THREE.Color();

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

			const idleForMs = Date.now() - lastInteractionMs;
			controls.autoRotate = !reduced && idleForMs >= IDLE_ORBIT_DELAY_MS;
			controls.autoRotateSpeed = 0.45;
			controls.update();

			// Centre shape subtle animation / billboarding
			if (centerBillboardGroup) {
				centerBillboardGroup.quaternion.copy(camera.quaternion);
			}
			if (centerOrbitMat && centerHaloMat) {
				const centerPulse = reduced ? 0.55 : 0.52 + Math.sin(elapsedSec * 1.4) * 0.1;
				centerOrbitMat.emissiveIntensity = centerPulse;
				centerHaloMat.opacity = reduced ? 0.5 : 0.48 + Math.sin(elapsedSec * 1.4) * 0.1;
			}
			if (centerLocalRing && !reduced) {
				centerLocalRing.rotation.z += dt * 0.22;
			}
			if (centerWireGroup && !reduced) {
				centerWireGroup.rotation.y += dt * 0.16;
				centerWireGroup.rotation.x += dt * 0.08;
			}
			if (centerWireSolidMat) {
				centerWireSolidMat.opacity = reduced ? 0.22 : 0.2 + Math.sin(elapsedSec * 1.4) * 0.05;
			}
			if (centerFlatFillMat) {
				pulseColor.copy(centerColor).lerp(WHITE, reduced ? 0 : 0.04 + Math.sin(elapsedSec * 1.4) * 0.04);
				centerFlatFillMat.color.copy(pulseColor);
			}
			if (centerBlockBandMat) {
				centerBlockBandMat.opacity = reduced ? 0.92 : 0.78 + Math.sin(elapsedSec * 1.4) * 0.16;
			}
			if (stars && !reduced) {
				stars.rotation.y += dt * 0.01;
			}

			tmpQuat.copy(camera.quaternion);

			for (const vis of visuals.values()) {
				const speedMult = vis.status === 'offline' ? 0.35 : 1;
				const [x, y, z] = getNodePositionAtTime(vis.layout, elapsedSec, reduced, speedMult);
				vis.group.position.set(x, y, z);

				vis.selectRing.quaternion.copy(tmpQuat);
				vis.progressArc.quaternion.copy(tmpQuat);

				if (styleCfg.billboarded) {
					vis.visualGroup.quaternion.copy(tmpQuat);
				} else if (graphStyle === 'wire' && !reduced) {
					vis.visualGroup.rotation.y = elapsedSec * 0.45 + vis.layout.bobPhase;
					vis.visualGroup.rotation.x = elapsedSec * 0.25 + vis.layout.bobPhase * 0.5;
				} else if (graphStyle === 'blocks') {
					// Face outward gently so the glowing front bezel reads clearly
					vis.visualGroup.lookAt(camera.position.x, y, camera.position.z);
				}

				if (vis.gpuRing && !reduced) {
					vis.gpuRing.rotation.z += dt * 0.35;
				}

				const isHovered = hoveredId === vis.nodeId;
				const hoverScale = isHovered ? 1.2 : 1;
				const pulseWave = vis.animation.pulse
					? 0.5 + 0.5 * Math.sin(elapsedSec * vis.animation.pulseSpeed + vis.layout.bobPhase)
					: 0;

				if (graphStyle === 'blocks') {
					vis.visualGroup.scale.setScalar(hoverScale * (1 + pulseWave * vis.animation.pulseStrength * 0.08));
					if (vis.blockBodyMat) {
						const baseGlow = vis.status === 'offline' ? 0.04 : vis.status === 'paused' ? 0.09 : 0.16;
						vis.blockBodyMat.emissiveIntensity = vis.animation.pulse
							? baseGlow + pulseWave * vis.animation.pulseStrength * 0.65
							: isHovered
								? baseGlow + 0.28
								: baseGlow;
					}
					for (const ledMat of vis.blockLedMats) {
						if (vis.animation.pulse) {
							pulseColor.copy(vis.currentColor).lerp(WHITE, 0.25 + pulseWave * 0.65);
							ledMat.color.copy(pulseColor);
							ledMat.opacity = 0.72 + pulseWave * 0.28;
						} else {
							ledMat.color.copy(vis.status === 'offline' ? vis.currentColor : vis.brightColor);
							ledMat.opacity = vis.status === 'offline' ? 0.35 : isHovered ? 1 : 0.9;
						}
					}
				} else {
					const scalePulse = vis.animation.pulse ? 1 + pulseWave * vis.animation.pulseStrength * 0.09 : 1;
					vis.visualGroup.scale.setScalar(vis.layout.radius * hoverScale * scalePulse);

					if (vis.sphereMat && vis.haloMaterial && vis.halo) {
						if (vis.animation.pulse) {
							vis.sphereMat.emissiveIntensity = 0.32 + pulseWave * vis.animation.pulseStrength * 1.15;
							vis.haloMaterial.opacity = 0.34 + pulseWave * vis.animation.pulseStrength * 0.52;
							vis.halo.scale.setScalar(vis.layout.radius * (3.2 + pulseWave * vis.animation.pulseStrength * 1.1));
						} else {
							const baseGlow = vis.status === 'offline' ? 0.08 : vis.status === 'paused' ? 0.16 : 0.32;
							vis.sphereMat.emissiveIntensity = isHovered ? baseGlow + 0.35 : baseGlow;
							vis.haloMaterial.opacity = isHovered
								? 0.72
								: vis.status === 'offline'
									? 0.08
									: vis.status === 'paused'
										? 0.18
										: 0.38;
							vis.halo.scale.setScalar(vis.layout.radius * (isHovered ? 4.0 : 3.2));
						}
					}

					if (vis.basicFillMat) {
						if (graphStyle === 'wire') {
							const baseOpacity = vis.status === 'offline' ? 0.06 : 0.15;
							vis.basicFillMat.opacity = vis.animation.pulse
								? baseOpacity + pulseWave * vis.animation.pulseStrength * 0.42
								: isHovered
									? baseOpacity + 0.22
									: baseOpacity;
						} else {
							// Unlit flat circle / hex pulse
							if (vis.animation.pulse) {
								pulseColor.copy(vis.currentColor).lerp(WHITE, pulseWave * vis.animation.pulseStrength * 0.48);
								vis.basicFillMat.color.copy(pulseColor);
								vis.basicFillMat.opacity = 0.85 + pulseWave * 0.15;
							} else {
								pulseColor.copy(vis.currentColor).lerp(WHITE, isHovered ? 0.22 : 0);
								vis.basicFillMat.color.copy(pulseColor);
							}
						}
					}

					if (vis.outlineMat) {
						if (vis.animation.pulse) {
							pulseColor.copy(vis.brightColor).lerp(WHITE, pulseWave * 0.55);
							vis.outlineMat.color.copy(pulseColor);
							vis.outlineMat.opacity = 0.8 + pulseWave * 0.2;
						} else {
							vis.outlineMat.color.copy(vis.status === 'offline' ? vis.currentColor : vis.brightColor);
							vis.outlineMat.opacity = isHovered ? 1 : vis.status === 'offline' ? 0.38 : 0.9;
						}
					}

					if (vis.wireLineMat) {
						if (vis.animation.pulse) {
							pulseColor.copy(vis.brightColor).lerp(WHITE, pulseWave * 0.5);
							vis.wireLineMat.color.copy(pulseColor);
							vis.wireLineMat.opacity = 0.78 + pulseWave * 0.22;
						} else {
							vis.wireLineMat.color.copy(vis.status === 'offline' ? vis.currentColor : vis.brightColor);
							vis.wireLineMat.opacity = isHovered ? 1 : vis.status === 'offline' ? 0.35 : 0.88;
						}
					}

					if (vis.wirePointsMat) {
						vis.wirePointsMat.size = vis.animation.pulse ? 0.15 + pulseWave * 0.1 : isHovered ? 0.22 : 0.15;
					}
				}

				// Edge position (always updated when visible)
				if (vis.line.visible) {
					vis.linePositions[0] = 0;
					vis.linePositions[1] = 0;
					vis.linePositions[2] = 0;
					vis.linePositions[3] = x;
					vis.linePositions[4] = y;
					vis.linePositions[5] = z;
					vis.line.geometry.attributes.position.needsUpdate = true;
				}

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

			for (const geo of disposableSharedGeos) geo.dispose();
			for (const mat of disposableSharedMats) mat.dispose();
			glowTexture.dispose();
			centerLabelTexture.dispose();

			renderer.dispose();
			if (canvas.parentNode === host) {
				host.removeChild(canvas);
			}
		};
	}, [graphStyle]);

	const remoteNodes = nodes.filter((n) => !isLocalGpuNode(n));
	const summary = buildGraphAriaLabel(remoteNodes);

	return (
		<div ref={containerRef} className={styles.container} data-graph-summary={summary} data-graph-style={graphStyle}>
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
