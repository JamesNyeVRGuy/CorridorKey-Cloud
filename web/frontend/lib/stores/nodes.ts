import { create } from 'zustand';
import { api } from '@/lib/api';

export type NodePhase = 'downloading' | 'processing' | 'uploading' | null;

export interface GPUSlot {
	index: number;
	name: string;
	vram_total_gb: number;
	vram_free_gb: number;
	status: string;
	current_job_id: string | null;
	phase?: NodePhase;
}

export interface NodeSchedule {
	enabled: boolean;
	start: string;
	end: string;
	is_active_now: boolean;
}

export interface ReputationComponent {
	value?: number;
	weight?: number;
	points?: number;
}

export interface ReputationBreakdown {
	success?: ReputationComponent;
	speed?: ReputationComponent;
	uptime?: ReputationComponent;
	transfer?: {
		download_mbps?: number;
		upload_mbps?: number;
		combined_mbps?: number;
		weight?: number;
		points?: number;
	};
	security_penalty?: {
		warnings?: number;
		points?: number;
	};
}

export interface NodeReputation {
	score: number;
	breakdown?: ReputationBreakdown;
	success_rate: number;
	avg_fps: number;
	completed_jobs: number;
	failed_jobs: number;
}

export interface NodeInfo {
	node_id: string;
	name: string;
	host: string;
	gpus: GPUSlot[];
	gpu_name: string;
	vram_total_gb: number;
	vram_free_gb: number;
	status: string;
	current_job_id: string | null;
	phase?: NodePhase;
	last_heartbeat: number;
	capabilities: string[];
	shared_storage: string | null;
	paused: boolean;
	schedule: NodeSchedule;
	accepted_types: string[];
	org_id: string | null;
	org_name?: string;
	visibility: string;
	can_manage?: boolean;
	version_ok?: boolean;
	version_match?: boolean;
	agent_version?: string;
	model_compiled?: boolean;
	reputation?: NodeReputation;
	cpu_stats: {
		cpu_percent: number;
		cpu_count: number;
		ram_total_gb: number;
		ram_used_gb: number;
		ram_free_gb: number;
	} | null;
}

interface NodesState {
	nodes: NodeInfo[];
	loaded: boolean;
	error: string | null;
}

export const useNodes = create<NodesState>(() => ({
	nodes: [],
	loaded: false,
	error: null,
}));

let refreshPending = false;

/** Non-mutating sort: name, then node_id as tiebreaker. */
export function sortNodes(list: NodeInfo[]): NodeInfo[] {
	return [...list].sort((a, b) => a.name.localeCompare(b.name) || a.node_id.localeCompare(b.node_id));
}

export async function refreshNodes() {
	if (refreshPending) return;
	refreshPending = true;
	try {
		const list = await api.nodes.list();
		useNodes.setState({ nodes: sortNodes(list), loaded: true, error: null });
	} catch (e) {
		// A failed poll keeps any loaded data; record the error so pages that
		// have no data yet can still surface it.
		useNodes.setState({ error: e instanceof Error ? e.message : String(e) });
	} finally {
		refreshPending = false;
	}
}

export function updateNodeFromWS(data: NodeInfo) {
	useNodes.setState((state) => {
		const list = state.nodes.slice();
		const idx = list.findIndex((n) => n.node_id === data.node_id);
		if (idx >= 0) {
			list[idx] = data;
		} else {
			list.push(data);
		}
		return { nodes: sortNodes(list) };
	});
}

export function removeNodeFromWS(nodeId: string) {
	useNodes.setState((state) => ({
		nodes: state.nodes.filter((n) => n.node_id !== nodeId),
	}));
}