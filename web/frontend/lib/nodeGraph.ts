/** Pure layout, status, phase, and sizing helpers for the wireframe 3D node viewer. */

export type NodeVisualStatus = 'online' | 'busy' | 'paused' | 'outdated' | 'offline';
export type NodePhase = 'downloading' | 'processing' | 'uploading' | null;
export type FlowDirection = 'out' | 'in' | 'none';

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
	current_job_id?: string | null;
	reputation?: { score: number } | null;
	phase?: NodePhase;
}

export interface RunningJobLike {
	id?: string;
	clip_name?: string;
	claimed_by: string | null;
	phase?: string | null;
	phase_current?: number;
	phase_total?: number;
	current_frame?: number;
	total_frames?: number;
}

export interface GraphNodeJobProgress {
	phase: NodePhase;
	current: number;
	total: number;
}

export interface NodeActivityDetail {
	phase: NodePhase;
	label: string;
	current: number;
	total: number;
	progressRatio: number | null;
	clipName: string | null;
	jobId: string | null;
}

export interface NodeOrbitLayout {
	nodeId: string;
	ringIndex: number;
	ringRadius: number;
	angle: number;
	tiltX: number;
	tiltZ: number;
	orbitSpeed: number;
	scale: number;
	unitCount: number;
	ledCount: number;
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

export interface PanelViewOffset {
	offsetX: number;
	offsetY: number;
}

export const HEARTBEAT_TIMEOUT_SEC = 60;
export const IDLE_ORBIT_DELAY_MS = 8000;
export const PANEL_BREAKPOINT_PX = 768;
export const PANEL_MAX_WIDTH_PX = 360;
export const PANEL_RIGHT_MARGIN_PX = 12;
export const CENTER_RADIUS = 1.65;
export const RING_BASE_RADIUS = 5.6;
export const RING_SPACING = 3.2;
export const RING_CAPACITY_BASE = 8;
export const CENTER_COLOR = '#009ADA';
export const IDLE_EDGE_OPACITY = 0.16;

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

function findMatchedRunningJob(node: GraphNodeInput, runningJobs: RunningJobLike[] = []): RunningJobLike | null {
	if (isLocalGpuNode(node)) return null;
	return (
		runningJobs.find(
			(job) =>
				job.claimed_by !== null &&
				job.claimed_by !== 'local' &&
				(job.claimed_by === node.node_id || job.claimed_by === node.name),
		) ?? null
	);
}

export function resolveNodePhase(
	node: GraphNodeInput,
	runningJobs: RunningJobLike[] = [],
): GraphNodeJobProgress {
	if (isLocalGpuNode(node)) {
		return { phase: null, current: 0, total: 0 };
	}

	const matchedJob = findMatchedRunningJob(node, runningJobs);
	if (matchedJob) {
		const normalized = normalizeJobPhase(matchedJob.phase) ?? 'processing';
		const useFrames =
			normalized === 'processing' &&
			(matchedJob.phase_total ?? 0) === 0 &&
			(matchedJob.total_frames ?? 0) > 0;
		return {
			phase: normalized,
			current: Math.max(0, useFrames ? (matchedJob.current_frame ?? 0) : (matchedJob.phase_current ?? 0)),
			total: Math.max(0, useFrames ? (matchedJob.total_frames ?? 0) : (matchedJob.phase_total ?? 0)),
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

/** Build activity details for the side panel without exposing masked foreign job data. */
export function resolveNodeActivity(
	node: GraphNodeInput,
	runningJobs: RunningJobLike[] = [],
): NodeActivityDetail {
	const matchedJob = findMatchedRunningJob(node, runningJobs);
	const progress = resolveNodePhase(node, runningJobs);
	const progressRatio =
		progress.total > 0 ? Math.max(0, Math.min(1, progress.current / progress.total)) : null;

	const label = progress.phase ? PHASE_LABEL[progress.phase] : 'Idle';
	const clipName = matchedJob?.clip_name ? matchedJob.clip_name : null;
	const jobId = node.current_job_id || matchedJob?.id || null;

	return {
		phase: progress.phase,
		label,
		current: progress.current,
		total: progress.total,
		progressRatio,
		clipName,
		jobId,
	};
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

/** Stacked rack-server units: 1 unit per 2 GPUs, clamped to 1..3. */
export function getServerUnitCount(gpuCount: number): number {
	return Math.min(3, Math.max(1, Math.ceil((gpuCount || 1) / 2)));
}

/** Front-panel LED count: 1 LED per GPU, clamped to 1..8. */
export function getServerLedCount(gpuCount: number): number {
	return Math.min(8, Math.max(1, Math.round(gpuCount || 1)));
}

/** Overall wireframe server scale so multi-GPU nodes visibly grow. */
export function getServerScale(gpuCount: number): number {
	const extra = Math.min(5, Math.max(0, (gpuCount || 1) - 1));
	return Number((0.68 + extra * 0.08).toFixed(3));
}

/** Distribute LED count evenly across stacked rack units (bottom to top). */
export function distributeLedsAcrossUnits(ledCount: number, unitCount: number): number[] {
	const units = Math.max(1, unitCount);
	const total = Math.max(0, ledCount);
	const base = Math.floor(total / units);
	let rem = total % units;
	return Array.from({ length: units }, () => {
		const take = base + (rem > 0 ? 1 : 0);
		if (rem > 0) rem -= 1;
		return take;
	});
}

export function formatRelativeHeartbeat(lastHeartbeatSec: number, nowSec: number = Date.now() / 1000): string {
	if (!lastHeartbeatSec || lastHeartbeatSec <= 0) return 'Never';
	const delta = Math.max(0, Math.floor(nowSec - lastHeartbeatSec));
	if (delta < 5) return 'Just now';
	if (delta < 60) return `${delta}s ago`;
	if (delta < 3600) return `${Math.floor(delta / 60)}m ago`;
	if (delta < 86400) return `${Math.floor(delta / 3600)}h ago`;
	return `${Math.floor(delta / 86400)}d ago`;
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
export function computeOrbitLayouts(nodes: GraphNodeInput[]): Map<string, NodeOrbitLayout> {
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
			const jitterR = ((h & 0xff) / 255 - 0.5) * 0.35;
			const bobPhase = (((h >>> 8) & 0xff) / 255) * Math.PI * 2;
			const angle = phaseOffset + (slotIndex / slice.length) * Math.PI * 2;
			const gpuCount = getNodeGpuCount(node);
			layouts.set(node.node_id, {
				nodeId: node.node_id,
				ringIndex,
				ringRadius: baseRadius + jitterR,
				angle,
				tiltX,
				tiltZ,
				orbitSpeed: baseSpeed,
				scale: getServerScale(gpuCount),
				unitCount: getServerUnitCount(gpuCount),
				ledCount: getServerLedCount(gpuCount),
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

	const cosX = Math.cos(layout.tiltX);
	const sinX = Math.sin(layout.tiltX);
	const y1 = y0 * cosX - z0 * sinX;
	const z1 = y0 * sinX + z0 * cosX;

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

/** View offset that keeps the hub centred in the canvas area left of the detail panel. */
export function computePanelViewOffset(
	width: number,
	height: number,
	panelOpenFactor: number,
): PanelViewOffset {
	void height;
	if (width <= PANEL_BREAKPOINT_PX || panelOpenFactor <= 0) {
		return { offsetX: 0, offsetY: 0 };
	}
	const panelWidth = Math.min(PANEL_MAX_WIDTH_PX, width - PANEL_RIGHT_MARGIN_PX * 2);
	return {
		offsetX: ((panelWidth + PANEL_RIGHT_MARGIN_PX) / 2) * panelOpenFactor,
		offsetY: 0,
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

/** Released nodes report a version (2.0.0), other builds a commit, which is shortened. */
export function formatAgentVersion(version: string | undefined): string {
	if (!version) return '—';
	return version.includes('.') ? version : version.substring(0, 8);
}
