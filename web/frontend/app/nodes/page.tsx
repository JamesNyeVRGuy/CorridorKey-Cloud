'use client';

import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from 'react';
import dynamic from 'next/dynamic';
import Link from 'next/link';
import { useNodes, refreshNodes, type NodeInfo } from '@/lib/stores/nodes';
import { api } from '@/lib/api';
import { toast } from '@/lib/stores/toasts';
import { getStoredUser } from '@/lib/auth';
import { useJobs } from '@/lib/stores/jobs';
import { useLiveUpdates } from '@/lib/useLiveUpdates';
import ConfirmDialog from '@/components/ConfirmDialog';
import { EmptyState, LoadError, LoadingState } from '@/components/AsyncState';
import { buildDemoFleet, type DemoScenario } from '@/lib/nodeGraphDemo';
import NodeDetailPanel from '@/components/nodes/NodeDetailPanel';
import styles from './page.module.css';

const NodeGraph = dynamic(() => import('@/components/nodes/NodeGraph'), {
	ssr: false,
	loading: () => <div className={styles.graphLoading}><span className="mono">Loading 3D node view…</span></div>,
});

const VIEW_STORAGE_KEY = 'ck:nodes_view';
type ViewMode = 'graph' | 'list';
const VALID_DEMO_SCENARIOS = new Set<DemoScenario>(['mixed', 'idle', 'downloading', 'processing', 'uploading', 'empty', 'crowd']);

type Metrics = Awaited<ReturnType<typeof api.nodes.getMetrics>>;
type HealthPoint = { ts: number; cpu: number; ram_used: number; ram_total: number };
type LocalGpu = { index: number; name: string; vram_total_gb: number; vram_free_gb: number };
type LocalCpu = { cpu_percent: number; cpu_count: number; ram_total_gb: number; ram_used_gb: number; ram_free_gb: number };

const ALL_JOB_TYPES = [
	{ value: 'inference', label: 'Inference' },
];

const DEMO_ALLOWED = process.env.NODE_ENV !== 'production' || process.env.NEXT_PUBLIC_CK_NODE_DEMO === '1';
const noopSubscribe = () => () => {};
const getIsAdmin = () => getStoredUser()?.tier === 'platform_admin';
const getIsAdminServer = () => false;

function cx(...parts: (string | false | null | undefined)[]): string {
	return parts.filter(Boolean).join(' ');
}

function isAlive(n: NodeInfo): boolean {
	return Date.now() / 1000 - n.last_heartbeat < 60;
}

function isOutdated(n: NodeInfo): boolean {
	// API sends version_ok from to_dict() and version_match from mgmt endpoint
	if (n.version_match === false) return true;
	if (n.version_ok === false) return true;
	return false;
}

function statusClass(n: NodeInfo): string {
	if (!isAlive(n)) return 'offline';
	if (isOutdated(n)) return 'outdated';
	if (n.status === 'busy') return 'busy';
	if (n.paused) return 'paused';
	return 'online';
}

function statusLabel(n: NodeInfo): string {
	if (!isAlive(n)) return 'Offline';
	if (isOutdated(n)) return 'Outdated';
	if (n.status === 'busy') return 'Busy';
	if (n.paused) return 'Paused';
	return 'Online';
}

function formatDuration(s: number): string {
	if (s < 60) return `${s.toFixed(0)}s`;
	if (s < 3600) return `${(s / 60).toFixed(1)}m`;
	return `${(s / 3600).toFixed(1)}h`;
}

function formatJobType(t: string): string {
	const labels: Record<string, string> = { inference: 'Inference' };
	return labels[t] ?? t;
}

function formatTypes(node: NodeInfo): string {
	if (!node.accepted_types.length) return 'all types';
	const labels: Record<string, string> = { inference: 'Inf' };
	return node.accepted_types.map((t) => labels[t] ?? t).join(', ');
}

function errMsg(e: unknown): string {
	return `Failed: ${e instanceof Error ? e.message : e}`;
}

function vramPct(total: number, free: number): number {
	return total > 0 ? ((total - free) / total) * 100 : 0;
}

export default function NodesPage() {
	useLiveUpdates(['nodes', 'jobs']);
	const storeNodes = useNodes((s) => s.nodes);
	const storeLoaded = useNodes((s) => s.loaded);
	const storeLoadError = useNodes((s) => s.error);
	const storeRunningJobs = useJobs((s) => s.runningJobs);
	const storeQueuedJobs = useJobs((s) => s.queuedJobs.length);
	// useSyncExternalStore keeps the first client render equal to the server's (false)
	const isAdmin = useSyncExternalStore(noopSubscribe, getIsAdmin, getIsAdminServer);

	const [demoScenario, setDemoScenario] = useState<DemoScenario | null>(null);
	const [demoTick, setDemoTick] = useState(0);
	const [viewMode, setViewMode] = useState<ViewMode>('graph');
	const [webglUnavailable, setWebglUnavailable] = useState(false);
	const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
	// The node shown in the detail panel. It outlives selectedNodeId while the
	// panel slides out, so the closing animation still has content.
	const [panelNodeId, setPanelNodeId] = useState<string | null>(null);

	const [localGpus, setLocalGpus] = useState<LocalGpu[]>([]);
	const [localCpu, setLocalCpu] = useState<LocalCpu | null>(null);
	const [localGpuEnabled, setLocalGpuEnabled] = useState(true);
	const [localGpuCapable, setLocalGpuCapable] = useState(true);
	const [localGpuReason, setLocalGpuReason] = useState<string | null>(null);
	const [scheduleTz, setScheduleTz] = useState<{ timezone: string; abbreviation: string; server_time: string } | null>(null);

	const [expandedNode, setExpandedNode] = useState<string | null>(null);
	const [removingNode, setRemovingNode] = useState<{ nodeId: string; name: string } | null>(null);
	const [editingSchedule, setEditingSchedule] = useState<string | null>(null);
	const [scheduleStart, setScheduleStart] = useState('20:00');
	const [scheduleEnd, setScheduleEnd] = useState('08:00');
	const [scheduleEnabled, setScheduleEnabled] = useState(false);
	const [editingTypes, setEditingTypes] = useState<string | null>(null);
	const [selectedTypes, setSelectedTypes] = useState<Set<string>>(new Set());
	const [viewingLogs, setViewingLogs] = useState<string | null>(null);
	const [logLines, setLogLines] = useState<string[]>([]);
	const [viewingHealth, setViewingHealth] = useState<string | null>(null);
	const [healthData, setHealthData] = useState<HealthPoint[]>([]);
	const [viewingMetrics, setViewingMetrics] = useState<string | null>(null);
	const [metricsData, setMetricsData] = useState<Metrics | null>(null);
	const [offlineCollapsed, setOfflineCollapsed] = useState(true);
	// Re-render periodically so heartbeat-derived liveness stays current
	const [, setTick] = useState(0);

	const healthCanvas = useRef<HTMLCanvasElement | null>(null);

	// Restore Graph/List preference and check the demo flag (dev builds, or
	// builds made with NEXT_PUBLIC_CK_NODE_DEMO=1 for previews; never in production compose)
	useEffect(() => {
		try {
			const saved = localStorage.getItem(VIEW_STORAGE_KEY);
			if (saved === 'graph' || saved === 'list') setViewMode(saved);
		} catch {
			/* ignore storage errors */
		}
		if (DEMO_ALLOWED) {
			const params = new URLSearchParams(window.location.search);
			if (params.get('demo') === '1') {
				const raw = params.get('demoMode') as DemoScenario | null;
				setDemoScenario(raw && VALID_DEMO_SCENARIOS.has(raw) ? raw : 'mixed');
			}
		}
	}, []);

	const demoFleet = useMemo(() => {
		if (!DEMO_ALLOWED || !demoScenario) return null;
		return buildDemoFleet(demoScenario);
	}, [demoScenario]);

	// Keep demo heartbeats fresh so demo statuses stay accurate indefinitely
	useEffect(() => {
		if (!demoFleet) return;
		const id = setInterval(() => setDemoTick((t) => t + 1), 5000);
		return () => clearInterval(id);
	}, [demoFleet]);

	const nodes = useMemo(() => {
		if (!demoFleet) return storeNodes;
		const now = Date.now() / 1000;
		void demoTick;
		return demoFleet.nodes.map((n) => ({
			...n,
			last_heartbeat: n.status === 'offline' ? now - 320 : now - 4,
		}));
	}, [demoFleet, demoTick, storeNodes]);

	const runningJobs = demoFleet ? demoFleet.runningJobs : storeRunningJobs;
	const queuedJobs = demoFleet ? demoFleet.queuedCount : storeQueuedJobs;
	const loaded = demoFleet ? true : storeLoaded;
	const loadError = demoFleet ? null : storeLoadError;

	function changeViewMode(next: ViewMode) {
		setViewMode(next);
		try {
			localStorage.setItem(VIEW_STORAGE_KEY, next);
		} catch {
			/* ignore storage errors */
		}
	}

	function handleSelectNodeFromGraph(nodeId: string | null) {
		setSelectedNodeId(nodeId);
		if (nodeId !== null) setPanelNodeId(nodeId);
		if (nodeId === null) {
			requestAnimationFrame(() => {
				const canvas = document.querySelector('[data-node-graph-canvas="true"]');
				if (canvas instanceof HTMLElement) canvas.focus({ preventScroll: true });
			});
		}
	}

	const handlePanelExited = useCallback(() => setPanelNodeId(null), []);

	function handleManageNode(nodeId: string) {
		setSelectedNodeId(nodeId);
		setExpandedNode(nodeId);
		changeViewMode('list');
		const target = nodes.find((n) => n.node_id === nodeId);
		if (target && (!isAlive(target) || target.status === 'offline')) {
			setOfflineCollapsed(false);
		}
		requestAnimationFrame(() => {
			setTimeout(() => {
				const el = document.querySelector(`[data-node-id="${CSS.escape(nodeId)}"]`);
				if (el instanceof HTMLElement) {
					el.scrollIntoView({ behavior: 'smooth', block: 'center' });
				}
			}, 40);
		});
	}

	useEffect(() => {
		if (demoFleet) return;
		refreshNodes();
		const intervals: ReturnType<typeof setInterval>[] = [
			setInterval(() => {
				refreshNodes();
				setTick((t) => t + 1);
			}, 5000),
		];
		api.system2.getScheduleTz().then(setScheduleTz).catch(() => {});
		if (isAdmin) {
			api.system2.localGpus().then(setLocalGpus).catch(() => {});
			api.system2.localCpu().then(setLocalCpu).catch(() => {});
			api.system2
				.getLocalGpu()
				.then((r) => {
					setLocalGpuEnabled(r.enabled);
					setLocalGpuCapable(r.capable ?? true);
					setLocalGpuReason(r.reason ?? null);
				})
				.catch(() => {});
			api.system2.getClaimDelay().catch(() => {});
			intervals.push(setInterval(() => api.system2.localCpu().then(setLocalCpu).catch(() => {}), 5000));
		}
		return () => intervals.forEach(clearInterval);
	}, [isAdmin, demoFleet]);

	// Draw the CPU/RAM health graph whenever the canvas or its data changes
	useEffect(() => {
		const canvas = healthCanvas.current;
		if (!canvas || healthData.length < 2) return;
		const ctx = canvas.getContext('2d');
		if (!ctx) return;
		const w = (canvas.width = canvas.offsetWidth * 2);
		const h = (canvas.height = 80);
		ctx.clearRect(0, 0, w, h);
		const len = healthData.length;
		const xStep = w / (len - 1);
		ctx.strokeStyle = '#009ADA';
		ctx.lineWidth = 2;
		ctx.beginPath();
		for (let i = 0; i < len; i++) {
			const x = i * xStep;
			const y = h - (healthData[i].cpu / 100) * h;
			if (i === 0) ctx.moveTo(x, y);
			else ctx.lineTo(x, y);
		}
		ctx.stroke();
		ctx.strokeStyle = '#fff203';
		ctx.lineWidth = 2;
		ctx.beginPath();
		for (let i = 0; i < len; i++) {
			const x = i * xStep;
			const ramPct = healthData[i].ram_total > 0 ? healthData[i].ram_used / healthData[i].ram_total : 0;
			const y = h - ramPct * h;
			if (i === 0) ctx.moveTo(x, y);
			else ctx.lineTo(x, y);
		}
		ctx.stroke();
	}, [healthData, viewingHealth]);

	// Fleet stats
	const aliveNodes = nodes.filter((n) => n.status !== 'offline' && isAlive(n));
	const onlineCount = aliveNodes.length;
	const busyCount = aliveNodes.filter((n) => n.status === 'busy').length;
	const totalGpus = aliveNodes.reduce((s, n) => s + (n.gpus?.length || (n.gpu_name ? 1 : 0)), 0);
	const totalVram = aliveNodes.reduce((sum, n) => sum + (n.gpus?.length ? n.gpus.reduce((v, gpu) => v + gpu.vram_total_gb, 0) : n.vram_total_gb), 0);

	// isOutdated takes priority over online so a live-but-stale node surfaces
	// in the outdated section rather than hiding in online.
	const onlineNodes = aliveNodes.filter((n) => !isOutdated(n));
	const outdatedNodes = aliveNodes.filter(isOutdated);
	const offlineNodes = nodes.filter((n) => !isAlive(n) || n.status === 'offline');

	async function togglePause(node: NodeInfo) {
		try {
			if (node.paused) await api.nodes.resume(node.node_id);
			else await api.nodes.pause(node.node_id);
			refreshNodes();
		} catch (e: unknown) {
			toast.error(errMsg(e));
		}
	}

	async function removeNode() {
		if (!removingNode) return;
		await api.nodes.remove(removingNode.nodeId);
		setRemovingNode(null);
		setExpandedNode(null);
		await refreshNodes();
	}

	function openScheduleEditor(node: NodeInfo) {
		setEditingSchedule(node.node_id);
		setScheduleEnabled(node.schedule.enabled);
		setScheduleStart(node.schedule.start);
		setScheduleEnd(node.schedule.end);
	}

	async function saveSchedule() {
		if (!editingSchedule) return;
		try {
			await api.nodes.setSchedule(editingSchedule, { enabled: scheduleEnabled, start: scheduleStart, end: scheduleEnd });
			setEditingSchedule(null);
			refreshNodes();
		} catch (e: unknown) {
			toast.error(errMsg(e));
		}
	}

	function openTypesEditor(node: NodeInfo) {
		setEditingTypes(node.node_id);
		setSelectedTypes(new Set(node.accepted_types));
	}

	function toggleType(type: string) {
		setSelectedTypes((prev) => {
			const next = new Set(prev);
			if (next.has(type)) next.delete(type);
			else next.add(type);
			return next;
		});
	}

	async function saveTypes() {
		if (!editingTypes) return;
		try {
			await api.nodes.setAcceptedTypes(editingTypes, [...selectedTypes]);
			setEditingTypes(null);
			refreshNodes();
		} catch (e: unknown) {
			toast.error(errMsg(e));
		}
	}

	async function toggleHealth(nodeId: string) {
		if (viewingHealth === nodeId) {
			setViewingHealth(null);
			return;
		}
		try {
			const res = await api.nodes.getHealth(nodeId);
			setHealthData(res.history);
			setViewingHealth(nodeId);
		} catch {
			setHealthData([]);
			setViewingHealth(nodeId);
		}
	}

	async function toggleLogs(nodeId: string) {
		if (viewingLogs === nodeId) {
			setViewingLogs(null);
			return;
		}
		try {
			const res = await api.nodes.getLogs(nodeId);
			setLogLines(res.logs);
			setViewingLogs(nodeId);
		} catch {
			setLogLines(['Failed to fetch logs']);
			setViewingLogs(nodeId);
		}
	}

	async function toggleMetrics(nodeId: string) {
		if (viewingMetrics === nodeId) {
			setViewingMetrics(null);
			return;
		}
		try {
			setMetricsData(await api.nodes.getMetrics(nodeId));
			setViewingMetrics(nodeId);
		} catch {
			setMetricsData(null);
			setViewingMetrics(nodeId);
		}
	}

	async function toggleVisibility(node: NodeInfo) {
		const next = node.visibility === 'shared' ? 'private' : 'shared';
		try {
			const token = localStorage.getItem('ck:auth_token');
			const res = await fetch(`/api/farm/${node.node_id}/visibility`, {
				method: 'PUT',
				headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
				body: JSON.stringify({ visibility: next }),
			});
			if (!res.ok) throw new Error(`Visibility update failed (${res.status})`);
			refreshNodes();
		} catch (e: unknown) {
			toast.error(errMsg(e));
		}
	}

	async function toggleLocalGpu() {
		const next = !localGpuEnabled;
		try {
			await api.system2.setLocalGpu(next);
			setLocalGpuEnabled(next);
			const status = await api.system2.getLocalGpu().catch(() => null);
			if (status) {
				setLocalGpuCapable(status.capable ?? true);
				setLocalGpuReason(status.reason ?? null);
			}
		} catch (e: unknown) {
			toast.error(errMsg(e));
		}
	}

	function scoreBar(label: string, kind: string, points: number | undefined, max: number): ReactNode {
		return (
			<div className={styles.scoreBarRow}>
				<span className={`${styles.scoreBarLabel} mono`}>{label}</span>
				<div className={styles.scoreBar}>
					<div className={cx(styles.scoreBarFill, styles[kind])} style={{ width: `${((points ?? 0) / max) * 100}%` }} />
				</div>
				<span className={`${styles.scoreBarValue} mono`}>
					{points ?? 0}/{max}
				</span>
			</div>
		);
	}

	function renderNodeCard(node: NodeInfo): ReactNode {
		const sc = statusClass(node);
		const expanded = expandedNode === node.node_id;
		const bd = node.reputation?.breakdown;
		return (
			<div key={node.node_id} data-node-id={node.node_id} className={cx(styles.nodeCard, expanded && styles.expanded, selectedNodeId === node.node_id && styles.selectedFromGraph)} data-tour="nodes-overview">
				<button className={styles.cardMain} onClick={() => setExpandedNode(expanded ? null : node.node_id)}>
					<div className={styles.cardTop}>
						<span className={cx(styles.statusDot, styles[sc])} />
						<span className={styles.nodeName}>{node.name}</span>
						<span className={cx(styles.statusLabel, 'mono', styles[sc])}>{statusLabel(node)}</span>
					</div>
					{node.gpus?.length > 0 ? (
						node.gpus.map((gpu, i) => (
							<div className={styles.gpuRow} key={i}>
								<span className={`${styles.gpuName} mono`}>{gpu.name}</span>
								<div className={styles.vramBarSm}>
									<div className={styles.vramUsed} style={{ width: `${vramPct(gpu.vram_total_gb, gpu.vram_free_gb)}%` }} />
								</div>
								<span className={`${styles.vramText} mono`}>{gpu.vram_free_gb.toFixed(0)}G</span>
							</div>
						))
					) : node.gpu_name ? (
						<div className={styles.gpuRow}>
							<span className={`${styles.gpuName} mono`}>{node.gpu_name}</span>
							<span className={`${styles.vramText} mono`}>{node.vram_total_gb.toFixed(0)}G</span>
						</div>
					) : null}
					<div className={styles.cardFooter}>
						<span className={`${styles.score} mono`} title="Reputation score" data-tour="nodes-reputation">
							{node.reputation?.score ?? '—'}
						</span>
						{node.schedule?.enabled && (
							<span className={`${styles.tagSched} mono`}>
								{node.schedule.start}–{node.schedule.end}
							</span>
						)}
						{node.model_compiled && <span className={`${styles.tagCompiled} mono`}>COMPILED</span>}
					</div>
				</button>

				{expanded && (
					<div className={styles.cardExpand}>
						<div className={styles.actionGroup} role="group" aria-labelledby={`diagnostics-${node.node_id}`}>
							<h3 id={`diagnostics-${node.node_id}`} className={styles.actionHeading}>Diagnostics</h3>
							<div className={styles.expandActions}>
								<button type="button" className={`${styles.btnSm} mono`} onClick={() => toggleHealth(node.node_id)}>HEALTH</button>
								<button type="button" className={`${styles.btnSm} mono`} onClick={() => toggleMetrics(node.node_id)}>METRICS</button>
								<button type="button" className={`${styles.btnSm} mono`} onClick={() => toggleLogs(node.node_id)}>LOGS</button>
							</div>
						</div>
						{node.can_manage && <div className={styles.actionGroup} role="group" aria-labelledby={`manage-${node.node_id}`}>
							<h3 id={`manage-${node.node_id}`} className={styles.actionHeading}>Manage</h3>
							<div className={styles.expandActions}>
								<button type="button" className={`${styles.btnSm} mono`} onClick={() => togglePause(node)}>{node.paused ? 'RESUME' : 'PAUSE'}</button>
								<button type="button" className={`${styles.btnSm} mono`} onClick={() => openScheduleEditor(node)}>SCHEDULE</button>
								<button type="button" className={`${styles.btnSm} mono`} onClick={() => openTypesEditor(node)}>ACCEPTED TYPES</button>
								<button type="button" className={cx(styles.visibilityToggle, 'mono', node.visibility === 'shared' && styles.shared)} onClick={() => toggleVisibility(node)}>{node.visibility === 'shared' ? 'SHARED' : 'PRIVATE'}</button>
							</div>
						</div>}
						{node.can_manage && <div className={styles.dangerZone} role="group" aria-labelledby={`danger-${node.node_id}`}>
							<h3 id={`danger-${node.node_id}`} className={styles.actionHeading}>Danger zone</h3>
							<button type="button" className={`${styles.btnSm} ${styles.btnDangerSm} mono`} onClick={() => setRemovingNode({ nodeId: node.node_id, name: node.name })}>Remove node</button>
						</div>}

						<div className={styles.expandInfo}>
							<div className={styles.infoRow}>
								<span className={styles.infoLabel}>Node ID</span>
								<span className="mono">{node.node_id}</span>
							</div>
							<div className={styles.infoRow}>
								<span className={styles.infoLabel}>Organization</span>
								<span>{node.org_name || '—'}</span>
							</div>
							<div className={styles.infoRow}>
								<span className={styles.infoLabel}>Accepted</span>
								<span className="mono">{formatTypes(node)}</span>
							</div>
							{!node.can_manage && <div className={styles.infoRow}>
								<span className={styles.infoLabel}>Visibility</span>
								<span className={cx(styles.visibilityBadge, 'mono', node.visibility === 'shared' && styles.shared)}>
									{node.visibility === 'shared' ? 'SHARED' : 'PRIVATE'}
								</span>
							</div>}
							<div className={styles.infoRow}>
								<span className={styles.infoLabel}>Version</span>
								<span className="mono">
									{node.agent_version?.substring(0, 8) || '—'}
								</span>
							</div>
							{node.reputation && (
								<div className={styles.scoreBreakdown}>
									<span className={styles.infoLabel}>Reputation</span>
									<div className={styles.scoreBars}>
										{scoreBar('Success', 'success', bd?.success?.points, 45)}
										{scoreBar('Speed', 'speed', bd?.speed?.points, 20)}
										{scoreBar('Uptime', 'uptime', bd?.uptime?.points, 25)}
										{bd?.transfer && scoreBar('Transfer', 'transfer', bd.transfer.points, 10)}
										{!!bd?.security_penalty?.points && (
											<div className={styles.scoreBarRow}>
												<span className={`${styles.scoreBarLabel} mono`}>Penalty</span>
												<span className={`${styles.scoreBarValue} ${styles.penalty} mono`}>{bd.security_penalty.points}</span>
											</div>
										)}
									</div>
								</div>
							)}
						</div>

						{editingSchedule === node.node_id && (
							<div className={styles.editorPanel}>
								<span className={`${styles.editorTitle} mono`}>
									SCHEDULE
									{scheduleTz && (
										<span className={`${styles.editorTitleTz} mono`}>
											({scheduleTz.abbreviation || scheduleTz.timezone} · server now {scheduleTz.server_time})
										</span>
									)}
								</span>
								<label className={styles.toggleRow}>
									<input
										type="checkbox"
										checked={scheduleEnabled}
										onChange={(e) => setScheduleEnabled(e.target.checked)}
										className={styles.toggle}
									/>{' '}
									Enabled
								</label>
								<div className={styles.editorRow}>
									<input type="time" value={scheduleStart} onChange={(e) => setScheduleStart(e.target.value)} className={`${styles.inputSm} mono`} />
									<span>to</span>
									<input type="time" value={scheduleEnd} onChange={(e) => setScheduleEnd(e.target.value)} className={`${styles.inputSm} mono`} />
								</div>
								<div className={styles.editorActions}>
									<button className={`${styles.btnSm} mono`} onClick={saveSchedule}>SAVE</button>
									<button className={`${styles.btnSm} mono`} onClick={() => setEditingSchedule(null)}>CANCEL</button>
								</div>
							</div>
						)}

						{editingTypes === node.node_id && (
							<div className={styles.editorPanel}>
								<span className={`${styles.editorTitle} mono`}>ACCEPTED TYPES</span>
								<div className={styles.typeToggles}>
									{ALL_JOB_TYPES.map((t) => (
										<label className={styles.typeToggle} key={t.value}>
											<input type="checkbox" checked={selectedTypes.has(t.value)} onChange={() => toggleType(t.value)} />
											<span className="mono">{t.label}</span>
										</label>
									))}
								</div>
								<p className={`${styles.typeHint} mono`}>Empty = accept all types</p>
								<div className={styles.editorActions}>
									<button className={`${styles.btnSm} mono`} onClick={saveTypes}>SAVE</button>
									<button className={`${styles.btnSm} mono`} onClick={() => setEditingTypes(null)}>CANCEL</button>
								</div>
							</div>
						)}

						{viewingHealth === node.node_id && (
							<div className={styles.healthPanel}>
								<div className={`${styles.healthLegend} mono`}>
									<span>
										<span className={styles.legendDot} style={{ background: '#009ADA' }} /> CPU
									</span>
									<span>
										<span className={styles.legendDot} style={{ background: '#fff203' }} /> RAM
									</span>
								</div>
								{healthData.length >= 2 ? (
									<canvas ref={healthCanvas} className={styles.healthCanvas} />
								) : (
									<span className={`mono ${styles.emptyHint}`}>No health data yet</span>
								)}
							</div>
						)}

						{viewingMetrics === node.node_id && (
							<div className={styles.metricsPanel}>
								{metricsData ? (
									<>
										<div className={styles.metricsStats}>
											<div className={styles.metricCard}>
												<span className={`${styles.metricLabel} mono`}>JOBS</span>
												<span className={`${styles.metricValue} mono`}>{metricsData.reputation.stats.completed_jobs}</span>
												<span className={`${styles.metricSub} mono`}>{metricsData.reputation.stats.failed_jobs} failed</span>
											</div>
											<div className={styles.metricCard}>
												<span className={`${styles.metricLabel} mono`}>FRAMES</span>
												<span className={`${styles.metricValue} mono`}>{metricsData.reputation.stats.total_frames.toLocaleString()}</span>
												<span className={`${styles.metricSub} mono`}>
													{formatDuration(metricsData.reputation.stats.total_processing_seconds)} GPU time
												</span>
											</div>
											<div className={styles.metricCard}>
												<span className={`${styles.metricLabel} mono`}>AVG FPS</span>
												<span className={`${styles.metricValue} mono`}>{metricsData.reputation.breakdown.speed.value.toFixed(2)}</span>
											</div>
											<div className={styles.metricCard}>
												<span className={`${styles.metricLabel} mono`}>TRANSFER</span>
												<span className={`${styles.metricValue} mono`}>
													{metricsData.reputation.breakdown.transfer.combined_mbps.toFixed(1)}
												</span>
												<span className={`${styles.metricSub} mono`}>
													DL {metricsData.reputation.breakdown.transfer.download_mbps.toFixed(1)} / UL{' '}
													{metricsData.reputation.breakdown.transfer.upload_mbps.toFixed(1)} MB/s
												</span>
											</div>
										</div>

										{metricsData.jobs.length > 0 ? (
											<div className={styles.metricsHistory}>
												<span className={`${styles.editorTitle} mono`}>RECENT JOBS</span>
												<div className={styles.historyTable}>
													<div className={`${styles.historyHeader} mono`}>
														<span>Type</span>
														<span>Status</span>
														<span>Frames</span>
														<span>FPS</span>
														<span>Duration</span>
													</div>
													{metricsData.jobs.map((job) => (
														<div className={`${styles.historyRow} mono`} key={job.job_id}>
															<span>{formatJobType(job.job_type)}</span>
															<span
																className={cx(
																	job.status === 'completed' && styles.completed,
																	job.status === 'failed' && styles.failed,
																	job.status === 'cancelled' && styles.cancelled,
																)}
															>
																{job.status}
															</span>
															<span>{job.total_frames}</span>
															<span>{job.fps > 0 ? job.fps.toFixed(2) : '-'}</span>
															<span>{formatDuration(job.duration_seconds)}</span>
														</div>
													))}
												</div>
											</div>
										) : (
											<span className={`mono ${styles.emptyHint}`}>No job history yet</span>
										)}
									</>
								) : (
									<span className={`mono ${styles.emptyHint}`}>Failed to load metrics</span>
								)}
							</div>
						)}

						{viewingLogs === node.node_id && <pre className={`${styles.logPanel} mono`}>{logLines.join('\n')}</pre>}
					</div>
				)}
			</div>
		);
	}

	const showGraph = viewMode === 'graph' && !webglUnavailable;
	const selectedNode = selectedNodeId ? nodes.find((n) => n.node_id === selectedNodeId) ?? null : null;
	const panelNode = panelNodeId ? nodes.find((n) => n.node_id === panelNodeId) ?? null : null;
	const statsMarkup = (
		<section className={cx(styles.fleetStats, showGraph && styles.fleetStatsDocked, showGraph && !!selectedNode && styles.fleetStatsShifted, 'mono')} aria-label="Farm summary">
			<div className={styles.stat}><span className={cx(styles.statDot, styles.online)} /> <span><strong>{onlineCount} / {nodes.length}</strong><small>Online</small></span></div>
			<div className={styles.stat}><span className={cx(styles.statDot, styles.busy)} /> <span><strong>{busyCount}</strong><small>Busy</small></span></div>
			<div className={styles.stat}><span><strong>{totalGpus}</strong><small>GPUs · {totalVram.toFixed(0)} GB VRAM</small></span></div>
			<div className={styles.stat}><span><strong>{queuedJobs}</strong><small>Queue</small></span></div>
		</section>
	);

	return (
		<div className={styles.page}>
			<title>Nodes — CorridorKey</title>
			<header className={styles.pageHeader}>
				<div className={styles.headerLeft}>
					<h1 className={styles.pageTitle}>Render Farm</h1>
				</div>
				<div className={styles.headerActions}>
					<div className={`${styles.viewToggle} mono`} role="tablist" aria-label="Node view mode">
						<button
							type="button"
							role="tab"
							id="nodes-tab-graph"
							aria-controls="nodes-panel"
							aria-selected={viewMode === 'graph'}
							className={cx(styles.viewToggleBtn, viewMode === 'graph' && styles.viewToggleActive)}
							onClick={() => changeViewMode('graph')}
						>
							Graph
						</button>
						<button
							type="button"
							role="tab"
							id="nodes-tab-list"
							aria-controls="nodes-panel"
							aria-selected={viewMode === 'list'}
							className={cx(styles.viewToggleBtn, viewMode === 'list' && styles.viewToggleActive)}
							onClick={() => changeViewMode('list')}
						>
							List
						</button>
					</div>
					<button className={`${styles.btnGhost} mono`} onClick={() => refreshNodes()}>Refresh</button>
					<Link href="/nodes/setup" className={`${nodes.length === 0 ? styles.btnGhost : styles.btnPrimary} mono`} data-tour={nodes.length > 0 ? 'nodes-token' : undefined}>+ Add Node</Link>
				</div>
			</header>

			{webglUnavailable && (
				<div className={`${styles.webglNotice} mono`} role="status">
					3D view unavailable — showing list view.
				</div>
			)}

			<div id="nodes-panel" role="tabpanel" aria-labelledby={showGraph ? 'nodes-tab-graph' : 'nodes-tab-list'}>
			{showGraph ? (
				<div className={styles.graphStage}>
					<NodeGraph
						nodes={nodes}
						runningJobs={runningJobs}
						localGpuCount={isAdmin ? localGpus.length : 0}
						selectedNodeId={selectedNodeId}
						onSelectNode={handleSelectNodeFromGraph}
						onWebGLUnavailable={() => setWebglUnavailable(true)}
					/>
					{panelNode && (
						<NodeDetailPanel
							node={panelNode}
							runningJobs={runningJobs}
							open={!!selectedNode}
							onClose={() => handleSelectNodeFromGraph(null)}
							onExited={handlePanelExited}
							onManageNode={handleManageNode}
						/>
					)}
					{statsMarkup}
				</div>
			) : (
				statsMarkup
			)}

			{!showGraph && isAdmin && localGpus.length > 0 && (
				<div className={styles.localCard} data-tour="nodes-local-gpu">
					<div className={styles.localHeader}>
						<span className={`${styles.localLabel} mono`}>LOCAL SERVER GPU</span>
						<label className={styles.toggleRow}>
							<input type="checkbox" checked={localGpuEnabled} onChange={toggleLocalGpu} className={styles.toggle} />
							<span className={`${styles.toggleText} mono`}>{localGpuEnabled ? 'ENABLED' : 'DISABLED'}</span>
						</label>
					</div>
					{!localGpuCapable && localGpuReason && (
						<div className={`${styles.localCpu} mono`}>
							Local GPU unavailable: {localGpuReason}
						</div>
					)}
					<div className={styles.localGpus}>
						{localGpus.map((gpu, i) => (
							<div className={styles.localGpu} key={i}>
								<span className={`${styles.gpuName} mono`}>{gpu.name}</span>
								<div className={styles.vramBarWrap}>
									<div className={styles.vramBar}>
										<div className={styles.vramUsed} style={{ width: `${vramPct(gpu.vram_total_gb, gpu.vram_free_gb)}%` }} />
									</div>
									<span className={`${styles.vramLabel} mono`}>
										{gpu.vram_free_gb?.toFixed(1) ?? 'N/A'} / {gpu.vram_total_gb.toFixed(1)} GB
									</span>
								</div>
							</div>
						))}
					</div>
					{localCpu && (
						<div className={`${styles.localCpu} mono`}>
							CPU: {localCpu.cpu_percent.toFixed(0)}% · RAM: {localCpu.ram_free_gb?.toFixed(1) ?? 'N/A'} / {localCpu.ram_total_gb.toFixed(1)} GB
						</div>
					)}
				</div>
			)}

			{!loaded && nodes.length === 0 ? (loadError ? <LoadError title="Could not load nodes" message={loadError} onRetry={refreshNodes} /> : <LoadingState label="Loading nodes" />) : nodes.length > 0 ? (
				showGraph ? null : <>
					{onlineNodes.length > 0 && (
						<section className={styles.nodeGroup}>
							<header className={styles.groupHeader}>
								<span className={cx(styles.groupDot, styles.online)} />
								<h2 className={`${styles.groupTitle} mono`}>ONLINE</h2>
								<span className={`${styles.groupCount} mono`}>{onlineNodes.length}</span>
							</header>
							<div className={styles.nodeGrid}>{onlineNodes.map(renderNodeCard)}</div>
						</section>
					)}

					{outdatedNodes.length > 0 && (
						<section className={styles.nodeGroup}>
							<header className={styles.groupHeader}>
								<span className={cx(styles.groupDot, styles.outdated)} />
								<h2 className={`${styles.groupTitle} mono`}>OUTDATED</h2>
								<span className={`${styles.groupCount} mono`}>{outdatedNodes.length}</span>
								<span className={`${styles.groupHint} mono`}>update to rejoin online</span>
							</header>
							<div className={styles.nodeGrid}>{outdatedNodes.map(renderNodeCard)}</div>
						</section>
					)}

					{offlineNodes.length > 0 && (
						<section className={cx(styles.nodeGroup, offlineCollapsed && styles.collapsed)}>
							<button
								type="button"
								className={`${styles.groupHeader} ${styles.groupToggle} mono`}
								onClick={() => setOfflineCollapsed(!offlineCollapsed)}
							>
								<span className={cx(styles.groupDot, styles.offline)} />
								<h2 className={`${styles.groupTitle} mono`}>OFFLINE</h2>
								<span className={`${styles.groupCount} mono`}>{offlineNodes.length}</span>
								<span className={`${styles.groupChevron} mono`}>{offlineCollapsed ? '▸' : '▾'}</span>
							</button>
							{!offlineCollapsed && <div className={styles.nodeGrid}>{offlineNodes.map(renderNodeCard)}</div>}
						</section>
					)}
				</>
			) : (
				<EmptyState title="Connect your first render node" hint="Install the node agent on a workstation to add GPU capacity to your organization." action={<div className={styles.emptyActions}><Link href="/nodes/setup" className={`${styles.btnPrimary} mono`} data-tour="nodes-token">Set up a node</Link><Link href="/nodes/setup#requirements" className={styles.requirementsLink}>Node requirements</Link></div>} />
			)}
			</div>
			{removingNode && <ConfirmDialog role="alertdialog" danger title={`Remove ${removingNode.name}?`} body="The node is disconnected and will not reconnect until its agent is restarted and registers again." confirmLabel="Remove node" typedConfirm={removingNode.name} onCancel={() => setRemovingNode(null)} onConfirm={removeNode} />}
		</div>
	);
}
