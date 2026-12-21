'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import type { ChangeEvent, CSSProperties } from 'react';
import Link from 'next/link';
import { useParams, useRouter } from 'next/navigation';
import FrameViewer from '@/components/FrameViewer';
import InferenceForm from '@/components/InferenceForm';
import { api, getFileTransferBase } from '@/lib/api';
import type { Clip, InferenceParams, OutputConfig } from '@/lib/api';
import { getActiveOrgId } from '@/lib/auth';
import { refreshClips, useClips } from '@/lib/stores/clips';
import { refreshJobs, useJobs } from '@/lib/stores/jobs';
import { useAutoShard, useDefaultOutputConfig, useDefaultParams } from '@/lib/stores/settings';
import { toast } from '@/lib/stores/toasts';
import styles from './page.module.css';

type CostEstimates = Record<string, { estimated_gpu_minutes: number; estimated_wall_clock_seconds: number }>;

function cx(...names: (string | false | null | undefined)[]): string {
	return names.filter(Boolean).join(' ');
}

function errMsg(e: unknown): string {
	return e instanceof Error ? e.message : String(e);
}

function downloadUrl(clipName: string, pass: string): string {
	const params = new URLSearchParams();
	const token = localStorage.getItem('ck:auth_token');
	if (token) params.set('token', token);
	const orgId = getActiveOrgId();
	if (orgId) params.set('org', orgId);
	return `${getFileTransferBase()}/api/preview/${encodeURIComponent(clipName)}/${pass}/download?${params.toString()}`;
}

const UPLOAD_ICON = (
	<svg width="14" height="14" viewBox="0 0 14 14" fill="none"><path d="M7 2v8M3 6l4-4 4 4" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round" /><path d="M2 11h10" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" /></svg>
);

export default function ClipDetailPage() {
	const router = useRouter();
	const routeParams = useParams<{ name: string }>();
	const clipName = useMemo(() => {
		try {
			return decodeURIComponent(routeParams.name);
		} catch {
			return routeParams.name;
		}
	}, [routeParams.name]);

	const autoShard = useAutoShard((s) => s);
	const runningJobs = useJobs((s) => s.runningJobs);
	const queuedJobs = useJobs((s) => s.queuedJobs);
	const allClips = useClips((s) => s.clips);

	const [clip, setClip] = useState<Clip | null>(null);
	const [loading, setLoading] = useState(true);
	const [error, setError] = useState<string | null>(null);
	const [submitting, setSubmitting] = useState(false);
	const [uploadingAlpha, setUploadingAlpha] = useState(false);
	const [uploadingMask, setUploadingMask] = useState(false);
	const [deleting, setDeleting] = useState(false);
	const [costEstimates, setCostEstimates] = useState<CostEstimates>({});
	// Snapshot of the persisted defaults, taken once when the page mounts.
	const [params, setParams] = useState<InferenceParams>(() => ({ ...useDefaultParams.getState() }));
	const [outputConfig, setOutputConfig] = useState<OutputConfig>(() => ({ ...useDefaultOutputConfig.getState() }));

	// Fetch the clip plus cost estimates for all job types (no state writes).
	const fetchClip = useCallback(async () => {
		const c = await api.clips.get(clipName);
		const estimates: CostEstimates = {};
		if (c.frame_count > 0) {
			const types = ['inference', 'gvm_alpha', 'videomama_alpha'];
			const shards = autoShard ? 0 : 1;
			await Promise.all(
				types.map(async (t) => {
					try {
						estimates[t] = await api.jobs.estimate(t, c.frame_count, shards);
					} catch {
						/* ignore */
					}
				})
			);
		}
		return { clip: c, estimates };
	}, [clipName, autoShard]);

	const loadClip = useCallback(async () => {
		setLoading(true);
		setError(null);
		try {
			const res = await fetchClip();
			setClip(res.clip);
			if (res.clip.frame_count > 0) setCostEstimates(res.estimates);
		} catch (e) {
			setError(errMsg(e));
		} finally {
			setLoading(false);
		}
	}, [fetchClip]);

	// Initial load (and reload if the route param changes).
	useEffect(() => {
		let cancelled = false;
		fetchClip()
			.then((res) => {
				if (cancelled) return;
				setClip(res.clip);
				setError(null);
				if (res.clip.frame_count > 0) setCostEstimates(res.estimates);
			})
			.catch((e) => {
				if (!cancelled) setError(errMsg(e));
			})
			.finally(() => {
				if (!cancelled) setLoading(false);
			});
		return () => {
			cancelled = true;
		};
	}, [fetchClip]);

	// Auto-refresh when the clips store updates (e.g. job completes via WebSocket)
	useEffect(() => {
		if (allClips.length > 0 && !loading) {
			const updated = allClips.find((c) => c.name === clipName);
			if (updated && clip && updated.state !== clip.state) {
				loadClip();
			}
		}
	}, [allClips, loading, clip, clipName, loadClip]);

	const availablePasses = useMemo(() => {
		const passes = ['input'];
		if (clip?.alpha_asset) passes.push('alpha');
		if (clip?.has_outputs) passes.push('fg', 'matte', 'comp', 'processed');
		return passes;
	}, [clip]);

	const canExtract = clip?.state === 'EXTRACTING';
	const canRunInference = clip?.state === 'READY' || clip?.state === 'COMPLETE';
	const canRunGVM = clip?.state === 'RAW' || clip?.state === 'READY' || clip?.state === 'COMPLETE';
	const canRunVideoMaMa = clip?.state === 'MASKED';
	const canRunPipeline = clip?.state === 'EXTRACTING' || clip?.state === 'RAW' || clip?.state === 'READY';

	// Track render progress for this clip's active job
	const activeJobForClip =
		runningJobs.find((j) => j.clip_name === clipName && j.status === 'running') ??
		queuedJobs.find((j) => j.clip_name === clipName) ??
		null;
	const completedFrames =
		activeJobForClip && activeJobForClip.status === 'running' ? activeJobForClip.current_frame : -1;

	async function submit(action: () => Promise<unknown>, successMessage?: string) {
		if (!clip) return;
		setSubmitting(true);
		try {
			await action();
			if (successMessage) toast.success(successMessage);
			await refreshJobs();
		} catch (e) {
			toast.error(errMsg(e));
		} finally {
			setSubmitting(false);
		}
	}

	const runPipeline = () =>
		submit(() => api.jobs.submitPipeline([clip!.name], 'gvm', params, outputConfig), 'Pipeline started');
	const extractFrames = () => submit(() => api.jobs.submitExtract([clip!.name]));
	const runInference = () =>
		submit(() =>
			autoShard
				? api.jobs.submitShardedInference([clip!.name], params, outputConfig)
				: api.jobs.submitInference([clip!.name], params, outputConfig)
		);
	const runGVM = () => submit(() => api.jobs.submitGVM([clip!.name]));
	const runVideoMaMa = () => submit(() => api.jobs.submitVideoMaMa([clip!.name]));

	async function onMaskUpload(e: ChangeEvent<HTMLInputElement>) {
		const input = e.target;
		if (!input.files?.length || !clip) return;
		setUploadingMask(true);
		try {
			await api.upload.mask(clip.name, input.files[0]);
			toast.success('VideoMaMa mask uploaded');
			await refreshClips();
			await loadClip();
		} catch (err) {
			toast.error(errMsg(err));
		} finally {
			setUploadingMask(false);
			input.value = '';
		}
	}

	async function onAlphaUpload(e: ChangeEvent<HTMLInputElement>) {
		const input = e.target;
		if (!input.files?.length || !clip) return;
		setUploadingAlpha(true);
		try {
			await api.upload.alpha(clip.name, input.files[0]);
			await refreshClips();
			await loadClip();
		} catch (err) {
			toast.error(errMsg(err));
		} finally {
			setUploadingAlpha(false);
			input.value = '';
		}
	}

	async function deleteClip() {
		if (!clip || !confirm(`Delete clip "${clip.name}" and all its files? This cannot be undone.`)) return;
		setDeleting(true);
		try {
			await api.clips.delete(clip.name);
			await refreshClips();
			router.push('/clips');
		} catch (e) {
			toast.error(errMsg(e));
		} finally {
			setDeleting(false);
		}
	}

	return (
		<div className={styles.page}>
			<div className={styles['page-header']}>
				<Link href="/clips" className={styles['back-link']}>
					<svg width="14" height="14" viewBox="0 0 14 14" fill="none"><path d="M9 3L5 7l4 4" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round" /></svg>
					Clips
				</Link>
				<h1 className={styles['page-title']}>{clipName}</h1>
				{clip && (
					<span
						className={cx(styles['state-pill'], 'mono')}
						style={{ '--pill-color': `var(--state-${clip.state.toLowerCase()})` } as CSSProperties}
					>
						{clip.state}
					</span>
				)}
			</div>

			{loading ? (
				<div className={styles['loading-state']}>Loading...</div>
			) : error ? (
				<div className={cx(styles['error-banner'], 'mono')}>{error}</div>
			) : clip ? (
				<div className={styles['detail-layout']}>
					<div className={styles['detail-main']}>
						<FrameViewer
							clipName={clip.name}
							frameCount={clip.frame_count}
							availablePasses={availablePasses}
							completedFrames={completedFrames}
						/>

						<div className={styles['clip-info']} data-tour="clip-state">
							<div className={styles['info-row']}>
								<span className={cx(styles['info-label'], 'mono')}>FRAMES</span>
								<span className={styles['info-val']}>{clip.frame_count}</span>
							</div>
							{clip.completed_frames > 0 && (
								<div className={styles['info-row']}>
									<span className={cx(styles['info-label'], 'mono')}>COMPLETED</span>
									<span className={styles['info-val']} style={{ color: 'var(--state-complete)' }}>{clip.completed_frames}</span>
								</div>
							)}
							{clip.input_asset && (
								<div className={styles['info-row']}>
									<span className={cx(styles['info-label'], 'mono')}>INPUT TYPE</span>
									<span className={styles['info-val']}>{clip.input_asset.asset_type}</span>
								</div>
							)}
							{clip.alpha_asset && (
								<div className={styles['info-row']}>
									<span className={cx(styles['info-label'], 'mono')}>ALPHA FRAMES</span>
									<span className={styles['info-val']}>{clip.alpha_asset.frame_count}</span>
								</div>
							)}
							{clip.error_message && (
								<div className={styles['info-row']}>
									<span className={cx(styles['info-label'], 'mono')}>ERROR</span>
									<span className={styles['info-val']} style={{ color: 'var(--state-error)' }}>{clip.error_message}</span>
								</div>
							)}
						</div>
					</div>

					<div className={styles['detail-sidebar']}>
						<InferenceForm
							params={params}
							outputConfig={outputConfig}
							onParamsChange={setParams}
							onOutputConfigChange={setOutputConfig}
						/>

						<div className={styles['action-buttons']}>
							{clip.has_outputs ? (
								<>
									{/* Post-inference: download + reprocess side by side */}
									<div className={styles['hero-row']} data-tour="clip-download">
										<a href={downloadUrl(clip.name, 'processed')} className={cx(styles.btn, styles['btn-hero'], styles['download-hero'])}>
											<svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="M8 2v8M4 7l4 4 4-4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" /><path d="M2 12h12" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" /></svg>
											Download EXR
										</a>
										{canRunPipeline && (
											<button type="button" className={cx(styles.btn, styles['btn-muted'])} onClick={runPipeline} disabled={submitting}>
												Re-run Pipeline
											</button>
										)}
									</div>
									<div className={cx(styles['download-passes'], 'mono')}>
										<a href={downloadUrl(clip.name, 'fg')} className={styles['pass-dl']}>FG</a>
										<a href={downloadUrl(clip.name, 'matte')} className={styles['pass-dl']}>Matte</a>
										<a href={downloadUrl(clip.name, 'comp')} className={styles['pass-dl']}>Comp</a>
									</div>
								</>
							) : canRunPipeline ? (
								<>
									<button type="button" className={cx(styles.btn, styles['btn-hero'])} onClick={runPipeline} disabled={submitting} data-tour="clip-pipeline">
										Run Full Pipeline
									</button>
									<div className={cx(styles['divider-label'], 'mono')} data-tour="clip-individual">OR RUN INDIVIDUAL STEPS</div>
								</>
							) : null}

							{Object.keys(costEstimates).length > 0 && clip.frame_count > 0 && (
								<div className={cx(styles['cost-estimate'], 'mono')} data-tour="clip-cost">
									<span className={styles['est-label']}>Estimated GPU cost ({clip.frame_count} frames):</span>
									{costEstimates.inference && (
										<span className={styles['est-row']}>Inference: ~{costEstimates.inference.estimated_gpu_minutes} min</span>
									)}
									{costEstimates.gvm_alpha && (
										<span className={styles['est-row']}>GVM Alpha: ~{costEstimates.gvm_alpha.estimated_gpu_minutes} min</span>
									)}
									{costEstimates.inference && costEstimates.gvm_alpha && (
										<span className={styles['est-total']}>
											Full pipeline: ~{(costEstimates.inference.estimated_gpu_minutes + costEstimates.gvm_alpha.estimated_gpu_minutes).toFixed(1)} GPU-min
										</span>
									)}
								</div>
							)}

							{canExtract && (
								<button type="button" className={cx(styles.btn, styles['btn-primary'])} onClick={extractFrames} disabled={submitting}>
									Extract Frames
								</button>
							)}
							{canRunInference && (
								<button type="button" className={cx(styles.btn, styles['btn-primary'])} onClick={runInference} disabled={submitting}>
									{autoShard ? 'Run Inference (Sharded)' : 'Run Inference'}
								</button>
							)}
							{canRunGVM && (
								<button type="button" className={cx(styles.btn, styles['btn-secondary'])} onClick={runGVM} disabled={submitting}>
									Run GVM Alpha
								</button>
							)}
							{canRunVideoMaMa && (
								<button type="button" className={cx(styles.btn, styles['btn-secondary'])} onClick={runVideoMaMa} disabled={submitting}>
									Run VideoMaMa
								</button>
							)}
							{(canRunGVM || canRunVideoMaMa || canExtract) && (
								<>
									<label className={cx(styles.btn, styles['btn-outline'], uploadingAlpha && styles.disabled)}>
										{UPLOAD_ICON}
										{uploadingAlpha ? 'Uploading...' : 'Upload Alpha Hints (.zip)'}
										<input type="file" accept=".zip" hidden onChange={onAlphaUpload} disabled={uploadingAlpha} />
									</label>
									<label className={cx(styles.btn, styles['btn-outline'], uploadingMask && styles.disabled)}>
										{UPLOAD_ICON}
										{uploadingMask ? 'Uploading...' : 'Upload VideoMaMa Mask (.zip)'}
										<input type="file" accept=".zip" hidden onChange={onMaskUpload} disabled={uploadingMask} />
									</label>
								</>
							)}
							{!canRunInference && !canRunGVM && !canRunVideoMaMa && !canExtract && !canRunPipeline && (
								<p className={cx(styles['no-actions'], 'mono')}>Clip is complete.</p>
							)}
							<button type="button" className={cx(styles.btn, styles['btn-danger'])} onClick={deleteClip} disabled={deleting || submitting}>
								{deleting ? 'Deleting...' : 'Delete Clip'}
							</button>
						</div>
					</div>
				</div>
			) : null}
		</div>
	);
}
