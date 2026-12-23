import type { Job } from '@/lib/api';
import type { NodeInfo } from '@/lib/stores/nodes';

export type DemoScenario = 'mixed' | 'idle' | 'downloading' | 'processing' | 'uploading' | 'empty' | 'crowd';

function makeSchedule() {
	return { enabled: false, start: '00:00', end: '23:59', is_active_now: true };
}

function makeBaseNode(partial: Partial<NodeInfo> & { node_id: string; name: string }): NodeInfo {
	const now = Date.now() / 1000;
	const gpus = partial.gpus ?? [
		{
			index: 0,
			name: 'RTX 4090',
			vram_total_gb: 24,
			vram_free_gb: 14,
			status: partial.status === 'busy' ? 'busy' : 'idle',
			current_job_id: null,
			phase: partial.phase ?? null,
		},
	];
	return {
		host: '10.0.0.10',
		gpus,
		gpu_name: gpus[0]?.name ?? 'RTX 4090',
		vram_total_gb: gpus.reduce((s, g) => s + g.vram_total_gb, 0),
		vram_free_gb: gpus.reduce((s, g) => s + g.vram_free_gb, 0),
		status: 'online',
		current_job_id: null,
		phase: null,
		last_heartbeat: now - 4,
		capabilities: ['cuda'],
		shared_storage: null,
		paused: false,
		schedule: makeSchedule(),
		accepted_types: [],
		org_id: 'demo-org',
		org_name: 'Corridor Demo',
		visibility: 'private',
		can_manage: true,
		version_ok: true,
		version_match: true,
		agent_version: '2.0.0',
		model_compiled: true,
		reputation: {
			score: 92,
			success_rate: 0.99,
			avg_fps: 14.2,
			completed_jobs: 48,
			failed_jobs: 1,
			breakdown: {
				success: { value: 0.99, weight: 45, points: 44 },
				speed: { value: 14.2, weight: 20, points: 17 },
				uptime: { value: 0.96, weight: 25, points: 24 },
				transfer: { download_mbps: 185, upload_mbps: 140, combined_mbps: 162, weight: 10, points: 7 },
			},
		},
		cpu_stats: {
			cpu_percent: 32,
			cpu_count: 16,
			ram_total_gb: 64,
			ram_used_gb: 22.4,
			ram_free_gb: 41.6,
		},
		...partial,
	};
}

function makeDemoJob(id: string, nodeId: string, phase: Job['phase'], phaseCurrent: number, phaseTotal: number): Job {
	return {
		id,
		job_type: 'inference',
		clip_name: `shot_${id}`,
		status: 'running',
		current_frame: phase === 'keying' ? phaseCurrent : 0,
		total_frames: phase === 'keying' ? phaseTotal : 120,
		phase,
		phase_current: phaseCurrent,
		phase_total: phaseTotal,
		error_message: null,
		claimed_by: nodeId,
		started_at: Date.now() / 1000 - 30,
		completed_at: 0,
		duration_seconds: 30,
		fps: 12.4,
		priority: 0,
		shard_group: null,
		shard_index: 0,
		shard_total: 1,
		queue_position: null,
		estimated_wait_seconds: null,
	};
}

/**
 * Dev-only fixture generator for `?demo=1`. Always returns null in production.
 */
export function buildDemoFleet(scenario: DemoScenario): { nodes: NodeInfo[]; runningJobs: Job[]; queuedCount: number } {
	const now = Date.now() / 1000;

	if (scenario === 'empty') {
		return { nodes: [], runningJobs: [], queuedCount: 0 };
	}

	if (scenario === 'crowd') {
		const nodes = Array.from({ length: 52 }, (_, i) => {
			const mod = i % 9;
			const status = mod === 0 || mod === 3 ? 'busy' : mod === 7 ? 'offline' : 'online';
			const phase = mod === 0 ? 'downloading' : mod === 3 ? 'uploading' : null;
			return makeBaseNode({
				node_id: `crowd-${i + 1}`,
				name: `Render-${String(i + 1).padStart(2, '0')}`,
				status,
				phase,
				paused: mod === 6,
				version_ok: mod !== 8,
				version_match: mod !== 8,
				last_heartbeat: mod === 7 ? now - 240 : now - 5,
				reputation: {
					score: 68 + ((i * 7) % 32),
					success_rate: 0.96,
					avg_fps: 10 + (i % 8),
					completed_jobs: 10 + i * 2,
					failed_jobs: i % 3,
				},
				gpus: Array.from({ length: i % 5 === 0 ? 2 : 1 }, (_, gi) => ({
					index: gi,
					name: i % 3 === 0 ? 'RTX A6000' : 'RTX 4090',
					vram_total_gb: i % 3 === 0 ? 48 : 24,
					vram_free_gb: status === 'busy' ? 8 : 22,
					status: status === 'busy' ? 'busy' : 'idle',
					current_job_id: null,
					phase,
				})),
			});
		});
		return { nodes, runningJobs: [], queuedCount: 14 };
	}

	const baseFleet: NodeInfo[] = [
		makeBaseNode({
			node_id: 'ws-apollo',
			name: 'Apollo-4090',
			status: scenario === 'idle' ? 'online' : 'busy',
			phase: scenario === 'downloading' || scenario === 'mixed' ? 'downloading' : scenario === 'processing' ? 'processing' : scenario === 'uploading' ? 'uploading' : null,
			gpus: [
				{ index: 0, name: 'RTX 4090', vram_total_gb: 24, vram_free_gb: scenario === 'idle' ? 22 : 5, status: scenario === 'idle' ? 'idle' : 'busy', current_job_id: null },
			],
			reputation: { score: 97, success_rate: 1, avg_fps: 18.4, completed_jobs: 124, failed_jobs: 0 },
		}),
		makeBaseNode({
			node_id: 'ws-helios',
			name: 'Helios-Quad-A6000',
			status: scenario === 'mixed' || scenario === 'processing' ? 'busy' : 'online',
			phase: scenario === 'mixed' || scenario === 'processing' ? 'processing' : null,
			current_job_id: scenario === 'mixed' ? 'proc-1' : scenario === 'processing' ? 'proc-2' : null,
			schedule: { enabled: true, start: '08:00', end: '22:00', is_active_now: true },
			gpus: [
				{ index: 0, name: 'RTX A6000', vram_total_gb: 48, vram_free_gb: 12, status: scenario === 'mixed' || scenario === 'processing' ? 'busy' : 'idle', current_job_id: scenario === 'mixed' ? 'proc-1' : null, phase: scenario === 'mixed' || scenario === 'processing' ? 'processing' : null },
				{ index: 1, name: 'RTX A6000', vram_total_gb: 48, vram_free_gb: 18, status: scenario === 'mixed' || scenario === 'processing' ? 'busy' : 'idle', current_job_id: null, phase: null },
				{ index: 2, name: 'RTX A6000', vram_total_gb: 48, vram_free_gb: 42, status: 'idle', current_job_id: null, phase: null },
				{ index: 3, name: 'RTX A6000', vram_total_gb: 48, vram_free_gb: 44, status: 'idle', current_job_id: null, phase: null },
			],
			cpu_stats: {
				cpu_percent: 64,
				cpu_count: 64,
				ram_total_gb: 256,
				ram_used_gb: 142.5,
				ram_free_gb: 113.5,
			},
			reputation: {
				score: 94,
				success_rate: 0.98,
				avg_fps: 22.1,
				completed_jobs: 88,
				failed_jobs: 2,
				breakdown: {
					success: { value: 0.98, weight: 45, points: 44 },
					speed: { value: 22.1, weight: 20, points: 19 },
					uptime: { value: 0.94, weight: 25, points: 23 },
					transfer: { download_mbps: 240, upload_mbps: 190, combined_mbps: 215, weight: 10, points: 8 },
				},
			},
		}),
		makeBaseNode({
			node_id: 'ws-titan',
			name: 'Titan-L40S',
			status: scenario === 'mixed' || scenario === 'uploading' ? 'busy' : 'online',
			phase: scenario === 'mixed' || scenario === 'uploading' ? 'uploading' : null,
			current_job_id: scenario === 'mixed' ? 'ul-1' : scenario === 'uploading' ? 'ul-2' : null,
			gpus: [
				{ index: 0, name: 'NVIDIA L40S', vram_total_gb: 48, vram_free_gb: 9, status: scenario === 'mixed' || scenario === 'uploading' ? 'busy' : 'idle', current_job_id: null, phase: scenario === 'mixed' || scenario === 'uploading' ? 'uploading' : null },
			],
			reputation: {
				score: 89,
				success_rate: 0.96,
				avg_fps: 15.8,
				completed_jobs: 64,
				failed_jobs: 3,
				breakdown: {
					success: { value: 0.96, weight: 45, points: 42 },
					speed: { value: 15.8, weight: 20, points: 16 },
					uptime: { value: 0.91, weight: 25, points: 22 },
					transfer: { download_mbps: 210, upload_mbps: 198, combined_mbps: 204, weight: 10, points: 9 },
				},
			},
		}),
		makeBaseNode({
			node_id: 'ws-vega',
			name: 'Vega-3090',
			status: 'online',
			gpus: [
				{ index: 0, name: 'RTX 3090', vram_total_gb: 24, vram_free_gb: 21, status: 'idle', current_job_id: null },
			],
			reputation: { score: 86, success_rate: 0.95, avg_fps: 11.2, completed_jobs: 39, failed_jobs: 2 },
		}),
		makeBaseNode({
			node_id: 'ws-orion',
			name: 'Orion-Studio',
			status: 'online',
			paused: true,
			gpus: [
				{ index: 0, name: 'RTX 4080', vram_total_gb: 16, vram_free_gb: 14, status: 'idle', current_job_id: null },
			],
			reputation: { score: 82, success_rate: 0.93, avg_fps: 12.1, completed_jobs: 21, failed_jobs: 1 },
		}),
		makeBaseNode({
			node_id: 'ws-comet',
			name: 'Comet-Legacy',
			status: 'online',
			version_ok: false,
			version_match: false,
			gpus: [
				{ index: 0, name: 'RTX 3090 Ti', vram_total_gb: 24, vram_free_gb: 22, status: 'idle', current_job_id: null },
			],
			reputation: { score: 74, success_rate: 0.89, avg_fps: 9.7, completed_jobs: 17, failed_jobs: 2 },
		}),
		makeBaseNode({
			node_id: 'ws-nebula',
			name: 'Nebula-Offline',
			status: 'offline',
			last_heartbeat: now - 320,
			gpus: [
				{ index: 0, name: 'RTX 4090', vram_total_gb: 24, vram_free_gb: 24, status: 'idle', current_job_id: null },
			],
			reputation: { score: 79, success_rate: 0.92, avg_fps: 14.0, completed_jobs: 33, failed_jobs: 3 },
		}),
	];

	const runningJobs: Job[] = [];
	if (scenario === 'mixed') {
		runningJobs.push(
			makeDemoJob('dl-1', 'ws-apollo', 'downloading', 62, 100),
			makeDemoJob('proc-1', 'ws-helios', 'first_pass', 18, 30),
			makeDemoJob('ul-1', 'ws-titan', 'uploading', 78, 100),
		);
	} else if (scenario === 'downloading') {
		runningJobs.push(makeDemoJob('dl-1', 'ws-apollo', 'downloading', 64, 100));
	} else if (scenario === 'processing') {
		runningJobs.push(
			makeDemoJob('proc-1', 'ws-apollo', 'keying', 74, 120),
			makeDemoJob('proc-2', 'ws-helios', 'first_pass', 15, 24),
		);
	} else if (scenario === 'uploading') {
		runningJobs.push(
			makeDemoJob('ul-1', 'ws-apollo', 'uploading', 82, 100),
			makeDemoJob('ul-2', 'ws-titan', 'uploading', 44, 100),
		);
	}

	return {
		nodes: baseFleet,
		runningJobs,
		queuedCount: scenario === 'idle' ? 0 : 4,
	};
}
