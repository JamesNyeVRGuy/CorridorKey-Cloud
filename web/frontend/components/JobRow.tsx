'use client';

import { useState } from 'react';
import type { KeyboardEvent } from 'react';
import { api } from '@/lib/api';
import type { Job } from '@/lib/api';
import { formatBytes, formatUploadPassLabel } from '@/lib/uploadProgress';
import { dismissJob, refreshJobs } from '@/lib/stores/jobs';
import { toast } from '@/lib/stores/toasts';
import ProgressBar from './ProgressBar';
import styles from './JobRow.module.css';

function errMsg(e: unknown): string {
	return e instanceof Error ? e.message : String(e);
}

function formatDuration(seconds: number): string {
	if (seconds <= 0) return '—';
	if (seconds < 60) return `${seconds.toFixed(1)}s`;
	const m = Math.floor(seconds / 60);
	const s = Math.round(seconds % 60);
	if (m < 60) return `${m}m ${s}s`;
	const h = Math.floor(m / 60);
	return `${h}h ${m % 60}m`;
}

const typeLabels: Record<string, string> = {
	inference: 'Inference',
	gvm_alpha: 'GVM Alpha',
	videomama_alpha: 'VideoMaMa',
	preview_reprocess: 'Preview',
	video_extract: 'Extract',
	video_stitch: 'Stitch',
};

const statusColors: Record<string, string> = {
	running: 'var(--state-running)',
	queued: 'var(--state-queued)',
	completed: 'var(--state-complete)',
	cancelled: 'var(--state-cancelled)',
	failed: 'var(--state-failed)',
};

interface JobRowProps {
	job: Job;
	showCancel?: boolean;
	showDismiss?: boolean;
	queueIndex?: number;
}

export default function JobRow({
	job,
	showCancel = false,
	showDismiss = false,
	queueIndex = -1,
}: JobRowProps) {
	const [expanded, setExpanded] = useState(false);
	const [logDetail, setLogDetail] = useState<string | null>(null);

	const isQueued = job.status === 'queued';
	const isRunning = job.status === 'running';
	const isFailed = job.status === 'failed';
	const isFirstPass = isRunning && job.phase === 'first_pass';
	const isKeying = isRunning && job.phase === 'keying';
	const isUploading = isRunning && job.phase === 'uploading';
	const label = typeLabels[job.job_type] ?? job.job_type;
	const statusColor = isFirstPass
		? 'var(--progress-prepass)'
		: isUploading
			? 'var(--progress-uploading)'
			: (statusColors[job.status] ?? 'var(--text-tertiary)');

	async function handleCancel() {
		try {
			if (job.shard_group && job.shard_total > 1) {
				await api.jobs.cancelShardGroup(job.shard_group);
			} else {
				await api.jobs.cancel(job.id);
			}
			refreshJobs();
		} catch (e) {
			toast.error(errMsg(e));
		}
	}

	async function handleRetryShards() {
		if (!job.shard_group) return;
		try {
			await api.jobs.retryShardGroup(job.shard_group);
			refreshJobs();
		} catch (e) {
			toast.error(errMsg(e));
		}
	}

	async function moveUp() {
		if (queueIndex > 0) {
			try {
				await api.jobs.move(job.id, queueIndex - 1);
				refreshJobs();
			} catch (e) {
				toast.error(errMsg(e));
			}
		}
	}

	async function moveDown() {
		try {
			await api.jobs.move(job.id, queueIndex + 1);
			refreshJobs();
		} catch (e) {
			toast.error(errMsg(e));
		}
	}

	async function toggleLog() {
		if (!isFailed) return;
		const next = !expanded;
		setExpanded(next);
		if (next && !logDetail) {
			try {
				const log = await api.jobs.getLog(job.id);
				setLogDetail(JSON.stringify(log, null, 2));
			} catch {
				setLogDetail(job.error_message ?? 'No details available');
			}
		}
	}

	function onKeyDown(e: KeyboardEvent<HTMLDivElement>) {
		if (e.key === 'Enter' || e.key === ' ') {
			e.preventDefault();
			toggleLog();
		}
	}

	// Action buttons live inside the clickable row; keep their clicks from toggling the log.
	const stop = (fn: () => void) => (e: React.MouseEvent) => {
		e.stopPropagation();
		fn();
	};

	const rowClasses = [styles['job-row']];
	if (isRunning) rowClasses.push(styles.running);
	if (isFirstPass) rowClasses.push(styles.prepass);
	if (isUploading) rowClasses.push(styles.uploading);
	if (isFailed) rowClasses.push(styles.failed);

	return (
		<div
			className={rowClasses.join(' ')}
			role="button"
			tabIndex={0}
			onClick={toggleLog}
			onKeyDown={onKeyDown}
		>
			<div className={`${styles['job-type']} mono`}>
				<span
					className={styles['type-dot']}
					style={{ background: statusColor, boxShadow: `0 0 6px ${statusColor}` }}
				/>
				{label}
				{job.shard_total > 1 && (
					<span className={styles['shard-badge']}>
						{job.shard_index + 1}/{job.shard_total}
					</span>
				)}
			</div>

			<div className={styles['job-info']}>
				<span className={styles['job-clip']}>{job.clip_name}</span>
				{isRunning ? (
					<>
						<ProgressBar
							current={job.current_frame}
							total={job.total_frames}
							startedAt={job.started_at > 0 ? job.started_at * 1000 : null}
							uploadPass={job.upload_pass}
							phase={job.phase}
							phaseCurrent={job.phase_current}
							phaseTotal={job.phase_total}
						/>
						<div className={`${styles['job-stats']} mono`}>
							{isFirstPass ? (
								<>
									<span className={styles['prepass-text']}>
										{(job.phase_total ?? 0) > 0
											? `First pass · window ${job.phase_current ?? 0} of ${job.phase_total}`
											: 'First pass'}
									</span>
									{job.total_frames > 0 && (
										<>
											<span className={styles['stat-sep']}>&bull;</span>
											<span>{job.total_frames} frames</span>
										</>
									)}
									<span className={styles['stat-sep']}>&bull;</span>
									<span>{formatDuration(job.duration_seconds)}</span>
								</>
							) : isUploading ? (
								<>
									<span className={styles['uploading-text']}>
										{(job.phase_total ?? 0) > 0
											? (job.phase_current ?? 0) === 0
												? `${formatUploadPassLabel(job.upload_pass)} · preparing…`
												: `${formatUploadPassLabel(job.upload_pass)} · ${Math.min(100, Math.round(((job.phase_current ?? 0) / (job.phase_total ?? 1)) * 100))}% (${formatBytes(job.phase_current ?? 0)} / ${formatBytes(job.phase_total ?? 0)})`
											: formatUploadPassLabel(job.upload_pass)}
									</span>
									<span className={styles['stat-sep']}>&bull;</span>
									<span>{formatDuration(job.duration_seconds)}</span>
								</>
							) : isKeying ? (
								<>
									<span>
										Keying · {job.current_frame} of {job.total_frames} frames
									</span>
									<span className={styles['stat-sep']}>&bull;</span>
									<span>{job.fps} fps</span>
									<span className={styles['stat-sep']}>&bull;</span>
									<span>{formatDuration(job.duration_seconds)}</span>
								</>
							) : (
								<>
									<span>
										{job.current_frame}/{job.total_frames} frames
									</span>
									<span className={styles['stat-sep']}>&bull;</span>
									<span>{job.fps} fps</span>
									<span className={styles['stat-sep']}>&bull;</span>
									<span>{formatDuration(job.duration_seconds)}</span>
								</>
							)}
						</div>
					</>
				) : job.status === 'completed' ? (
					<div className={`${styles['job-stats']} mono`}>
						<span className={styles['job-status']} style={{ color: statusColor }}>
							COMPLETED
						</span>
						<span className={styles['stat-sep']}>&bull;</span>
						<span>{job.total_frames} frames</span>
						<span className={styles['stat-sep']}>&bull;</span>
						<span>{job.fps} fps</span>
						<span className={styles['stat-sep']}>&bull;</span>
						<span>{formatDuration(job.duration_seconds)}</span>
					</div>
				) : isQueued && job.queue_position ? (
					<span className={`${styles['job-status']} mono`} style={{ color: statusColor }} data-tour="jobs-queue">
						QUEUED #{job.queue_position}
						{job.estimated_wait_seconds ? (
							<span className={styles['queue-eta']}>
								~{formatDuration(job.estimated_wait_seconds)}
							</span>
						) : null}
					</span>
				) : (
					<span className={`${styles['job-status']} mono`} style={{ color: statusColor }}>
						{job.status.toUpperCase()}
					</span>
				)}
			</div>

			<div className={styles['job-actions']}>
				{job.claimed_by && (
					<span
						className={`${styles['job-node']} mono`}
						title={`Processed by ${job.claimed_by}`}
					>
						{job.claimed_by}
					</span>
				)}
				<span className={`${styles['job-id']} mono`}>{job.id}</span>
				{isQueued && queueIndex >= 0 && (
					<>
						<button
							className={styles['move-btn']}
							onClick={stop(moveUp)}
							title="Move up"
							disabled={queueIndex === 0}
						>
							<svg width="12" height="12" viewBox="0 0 12 12" fill="none">
								<path d="M6 2.5L2.5 6.5h7L6 2.5z" fill="currentColor" />
							</svg>
						</button>
						<button className={styles['move-btn']} onClick={stop(moveDown)} title="Move down">
							<svg width="12" height="12" viewBox="0 0 12 12" fill="none">
								<path d="M6 9.5L2.5 5.5h7L6 9.5z" fill="currentColor" />
							</svg>
						</button>
					</>
				)}
				{isFailed && job.shard_group && job.shard_total > 1 && (
					<button
						className={styles['retry-btn']}
						onClick={stop(handleRetryShards)}
						title="Retry failed shards"
					>
						<svg width="14" height="14" viewBox="0 0 14 14" fill="none">
							<path
								d="M12 7a5 5 0 11-1.5-3.5M12 2v3h-3"
								stroke="currentColor"
								strokeWidth="1.3"
								strokeLinecap="round"
								strokeLinejoin="round"
							/>
						</svg>
					</button>
				)}
				{showCancel && (job.status === 'running' || job.status === 'queued') && (
					<button
						className={styles['cancel-btn']}
						data-tour="jobs-cancel"
						onClick={stop(handleCancel)}
						title={job.shard_total > 1 ? 'Cancel all shards' : 'Cancel job'}
					>
						<svg width="14" height="14" viewBox="0 0 14 14" fill="none">
							<path
								d="M3.5 3.5l7 7M10.5 3.5l-7 7"
								stroke="currentColor"
								strokeWidth="1.5"
								strokeLinecap="round"
							/>
						</svg>
					</button>
				)}
				{showDismiss && !isRunning && !isQueued && (
					<button
						className={styles['dismiss-btn']}
						onClick={stop(() => dismissJob(job.id))}
						title="Remove from history"
					>
						<svg width="12" height="12" viewBox="0 0 12 12" fill="none">
							<path d="M2 2l8 8M10 2l-8 8" stroke="currentColor" strokeWidth="1.2" strokeLinecap="round" />
						</svg>
					</button>
				)}
			</div>

			{job.error_message && (
				<div className={`${styles['job-error']} mono`}>
					{job.error_message}
					{isFailed && (
						<span className={styles['expand-hint']}>
							{expanded ? '▲ collapse' : '▼ click for details'}
						</span>
					)}
				</div>
			)}
			{expanded && logDetail && <pre className={`${styles['job-log']} mono`}>{logDetail}</pre>}
		</div>
	);
}
