'use client';

import { useEffect, useId, useRef } from 'react';
import type { Job } from '@/lib/api';
import type { NodeInfo } from '@/lib/stores/nodes';
import {
	formatRelativeHeartbeat,
	getNodeStatus,
	getNodeStatusLabel,
	resolveNodeActivity,
} from '@/lib/nodeGraph';
import styles from './NodeDetailPanel.module.css';

export interface NodeDetailPanelProps {
	node: NodeInfo;
	runningJobs: Job[];
	/** False while the panel slides out; it stays mounted until onExited. */
	open?: boolean;
	onClose: () => void;
	/** Called when the slide-out finishes, so the parent can unmount it. */
	onExited?: () => void;
	onManageNode: (nodeId: string) => void;
}

function vramPct(total: number, free: number): number {
	if (!total || total <= 0) return 0;
	return Math.min(100, Math.max(0, ((total - free) / total) * 100));
}

function formatAcceptedTypes(types: string[]): string {
	if (!types || types.length === 0) return 'All types';
	const labels: Record<string, string> = { inference: 'Inference' };
	return types.map((t) => labels[t] ?? t).join(', ');
}

function scoreBar(label: string, kind: 'success' | 'speed' | 'uptime' | 'transfer', points: number | undefined, max: number) {
	const value = points ?? 0;
	const pct = Math.min(100, Math.max(0, (value / max) * 100));
	return (
		<div className={styles.scoreBarRow}>
			<span className={`${styles.scoreBarLabel} mono`}>{label}</span>
			<div className={styles.scoreBar}>
				<div className={`${styles.scoreBarFill} ${styles[kind]}`} style={{ width: `${pct}%` }} />
			</div>
			<span className={`${styles.scoreBarValue} mono`}>
				{value}/{max}
			</span>
		</div>
	);
}

export default function NodeDetailPanel({ node, runningJobs, open = true, onClose, onExited, onManageNode }: NodeDetailPanelProps) {
	const titleId = useId();
	const panelRef = useRef<HTMLDivElement | null>(null);
	const wasOpenRef = useRef(false);

	useEffect(() => {
		// Move focus into the panel when it opens. preventScroll stops the
		// browser scrolling the page, which would jolt the graph.
		if (open && !wasOpenRef.current && panelRef.current) {
			panelRef.current.focus({ preventScroll: true });
		}
		wasOpenRef.current = open;
	}, [open]);

	useEffect(() => {
		if (open || !onExited) return;
		// Fallback for when transitionend never fires (reduced motion, hidden tab).
		const timer = window.setTimeout(onExited, 320);
		return () => window.clearTimeout(timer);
	}, [open, onExited]);

	useEffect(() => {
		if (!open) return;
		function onKeyDown(ev: KeyboardEvent) {
			if (ev.key === 'Escape') {
				ev.preventDefault();
				onClose();
			}
		}
		window.addEventListener('keydown', onKeyDown);
		return () => window.removeEventListener('keydown', onKeyDown);
	}, [open, onClose]);

	const status = getNodeStatus(node);
	const activity = resolveNodeActivity(node, runningJobs);
	const isOutdated = node.version_match === false || node.version_ok === false;
	const bd = node.reputation?.breakdown;
	const cpu = node.cpu_stats;
	const hasCpu = cpu && typeof cpu.ram_total_gb === 'number' && cpu.ram_total_gb > 0;
	const phaseKey = activity.phase ?? 'idle';

	return (
		<aside
			ref={panelRef}
			tabIndex={-1}
			role="dialog"
			aria-modal="false"
			aria-labelledby={titleId}
			aria-hidden={open ? undefined : true}
			inert={open ? undefined : true}
			className={`${styles.panel} ${open ? '' : styles.closed}`}
			data-node-detail-panel={node.node_id}
			onTransitionEnd={(ev) => {
				if (!open && ev.target === ev.currentTarget && ev.propertyName === 'transform') onExited?.();
			}}
		>
			<header className={styles.header}>
				<div className={styles.headerMeta}>
					<div className={styles.titleRow}>
						<h2 id={titleId} className={styles.title}>{node.name}</h2>
						<span className={`${styles.statusPill} ${styles[status]} mono`}>
							<span className={styles.statusDot} />
							{getNodeStatusLabel(status)}
						</span>
					</div>
					{node.org_name && <span className={styles.orgName}>{node.org_name}</span>}
				</div>
				<button type="button" className={styles.closeBtn} aria-label="Close node details" onClick={onClose}>
					×
				</button>
			</header>

			<div className={styles.body}>
				<section className={styles.section} aria-label="Current activity">
					<h3 className={`${styles.sectionTitle} mono`}>Current activity</h3>
					<div className={styles.activityCard}>
						<div className={styles.activityTop}>
							<span className={`${styles.phaseBadge} ${styles[phaseKey]} mono`}>{activity.label}</span>
							{activity.progressRatio !== null && (
								<span className={`${styles.progressPct} mono`}>{Math.round(activity.progressRatio * 100)}%</span>
							)}
						</div>
						{activity.phase && activity.progressRatio !== null && (
							<div className={styles.progressTrack}>
								<div
									className={`${styles.progressFill} ${styles[activity.phase]}`}
									style={{ width: `${Math.round(activity.progressRatio * 100)}%` }}
								/>
							</div>
						)}
						{activity.clipName && (
							<div className={`${styles.metaPair} mono`}>
								<span className={styles.metaLabel}>Clip</span>
								<span className={styles.metaValue}>{activity.clipName}</span>
							</div>
						)}
						{activity.jobId && (
							<div className={`${styles.metaPair} mono`}>
								<span className={styles.metaLabel}>Job</span>
								<span className={styles.metaValue}>{activity.jobId}</span>
							</div>
						)}
					</div>
				</section>

				<section className={styles.section} aria-label="GPUs">
					<h3 className={`${styles.sectionTitle} mono`}>GPUs</h3>
					<div className={styles.gpuList}>
						{node.gpus?.length > 0 ? (
							node.gpus.map((gpu) => {
								const used = Math.max(0, gpu.vram_total_gb - gpu.vram_free_gb);
								const slotBadge = gpu.phase ?? gpu.status ?? 'idle';
								return (
									<div key={gpu.index} className={styles.gpuItem}>
										<div className={styles.gpuTop}>
											<span className={`${styles.gpuName} mono`}>{gpu.name}</span>
											<span className={`${styles.slotState} ${styles[slotBadge] ?? ''} mono`}>{slotBadge}</span>
										</div>
										<div className={styles.vramRow}>
											<div className={styles.vramBar}>
												<div className={styles.vramFill} style={{ width: `${vramPct(gpu.vram_total_gb, gpu.vram_free_gb)}%` }} />
											</div>
											<span className={`${styles.vramText} mono`}>
												{used.toFixed(1)} / {gpu.vram_total_gb.toFixed(1)} GB
											</span>
										</div>
									</div>
								);
							})
						) : node.gpu_name ? (
							<div className={styles.gpuItem}>
								<div className={styles.gpuTop}>
									<span className={`${styles.gpuName} mono`}>{node.gpu_name}</span>
									<span className={`${styles.slotState} mono`}>{status}</span>
								</div>
								<div className={styles.vramRow}>
									<div className={styles.vramBar}>
										<div className={styles.vramFill} style={{ width: `${vramPct(node.vram_total_gb, node.vram_free_gb)}%` }} />
									</div>
									<span className={`${styles.vramText} mono`}>
										{Math.max(0, node.vram_total_gb - node.vram_free_gb).toFixed(1)} / {node.vram_total_gb.toFixed(1)} GB
									</span>
								</div>
							</div>
						) : (
							<span className={`${styles.metaValue} mono`}>No GPUs reported</span>
						)}
					</div>
				</section>

				<section className={styles.section} aria-label="Reputation">
					<h3 className={`${styles.sectionTitle} mono`}>Reputation</h3>
					<div className={styles.repRow}>
						<div className={styles.repScoreBox}>
							<span className={`${styles.repScore} mono`}>{node.reputation?.score ?? '—'}</span>
							<span className={`${styles.repSub} mono`}>Score</span>
						</div>
						<div className={styles.scoreBars}>
							{scoreBar('Success', 'success', bd?.success?.points, 45)}
							{scoreBar('Speed', 'speed', bd?.speed?.points, 20)}
							{scoreBar('Uptime', 'uptime', bd?.uptime?.points, 25)}
							{scoreBar('Transfer', 'transfer', bd?.transfer?.points, 10)}
							{!!bd?.security_penalty?.points && (
								<div className={styles.scoreBarRow}>
									<span className={`${styles.scoreBarLabel} mono`}>Penalty</span>
									<span className={`${styles.scoreBarValue} ${styles.penalty} mono`}>{bd.security_penalty.points}</span>
								</div>
							)}
						</div>
					</div>
				</section>

				<section className={styles.section} aria-label="System">
					<h3 className={`${styles.sectionTitle} mono`}>System</h3>
					<div className={`${styles.sysGrid} mono`}>
						{hasCpu && (
							<>
								<div className={styles.metaPair}>
									<span className={styles.metaLabel}>CPU</span>
									<span className={styles.metaValue}>{cpu.cpu_percent.toFixed(0)}%</span>
								</div>
								<div className={styles.metaPair}>
									<span className={styles.metaLabel}>RAM</span>
									<span className={styles.metaValue}>
										{cpu.ram_used_gb.toFixed(1)} / {cpu.ram_total_gb.toFixed(1)} GB
									</span>
								</div>
							</>
						)}
						<div className={styles.metaPair}>
							<span className={styles.metaLabel}>Version</span>
							<span className={styles.metaValue}>
								{node.agent_version?.substring(0, 8) || '—'}
								{isOutdated && <span className={styles.outdatedTag}>Outdated</span>}
							</span>
						</div>
						<div className={styles.metaPair}>
							<span className={styles.metaLabel}>Model</span>
							<span className={`${styles.metaValue} ${node.model_compiled ? styles.compiledTag : ''}`}>
								{node.model_compiled ? 'Compiled' : 'Not compiled'}
							</span>
						</div>
						<div className={styles.metaPair}>
							<span className={styles.metaLabel}>Accepted</span>
							<span className={styles.metaValue}>{formatAcceptedTypes(node.accepted_types)}</span>
						</div>
						<div className={styles.metaPair}>
							<span className={styles.metaLabel}>Heartbeat</span>
							<span className={styles.metaValue}>{formatRelativeHeartbeat(node.last_heartbeat)}</span>
						</div>
						{node.schedule?.enabled && (
							<div className={styles.metaPair}>
								<span className={styles.metaLabel}>Schedule</span>
								<span className={styles.metaValue}>
									{node.schedule.start}–{node.schedule.end}
								</span>
							</div>
						)}
					</div>
				</section>
			</div>

			<footer className={styles.footer}>
				<button type="button" className={`${styles.manageBtn} mono`} onClick={() => onManageNode(node.node_id)}>
					Manage node
				</button>
			</footer>
		</aside>
	);
}
