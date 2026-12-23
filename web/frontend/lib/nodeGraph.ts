/** Pure layout, status, and phase animation helpers for the 3D node viewer. */

export type NodeVisualStatus = 'online' | 'busy' | 'paused' | 'outdated' | 'offline';
export type NodePhase = 'downloading' | 'processing' | 'uploading' | null;
export type FlowDirection = 'out' | 'in' | 'none';
export type GraphStyle = 'orbit' | 'network' | 'hex' | 'wire' | 'blocks';

export interface GraphStyleConfig {
	showStarfield: boolean;
	showOrbitRings: boolean;
	showIdleEdges: boolean;
	showNodeLabels: boolean;
	idleEdgeOpacity: number;
	billboarded: boolean;
}

export interface GraphGpuSlot {
	index: number;
	name: string;
	vram_total_gb: number;
	vram_free_gb: number;
	status?: string;
	current_job_id?: string | null;
	phase?: NodePhase;
}

export interface GraphNodeInput {
	node_id: string;
	name: string;
	status: string;
	paused?: boolean;
	last_heartbeat: number;
	version_ok?: boolean;
	version_match?: boolean;
	gpus?: GraphGpuSlot[];
	gpu_name?: string;
	vram_total_gb: number;
	vram_free_gb: number;
	reputation?: { score: number } | null;
	phase?: NodePhase;
}

export interface RunningJobLike {
	claimed_by: string | null;
	phase?: string | null;
	phase_current?: number;
	phase_total?: number;
}

export interface GraphNodeJobProgress {
	phase: NodePhase;
	current: number;
	total: number;
}

export interface NodeOrbitLayout {
	nodeId: string;
	ringIndex: number;
	ringRadius: number;
	angle: number;
	tiltX: number;
	tiltZ: number;
	orbitSpeed: number;
	radius: number;
	bobPhase: number;
}

export interface NodeAnimationState {
	pulse: boolean;
	pulseSpeed: number;
	pulseStrength: number;
	lineActive: boolean;
	flowDirection: FlowDirection;
	flowSpeed: number;
	progressRatio: number | null;
	dimFactor: number;
}

export interface NodeVramSummary {
	usedGb: number;
	totalGb: number;
	freeGb: number;
	usedPct: number;
}

export const HEARTBEAT_TIMEOUT_SEC = 60;
export const IDLE_ORBIT_DELAY_MS = 8000;
export const CENTER_RADIUS = 1.65;
export const RING_BASE_RADIUS = 5.2;
export const RING_SPACING = 2.9;
export const RING_CAPACITY_BASE = 8;
export const CENTER_COLOR = '#009ADA';

export const GRAPH_STYLES: readonly GraphStyle[] = ['orbit', 'network', 'hex', 'wire', 'blocks'] as const;
export const DEFAULT_GRAPH_STYLE: GraphStyle = 'orbit';

export function parseGraphStyle(raw: string | null | undefined): GraphStyle {
	if (!raw) return DEFAULT_GRAPH_STYLE;
	const normalized = raw.trim().toLowerCase();
	if ((GRAPH_STYLES as readonly string[]).includes(normalized)) {
		return normalized as GraphStyle;
	}
	return DEFAULT_GRAPH_STYLE;
}

export function getGraphStyleConfig(style: GraphStyle): GraphStyleConfig {
	if (style === 'orbit') {
		return {
			showStarfield: true,
			showOrbitRings: true,
			showIdleEdges: false,
			showNodeLabels: false,
			idleEdgeOpacity: 0,
			billboarded: false,
		};
	}
	return {
		showStarfield: false,
		showOrbitRings: false,
		showIdleEdges: true,
		showNodeLabels: true,
		idleEdgeOpacity: style === 'network' ? 0.18 : 0.16,
		billboarded: style === 'network' || style === 'hex',
	};
}

export const STATUS_COLOR_VAR: Record<NodeVisualStatus, string> = {
	online: '--state-complete',
	busy: '--accent',
	paused: '--state-queued',
	outdated: '--state-error',
	offline: '--text-tertiary',
};

export const STATUS_COLOR_FALLBACK: Record<NodeVisualStatus, string> = {
	online: '#5dd879',
	busy: '#fff203',
	paused: '#90a4ae',
	outdated: '#ff5252',
	offline: '#939288',
};

export const PHASE_COLOR_VAR: Record<Exclude<NodePhase, null>, string> = {
	downloading: '--secondary',
	processing: '--accent',
	uploading: '--progress-uploading',
};

export const PHASE_COLOR_FALLBACK: Record<Exclude<NodePhase, null>, string> = {
	downloading: '#009ADA',
	processing: '#fff203',
	uploading: '#2bb8f5',
};

export const PHASE_LABEL: Record<Exclude<NodePhase, null>, string> = {
	downloading: 'Downloading inputs',
	processing: 'Processing',
	uploading: 'Uploading results',
};

/** FNV-1a 32-bit hash for stable per-node layout seeds. */
export function hashNodeId(nodeId: string): number {
	let hash = 0x811c9dc5;
	for (let i = 0; i < nodeId.length; i++) {
		hash ^= nodeId.charCodeAt(i);
		hash = Math.imul(hash, 0x01000193);
	}
	return hash >>> 0;
}

export function isLocalGpuNode(node: { node_id?: string | null; claimed_by?: string | null }): boolean {
	return node.node_id === 'local' || node.claimed_by === 'local';
}

export function getNodeStatus(node: GraphNodeInput, nowSec: number = Date.now() / 1000): NodeVisualStatus {
	if (node.status === 'offline' || nowSec - node.last_heartbeat >= HEARTBEAT_TIMEOUT_SEC) {
		return 'offline';
	}
	if (node.version_match === false || node.version_ok === false) {
		return 'outdated';
	}
	if (node.status === 'busy') {
		return 'busy';
	}
	if (node.paused) {
		return 'paused';
	}
	return 'online';
}

export function getNodeStatusLabel(status: NodeVisualStatus): string {
	switch (status) {
		case 'online':
			return 'Online';
		case 'busy':
			return 'Busy';
		case 'paused':
			return 'Paused';
		case 'outdated':
			return 'Outdated';
		case 'offline':
			return 'Offline';
	}
}

export function normalizeJobPhase(rawPhase: string | null | undefined): NodePhase {
	if (rawPhase === 'downloading') return 'downloading';
	if (rawPhase === 'uploading') return 'uploading';
	if (rawPhase === 'first_pass' || rawPhase === 'keying' || rawPhase === 'processing') return 'processing';
	return null;
}

export function resolveNodePhase(
	node: GraphNodeInput,
	runningJobs: RunningJobLike[] = [],
): GraphNodeJobProgress {
	if (isLocalGpuNode(node)) {
		return { phase: null, current: 0, total: 0 };
	}

	const matchedJob = runningJobs.find(
		(job) =>
			job.claimed_by !== null &&
			job.claimed_by !== 'local' &&
			(job.claimed_by === node.node_id || job.claimed_by === node.name),
	);

	if (matchedJob) {
		const normalized = normalizeJobPhase(matchedJob.phase) ?? 'processing';
		return {
			phase: normalized,
			current: Math.max(0, matchedJob.phase_current ?? 0),
			total: Math.max(0, matchedJob.phase_total ?? 0),
		};
	}

	const nodePhase = normalizeJobPhase(node.phase);
	if (nodePhase) {
		return { phase: nodePhase, current: 0, total: 0 };
	}

	const slotPhase = node.gpus?.map((g) => normalizeJobPhase(g.phase)).find((p) => p !== null) ?? null;
	if (slotPhase) {
		return { phase: slotPhase, current: 0, total: 0 };
	}

	if (node.status === 'busy') {
		return { phase: 'processing', current: 0, total: 0 };
	}

	return { phase: null, current: 0, total: 0 };
}

export function getNodeGpuCount(node: GraphNodeInput): number {
	if (node.gpus && node.gpus.length > 0) return node.gpus.length;
	return node.gpu_name ? 1 : 0;
}

export function getNodeVramSummary(node: GraphNodeInput): NodeVramSummary {
	let totalGb = 0;
	let freeGb = 0;
	if (node.gpus && node.gpus.length > 0) {
		for (const gpu of node.gpus) {
			totalGb += Math.max(0, gpu.vram_total_gb || 0);
			freeGb += Math.max(0, gpu.vram_free_gb || 0);
		}
	} else {
		totalGb = Math.max(0, node.vram_total_gb || 0);
		freeGb = Math.max(0, node.vram_free_gb || 0);
	}
	const clampedFree = Math.min(totalGb, freeGb);
	const usedGb = Math.max(0, totalGb - clampedFree);
	const usedPct = totalGb > 0 ? Math.min(100, (usedGb / totalGb) * 100) : 0;
	return { usedGb, totalGb, freeGb: clampedFree, usedPct };
}

export function getNodeSphereRadius(gpuCount: number): number {
	const extra = Math.min(4, Math.max(0, gpuCount - 1));
	return Number((0.44 + extra * 0.09).toFixed(3));
}

/** Wider GPU-count radius scaling for flat graph nodes (1 GPU small, 4+ clearly larger). */
export function getNetworkNodeRadius(gpuCount: number): number {
	const clamped = Math.min(4, Math.max(1, gpuCount || 1));
	return Number((0.36 + (clamped - 1) * 0.18).toFixed(3));
}

/** Total-VRAM radius scaling for hex nodes (8 GB small to 96+ GB large, clamped). */
export function getHexNodeRadius(totalVramGb: number): number {
	const minVram = 8;
	const maxVram = 96;
	const clamped = Math.min(maxVram, Math.max(minVram, totalVramGb || 0));
	const t = (clamped - minVram) / (maxVram - minVram);
	return Number((0.34 + t * 0.54).toFixed(3));
}

/** Slab count for server-block nodes (one slab per GPU, max 4 shown). */
export function getBlockSlabCount(gpuCount: number): number {
	return Math.min(4, Math.max(1, Math.round(gpuCount || 1)));
}

export function getNodeRadiusForStyle(style: GraphStyle, gpuCount: number, totalVramGb: number): number {
	switch (style) {
		case 'network':
		case 'wire':
			return getNetworkNodeRadius(gpuCount);
		case 'hex':
			return getHexNodeRadius(totalVramGb);
		case 'blocks':
		case 'orbit':
			return getNodeSphereRadius(gpuCount);
	}
}

function ringCapacity(ringIndex: number): number {
	return RING_CAPACITY_BASE + ringIndex * 4;
}

/** Stable ring tilt presets so multi-ring fleets read cleanly in 3D. */
export function getRingTilt(ringIndex: number): { tiltX: number; tiltZ: number } {
	const tilts: Array<{ tiltX: number; tiltZ: number }> = [
		{ tiltX: 0.24, tiltZ: -0.1 },
		{ tiltX: -0.28, tiltZ: 0.18 },
		{ tiltX: 0.16, tiltZ: 0.26 },
		{ tiltX: -0.18, tiltZ: -0.24 },
	];
	return tilts[ringIndex % tilts.length];
}

/**
 * Compute deterministic, non-overlapping orbital layouts for orbiting nodes.
 * Excludes any local server GPU entry (`node_id === "local"`).
 */
export function computeOrbitLayouts(
	nodes: GraphNodeInput[],
	style: GraphStyle = DEFAULT_GRAPH_STYLE,
): Map<string, NodeOrbitLayout> {
	const remoteNodes = nodes.filter((n) => !isLocalGpuNode(n));
	const ordered = [...remoteNodes].sort((a, b) => {
		const ha = hashNodeId(a.node_id);
		const hb = hashNodeId(b.node_id);
		if (ha !== hb) return ha - hb;
		return a.node_id.localeCompare(b.node_id);
	});

	const layouts = new Map<string, NodeOrbitLayout>();
	let cursor = 0;
	let ringIndex = 0;

	while (cursor < ordered.length) {
		const cap = ringCapacity(ringIndex);
		const slice = ordered.slice(cursor, cursor + cap);
		const baseRadius = RING_BASE_RADIUS + ringIndex * RING_SPACING;
		const { tiltX, tiltZ } = getRingTilt(ringIndex);
		const direction = ringIndex % 2 === 0 ? 1 : -1;
		const baseSpeed = direction * (0.09 / (1 + ringIndex * 0.35));
		const phaseOffset = (ringIndex * Math.PI) / 5;

		slice.forEach((node, slotIndex) => {
			const h = hashNodeId(node.node_id);
			const jitterR = (((h & 0xff) / 255) - 0.5) * 0.35;
			const bobPhase = ((h >>> 8) & 0xff) / 255 * Math.PI * 2;
			const angle = phaseOffset + (slotIndex / slice.length) * Math.PI * 2;
			const gpuCount = getNodeGpuCount(node);
			const vram = getNodeVramSummary(node);
			layouts.set(node.node_id, {
				nodeId: node.node_id,
				ringIndex,
				ringRadius: baseRadius + jitterR,
				angle,
				tiltX,
				tiltZ,
				orbitSpeed: baseSpeed,
				radius: getNodeRadiusForStyle(style, gpuCount, vram.totalGb),
				bobPhase,
			});
		});

		cursor += slice.length;
		ringIndex += 1;
	}

	return layouts;
}

export function getNodePositionAtTime(
	layout: NodeOrbitLayout,
	elapsedSec: number,
	reducedMotion: boolean,
	speedMultiplier: number = 1,
): [number, number, number] {
	const t = reducedMotion ? 0 : elapsedSec;
	const theta = layout.angle + t * layout.orbitSpeed * speedMultiplier;
	const x0 = Math.cos(theta) * layout.ringRadius;
	const z0 = Math.sin(theta) * layout.ringRadius;
	const y0 = reducedMotion ? 0 : Math.sin(t * 0.9 + layout.bobPhase) * 0.14;

	// Rotate around X by tiltX
	const cosX = Math.cos(layout.tiltX);
	const sinX = Math.sin(layout.tiltX);
	const y1 = y0 * cosX - z0 * sinX;
	const z1 = y0 * sinX + z0 * cosX;

	// Rotate around Z by tiltZ
	const cosZ = Math.cos(layout.tiltZ);
	const sinZ = Math.sin(layout.tiltZ);
	const x2 = x0 * cosZ - y1 * sinZ;
	const y2 = x0 * sinZ + y1 * cosZ;

	return [x2, y2, z1];
}

export function getPhaseAnimationState(
	status: NodeVisualStatus,
	progress: GraphNodeJobProgress,
	reducedMotion: boolean,
): NodeAnimationState {
	if (status === 'offline') {
		return {
			pulse: false,
			pulseSpeed: 0,
			pulseStrength: 0,
			lineActive: false,
			flowDirection: 'none',
			flowSpeed: 0,
			progressRatio: null,
			dimFactor: 0.42,
		};
	}

	const progressRatio =
		progress.total > 0 ? Math.max(0, Math.min(1, progress.current / progress.total)) : null;

	const phase = progress.phase;
	const isBusy = status === 'busy' || phase !== null;

	if (phase === 'downloading') {
		return {
			pulse: !reducedMotion,
			pulseSpeed: reducedMotion ? 0 : 2.1,
			pulseStrength: reducedMotion ? 0 : 0.25,
			lineActive: true,
			flowDirection: 'out',
			flowSpeed: reducedMotion ? 0 : progressRatio !== null ? 0.55 + progressRatio * 0.65 : 0.72,
			progressRatio,
			dimFactor: 1,
		};
	}

	if (phase === 'uploading') {
		return {
			pulse: !reducedMotion,
			pulseSpeed: reducedMotion ? 0 : 2.1,
			pulseStrength: reducedMotion ? 0 : 0.25,
			lineActive: true,
			flowDirection: 'in',
			flowSpeed: reducedMotion ? 0 : progressRatio !== null ? 0.55 + progressRatio * 0.65 : 0.72,
			progressRatio,
			dimFactor: 1,
		};
	}

	if (phase === 'processing' || isBusy) {
		return {
			pulse: !reducedMotion,
			pulseSpeed: reducedMotion ? 0 : 3.4,
			pulseStrength: reducedMotion ? 0 : 0.75,
			lineActive: true,
			flowDirection: 'none',
			flowSpeed: 0,
			progressRatio,
			dimFactor: 1,
		};
	}

	return {
		pulse: false,
		pulseSpeed: 0,
		pulseStrength: 0,
		lineActive: false,
		flowDirection: 'none',
		flowSpeed: 0,
		progressRatio: null,
		dimFactor: status === 'paused' ? 0.75 : 1,
	};
}

export function buildGraphAriaLabel(nodes: GraphNodeInput[], nowSec: number = Date.now() / 1000): string {
	const remote = nodes.filter((n) => !isLocalGpuNode(n));
	let online = 0;
	let busy = 0;
	for (const node of remote) {
		const st = getNodeStatus(node, nowSec);
		if (st !== 'offline') online += 1;
		if (st === 'busy') busy += 1;
	}
	return `Render farm 3D graph: ${online} nodes online, ${busy} busy, ${remote.length} total`;
}
