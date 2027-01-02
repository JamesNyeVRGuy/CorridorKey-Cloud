/** Typed fetch wrappers for the CorridorKey API. */

import { cookieExpired, ensureSession, getActiveOrgId, oldToken, refreshSession, type SessionState } from './auth';
import { withReloadsHeld } from './chunkRecovery';
import { getFileTransferBase } from './fileTransfer';
export { getFileTransferBase } from './fileTransfer';
import type { CacheJob, CacheRun, CacheStats, ClearMode } from './previewCache';
import { startStallTimer } from './stallTimer';

/** Give up on an upload only when nothing has moved for this long, however long the whole takes. */
const UPLOAD_STALL_MS = 600_000;

const BASE = '';

interface PreviewUrlParams {
	width?: number;
	max?: 512 | 720 | 1280;
	fmt?: 'webp' | 'jpg' | 'png';
	rev?: string;
	fps?: number;
}

function buildPreviewUrl(clipName: string, passName: string, resource: string, params: PreviewUrlParams = {}): string {
	const base = `${getFileTransferBase()}/api/preview/${encodeURIComponent(clipName)}/${encodeURIComponent(passName)}/${resource}`;
	const query = new URLSearchParams();
	const orgId = getActiveOrgId();
	if (orgId) query.set('org', orgId);
	if (params.width) query.set('width', String(params.width));
	if (params.max) query.set('max', String(params.max));
	if (params.fmt) query.set('fmt', params.fmt);
	if (params.rev) query.set('rev', params.rev);
	if (params.fps) query.set('fps', String(params.fps));
	const qs = query.toString();
	return qs ? `${base}?${qs}` : base;
}

const RENEW_FAILED = 'Could not renew your sign-in. Try again in a moment.';

/** Renew the sign-in if needed and attach the org header. Cookies carry the sign-in itself. */
async function attachAuth(headers: Record<string, string>): Promise<SessionState> {
	const state = await ensureSession();
	const token = oldToken();
	if (token) {
		headers['Authorization'] = `Bearer ${token}`;
	}
	const orgId = getActiveOrgId();
	if (orgId) {
		headers['X-Org-Id'] = orgId;
	}
	return state;
}

/** Handle 401: renew the sign-in and retry once. Redirects to login only if the session is over. */
let _redirecting = false;
async function handle401(path: string, opts: RequestInit): Promise<Response | 'later' | 'over'> {
	const state = await refreshSession();
	if (state === 'later') return state;
	if (state === 'over') {
		// Only redirect once — prevent loop from multiple concurrent 401s.
		// Reset after 5s so future 401s aren't permanently suppressed.
		if (!_redirecting && !window.location.pathname.startsWith('/login')) {
			_redirecting = true;
			setTimeout(() => { _redirecting = false; }, 5000);
			// eslint-disable-next-line @next/next/no-location-assign-relative-destination -- intentional hard redirect from a plain lib function (no router access); clears all client state on auth failure
			window.location.href = '/login';
		}
		return state;
	}
	const retryHeaders = { ...(opts.headers as Record<string, string>) };
	delete retryHeaders['Authorization'];
	await attachAuth(retryHeaders);
	return fetch(`${BASE}${path}`, { ...opts, headers: retryHeaders });
}

/** fetch() with the sign-in and org headers, refreshing an expired sign-in like the api calls do. */
export async function authFetch(path: string, init: RequestInit = {}): Promise<Response> {
	const headers: Record<string, string> = { ...(init.headers as Record<string, string>) };
	await attachAuth(headers);
	// `include`: the file host is another origin.
	const opts: RequestInit = { credentials: 'include', ...init, headers };
	const res = await fetch(`${BASE}${path}`, opts);
	if (res.status !== 401) return res;
	// If sign-in can't be renewed, callers still get the 401 and its message.
	const retry = await handle401(path, opts);
	return typeof retry === 'string' ? res : retry;
}

/** Request failure that keeps the HTTP status and any Retry-After (seconds). */
export class ApiError extends Error {
	constructor(
		message: string,
		readonly status: number,
		readonly retryAfter: number | null = null,
	) {
		super(message);
	}
}

async function request<T>(method: string, path: string, body?: unknown, noContent?: boolean): Promise<T> {
	const headers: Record<string, string> = { 'Content-Type': 'application/json' };
	await attachAuth(headers);

	const opts: RequestInit = { method, headers };
	if (body !== undefined) {
		opts.body = JSON.stringify(body);
	}
	let res = await fetch(`${BASE}${path}`, opts);

	if (res.status === 401) {
		const retry = await handle401(path, opts);
		if (retry === 'later') throw new Error(RENEW_FAILED);
		if (retry === 'over') throw new Error('Session expired');
		res = retry;
	}

	if (!res.ok) {
		const detail = await res.json().catch(() => ({ detail: res.statusText }));
		const retryAfter = Number(res.headers.get('Retry-After')) || null;
		throw new ApiError(detail.detail || res.statusText, res.status, retryAfter);
	}
	if (noContent || res.status === 204) return undefined as T;
	return res.json();
}

/** Upload progress callback — called with (loaded, total) bytes */
export type UploadProgressFn = (loaded: number, total: number) => void;

/** Upload a form. Automatic page reloads wait until it ends, since a reload would cancel it. */
async function uploadRequest<T>(path: string, form: FormData, onProgress?: UploadProgressFn): Promise<T> {
	return withReloadsHeld(() => sendUpload<T>(path, form, onProgress));
}

async function sendUpload<T>(path: string, form: FormData, onProgress?: UploadProgressFn): Promise<T> {
	const headers: Record<string, string> = {};
	// The server would refuse the upload, so do not send gigabytes first.
	if ((await attachAuth(headers)) === 'later' && cookieExpired()) throw new Error(RENEW_FAILED);
	const base = getFileTransferBase();

	// Use XMLHttpRequest for progress tracking
	return new Promise<T>((resolve, reject) => {
		const xhr = new XMLHttpRequest();
		xhr.open('POST', `${base}${path}`);
		xhr.withCredentials = true;
		for (const [k, v] of Object.entries(headers)) {
			xhr.setRequestHeader(k, v);
		}
		const stall = startStallTimer(UPLOAD_STALL_MS, () => {
			xhr.abort();
			reject(new Error('Upload timed out'));
		});
		xhr.upload.onprogress = (e) => {
			stall.touch();
			if (e.lengthComputable) onProgress?.(e.loaded, e.total);
		};
		xhr.onloadend = () => stall.stop();
		xhr.onload = () => {
			if (xhr.status === 413) {
				try {
					const body = JSON.parse(xhr.responseText);
					if (body.detail) {
						reject(new Error(body.detail));
						return;
					}
				} catch {
					// fall through to generic message
				}
				reject(new Error('File too large. The server or CDN may limit upload size (Cloudflare free: 100MB). Try compressing your video or using a ZIP of frames.'));
				return;
			}
			if (xhr.status === 401) {
				reject(new Error('Session expired'));
				return;
			}
			if (xhr.status >= 400) {
				try {
					const detail = JSON.parse(xhr.responseText);
					reject(new Error(detail.detail || xhr.statusText));
				} catch {
					reject(new Error(xhr.statusText));
				}
				return;
			}
			try {
				resolve(JSON.parse(xhr.responseText));
			} catch {
				reject(new Error('Invalid response'));
			}
		};
		xhr.onerror = () => reject(new Error('Upload failed — network error'));
		xhr.send(form);
	});
}

// --- Types ---
import type { ClipRetention, RetentionPolicy } from '@/lib/retention';
import { tokenPath, type MyNode, type OpenAlert } from '@/lib/myNodes';

export interface ClipAsset {
	path: string;
	asset_type: string;
	frame_count: number;
}

export interface Clip {
	name: string;
	root_path: string;
	state: string;
	input_asset: ClipAsset | null;
	alpha_asset: ClipAsset | null;
	mask_asset: ClipAsset | null;
	frame_count: number;
	completed_frames: number;
	has_outputs: boolean;
	available_outputs?: string[];
	preview_rev?: string;
	warnings: string[];
	error_message: string | null;
	folder_name: string | null;
	project_name: string | null;
	alpha_hint: AlphaHintInfo;
	/** Input is an all-EXR frame sequence (the only source the linear controls accept). */
	linear_capable?: boolean;
	width: number | null;
	height: number | null;
	fps: number | null;
	retention?: ClipRetention | null;
}

export interface AlphaHintInfo { present: boolean; kind: 'image' | 'sequence' | null; frames: number; width: number; height: number; filename: string | null; uploaded_at: number | null }
export interface AlphaHintParams { enabled: boolean; strength: number; internal_strength: number; carry: boolean; reference_frame: number }

export interface ClipListResponse {
	clips: Clip[];
	clips_dir: string;
	retention_policy?: RetentionPolicy | null;
}

export type JobPhase = '' | 'downloading' | 'first_pass' | 'keying' | 'uploading';

export interface Job {
	id: string;
	job_type: string;
	clip_name: string;
	status: string;
	current_frame: number;
	total_frames: number;
	phase?: JobPhase;
	phase_current?: number;
	phase_total?: number;
	error_message: string | null;
	claimed_by: string | null;
	started_at: number;
	completed_at: number;
	duration_seconds: number;
	fps: number;
	priority: number;
	shard_group: string | null;
	shard_index: number;
	shard_total: number;
	queue_position: number | null;
	estimated_wait_seconds: number | null;
	org_id?: string;
	upload_pass?: string | null;
}

export interface JobListResponse {
	current: Job | null;
	running: Job[];
	queued: Job[];
	history: Job[];
}

export interface JobBatch {
	queued: Job[];
	left_out: { clip_name: string; reason: string }[];
}

export interface InferenceParams {
	input_is_linear: boolean;
	despill_strength: number;
	time_awareness: 'auto' | 'short' | 'medium' | 'long';
	frame_start: number | null;
	frame_end: number | null;
	linear_brightness: number;
	linear_contrast: number;
	linear_contrast_pivot: number;
	exr_depth: 'half' | 'float';
	alpha_hint?: AlphaHintParams | null;
}

export interface OutputConfig {
	fg_enabled: boolean;
	fg_format: string;
	matte_enabled: boolean;
	matte_format: string;
	comp_enabled: boolean;
	comp_format: string;
	processed_enabled: boolean;
	processed_format: string;
}

export interface VRAMInfo {
	total: number;
	reserved: number;
	allocated: number;
	free: number;
	name: string;
	available: boolean;
}

export interface Preset {
	id: string;
	name: string;
	description: string;
	scope: string;
	org_id: string | null;
	params: InferenceParams;
	output_config: OutputConfig;
	is_default: boolean;
	created_by: string | null;
	created_at: number;
}

export interface PresetListResponse {
	presets: Preset[];
}

export interface Folder {
	name: string;
	display_name: string;
	clips: Clip[];
}

export interface Project {
	name: string;
	display_name: string;
	path: string;
	clip_count: number;
	created: string | null;
	clips: Clip[];       // loose clips (no folder)
	folders: Folder[];   // named sub-groupings
}

export interface DeviceInfo {
	device: string;
}

export interface WeightInfo {
	installed: boolean;
	path: string;
	detail: string | null;
	size_hint: string;
	download?: { status: string; error: string | null };
}

// --- API calls ---

export const api = {
	projects: {
		list: () => request<Project[]>('GET', '/api/projects'),
		create: (name: string) => request<Project>('POST', '/api/projects', { name }),
		rename: (name: string, display_name: string) =>
			request<unknown>('PATCH', `/api/projects/${encodeURIComponent(name)}`, { display_name }),
		delete: (name: string) => request<unknown>('DELETE', `/api/projects/${encodeURIComponent(name)}`),
		createFolder: (projectName: string, folderName: string) =>
			request<Folder>('POST', `/api/projects/${encodeURIComponent(projectName)}/folders`, { name: folderName }),
		deleteFolder: (projectName: string, folderName: string) =>
			request<unknown>('DELETE', `/api/projects/${encodeURIComponent(projectName)}/folders/${encodeURIComponent(folderName)}`),
	},
	clips: {
		list: () => request<ClipListResponse>('GET', '/api/clips'),
		get: (name: string) => request<Clip>('GET', `/api/clips/${encodeURIComponent(name)}`),
		delete: (name: string) => request<unknown>('DELETE', `/api/clips/${encodeURIComponent(name)}`),
		move: (name: string, targetProject: string, targetFolder?: string) => {
			const qs = new URLSearchParams({ target_project: targetProject });
			if (targetFolder) qs.set('target_folder', targetFolder);
			return request<unknown>('POST', `/api/clips/${encodeURIComponent(name)}/move?${qs}`);
		}
	},
	jobs: {
		list: () => request<JobListResponse>('GET', '/api/jobs'),
		submitInference: (
			clip_names: string[],
			params?: Partial<InferenceParams>,
			output_config?: Partial<OutputConfig>,
			frame_range?: [number, number] | null
		) =>
			request<JobBatch>('POST', '/api/jobs/inference', {
				clip_names,
				params: params ?? {},
				output_config: output_config ?? {},
				frame_range: frame_range ?? null
			}),
		submitPipeline: (
			clip_names: string[],
			params?: Partial<InferenceParams>,
			output_config?: Partial<OutputConfig>
		) =>
			request<JobBatch>('POST', '/api/jobs/pipeline', {
				clip_names,
				params: params ?? {},
				output_config: output_config ?? {}
			}),
		submitExtract: (clip_names: string[]) =>
			request<JobBatch>('POST', '/api/jobs/extract', { clip_names }),
		estimate: (jobType: string, frameCount: number, numShards = 1) =>
			request<{ estimated_gpu_minutes: number; estimated_gpu_seconds?: number; estimated_wall_clock_seconds: number; avg_seconds_per_frame: number; based_on_history: number }>(
				'GET', `/api/jobs/estimate?job_type=${jobType}&frame_count=${frameCount}&num_shards=${numShards}`),
		getLog: (jobId: string) => request<Record<string, unknown>>('GET', `/api/jobs/${jobId}/log`),
		cancel: (jobId: string) => request<unknown>('DELETE', `/api/jobs/${jobId}`),
		cancelAll: () => request<unknown>('DELETE', '/api/jobs'),
		move: (jobId: string, position: number) =>
			request<unknown>('POST', `/api/jobs/${jobId}/move?position=${position}`),
		setPriority: (jobId: string, priority: number) =>
			request<unknown>('POST', `/api/jobs/${jobId}/priority?priority=${priority}`),
		shardGroupProgress: (groupId: string) =>
			request<{ shard_group: string; total_shards: number; completed: number; running: number; failed: number; current_frame: number; total_frames: number }>('GET', `/api/jobs/shard-group/${groupId}`),
		cancelShardGroup: (groupId: string) =>
			request<unknown>('DELETE', `/api/jobs/shard-group/${groupId}`),
		retryShardGroup: (groupId: string) =>
			request<unknown>('POST', `/api/jobs/shard-group/${groupId}/retry`)
	},
	system: {
		device: () => request<DeviceInfo>('GET', '/api/system/device'),
		vram: () => request<VRAMInfo>('GET', '/api/system/vram'),
		unload: () => request<unknown>('POST', '/api/system/unload'),
		getVramLimit: () => request<{ vram_limit_gb: number }>('GET', '/api/system/vram-limit'),
		setVramLimit: (gb: number) => request<unknown>('POST', `/api/system/vram-limit?vram_limit_gb=${gb}`),
		weights: () => request<Record<string, WeightInfo>>('GET', '/api/system/weights'),
		downloadWeights: (name: string) => request<unknown>('POST', `/api/system/weights/download/${name}`)
	},
	upload: {
		video: async (file: File, name?: string, autoExtract = true, onProgress?: UploadProgressFn, project?: string, folder?: string): Promise<{ status: string; clips: Clip[]; extract_jobs: string[] }> => {
			const form = new FormData();
			form.append('file', file);
			const qs = new URLSearchParams();
			if (name) qs.set('name', name);
			if (project) qs.set('project', project);
			if (folder) qs.set('folder', folder);
			qs.set('auto_extract', String(autoExtract));
			return uploadRequest(`/api/upload/video?${qs}`, form, onProgress);
		},
		frames: async (file: File, name?: string, onProgress?: UploadProgressFn): Promise<{ status: string; clips: Clip[]; frame_count: number }> => {
			const form = new FormData();
			form.append('file', file);
			const params = name ? `?name=${encodeURIComponent(name)}` : '';
			return uploadRequest(`/api/upload/frames${params}`, form, onProgress);
		},
		images: async (files: File[], project?: string, onProgress?: UploadProgressFn, folder?: string): Promise<{ status: string; clips: Clip[]; frame_count: number }> => {
			const form = new FormData();
			for (const f of files) form.append('files', f);
			const qs = new URLSearchParams();
			if (project) qs.set('project', project);
			if (folder) qs.set('folder', folder);
			const params = qs.toString() ? `?${qs}` : '';
			return uploadRequest(`/api/upload/images${params}`, form, onProgress);
		},
		mask: async (clipName: string, file: File): Promise<unknown> => {
			const form = new FormData();
			form.append('file', file);
			return uploadRequest(`/api/upload/mask/${encodeURIComponent(clipName)}`, form);
		},
		alpha: async (clipName: string, file: File): Promise<unknown> => {
			const form = new FormData();
			form.append('file', file);
			return uploadRequest(`/api/upload/alpha/${encodeURIComponent(clipName)}`, form);
		},
		alphaHint: async (clipName: string, file: File, onProgress?: UploadProgressFn): Promise<AlphaHintInfo> => {
			const form = new FormData(); form.append('file', file);
			return uploadRequest(`/api/clips/${encodeURIComponent(clipName)}/alpha-hint`, form, onProgress);
		}
	},
	alphaHints: {
		get: (name: string) => request<AlphaHintInfo>('GET', `/api/clips/${encodeURIComponent(name)}/alpha-hint`),
		remove: (name: string) => request<void>('DELETE', `/api/clips/${encodeURIComponent(name)}/alpha-hint`, undefined, true),
		/** `rev` (e.g. uploaded_at) changes the URL after a replace so the browser cache can't serve the old hint. */
		previewUrl: (name: string, frame = 0, rev?: string | number | null) => {
			const query = new URLSearchParams({ frame: String(frame) });
			const orgId = getActiveOrgId();
			if (orgId) query.set('org', orgId);
			if (rev != null) query.set('rev', String(rev));
			return `${getFileTransferBase()}/api/preview/${encodeURIComponent(name)}/alpha-hint?${query}`;
		}
	},
	preview: {
		url: (clipName: string, passName: string, frame: number, widthOrOptions?: number | { max?: 512 | 720 | 1280; fmt?: 'webp' | 'jpg' | 'png'; rev?: string }) => {
			const params = typeof widthOrOptions === 'number' ? { width: widthOrOptions } : widthOrOptions;
			return buildPreviewUrl(clipName, passName, String(frame), params);
		},
		downloadUrl: (clipName: string, passName: string) => buildPreviewUrl(clipName, passName, 'download'),
		videoUrl: (clipName: string, passName: string, fps: number) => buildPreviewUrl(clipName, passName, 'video', { fps }),
	},
	nodes: {
		list: () => request<(import('./stores/nodes').NodeInfo & { can_manage?: boolean })[]>('GET', '/api/farm'),
		remove: (nodeId: string) => request<unknown>('DELETE', `/api/farm/${encodeURIComponent(nodeId)}`),
		pause: (nodeId: string) => request<unknown>('POST', `/api/farm/${encodeURIComponent(nodeId)}/pause`),
		resume: (nodeId: string) => request<unknown>('POST', `/api/farm/${encodeURIComponent(nodeId)}/resume`),
		setSchedule: (nodeId: string, schedule: { enabled: boolean; start: string; end: string }) =>
			request<unknown>('PUT', `/api/farm/${encodeURIComponent(nodeId)}/schedule`, schedule),
		setAcceptedTypes: (nodeId: string, types: string[]) =>
			request<unknown>('PUT', `/api/farm/${encodeURIComponent(nodeId)}/accepted-types`, {
				accepted_types: types
			}),
		getLogs: (nodeId: string) =>
			request<{ logs: string[] }>('GET', `/api/farm/${encodeURIComponent(nodeId)}/logs`),
		getHealth: (nodeId: string) =>
			request<{ history: { ts: number; cpu: number; ram_used: number; ram_total: number }[] }>('GET', `/api/farm/${encodeURIComponent(nodeId)}/health`),
		setVisibility: (nodeId: string, visibility: 'private' | 'shared') =>
			request<unknown>('PUT', `/api/farm/${encodeURIComponent(nodeId)}/visibility`, { visibility }),
		getMetrics: (nodeId: string) =>
			request<{
				node_id: string;
				reputation: {
					score: number;
					breakdown: {
						success: { value: number; weight: number; points: number };
						speed: { value: number; weight: number; points: number };
						uptime: { value: number; weight: number; points: number };
						transfer: { download_mbps: number; upload_mbps: number; combined_mbps: number; weight: number; points: number };
						security_penalty: { warnings: number; points: number };
					};
					stats: {
						completed_jobs: number;
						failed_jobs: number;
						total_frames: number;
						total_processing_seconds: number;
						total_heartbeats: number;
						missed_heartbeats: number;
					};
				};
				jobs: {
					job_id: string;
					job_type: string;
					status: string;
					total_frames: number;
					duration_seconds: number;
					fps: number;
					started_at: number;
					completed_at: number;
					clip_name?: string;
				}[];
			}>('GET', `/api/farm/${encodeURIComponent(nodeId)}/metrics`)
	},
	myNodes: {
		list: () => request<{ nodes: MyNode[] }>('GET', '/api/farm/my-nodes'),
		alerts: () => request<{ alerts: OpenAlert[] }>('GET', '/api/farm/my-nodes/alerts'),
		reroll: (preview: string) => request<{ token: string }>('POST', `${tokenPath(preview)}/reroll`),
		/** `at` is the shown alert's, unchanged; 409 when something newer has arrived since. */
		dismissAlert: (preview: string, at: number) =>
			request<{ status: string }>('POST', `${tokenPath(preview)}/alert/dismiss`, { at }),
		revoke: (preview: string) => request<{ status: string }>('DELETE', tokenPath(preview)),
	},
	previewCache: {
		stats: () => request<CacheStats>('GET', '/api/admin/preview-cache'),
		runs: (job: CacheJob, limit = 200) =>
			request<{ runs: CacheRun[] }>('GET', `/api/admin/preview-cache/runs?job=${job}&limit=${limit}`),
		updateSettings: (cap_gb: number, ttl_days: number) =>
			request<{ cap_gb: number; ttl_days: number }>('PUT', '/api/admin/preview-cache/settings', { cap_gb, ttl_days }),
		clear: (mode: ClearMode) =>
			request<{ run_id: string }>('POST', '/api/admin/preview-cache/clear', { mode }),
	},
	system2: {
		localGpus: () =>
			request<{ index: number; name: string; vram_total_gb: number; vram_free_gb: number }[]>(
				'GET',
				'/api/system/gpus'
			),
		localCpu: () =>
			request<{ cpu_percent: number; cpu_count: number; ram_total_gb: number; ram_used_gb: number; ram_free_gb: number }>(
				'GET',
				'/api/system/cpu'
			),
		getLocalGpu: () =>
			request<{ enabled: boolean; capable?: boolean; reason?: string | null }>('GET', '/api/system/local-gpu'),
		setLocalGpu: (enabled: boolean) =>
			request<unknown>('POST', `/api/system/local-gpu?enabled=${enabled}`),
		getClaimDelay: () => request<{ seconds: number }>('GET', '/api/system/claim-delay'),
		setClaimDelay: (seconds: number) =>
			request<unknown>('POST', `/api/system/claim-delay?seconds=${seconds}`),
		getScheduleTz: () =>
			request<{ timezone: string; abbreviation: string; server_time: string }>('GET', '/api/system/schedule-tz')
	},
	presets: {
		list: () => request<PresetListResponse>('GET', '/api/presets'),
		get: (id: string) => request<Preset>('GET', `/api/presets/${encodeURIComponent(id)}`),
		create: (data: { name: string; description?: string; params: InferenceParams; output_config: OutputConfig; is_default?: boolean }) =>
			request<Preset>('POST', '/api/presets', data),
		update: (id: string, data: { name?: string; description?: string; params?: InferenceParams; output_config?: OutputConfig; is_default?: boolean }) =>
			request<Preset>('PATCH', `/api/presets/${encodeURIComponent(id)}`, data),
		delete: (id: string) => request<void>('DELETE', `/api/presets/${encodeURIComponent(id)}`, undefined, true)
	}
};
