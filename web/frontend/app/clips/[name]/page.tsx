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
import { advancedSteps, getNextStep } from './nextStep';
import type { StepId } from './nextStep';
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

const DOWNLOAD_ICON = (
	<svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="M8 2v8M4 7l4 4 4-4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" /><path d="M2 12h12" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" /></svg>
);

type AdvancedId = StepId | 'upload';

const STEP_NAMES: Record<AdvancedId, string> = {
	extract: 'Extract frames',
	inference: 'Run inference',
	gvm: 'GVM Alpha',
	videomama: 'VideoMaMa',
	pipeline: 'Re-run pipeline',
	upload: 'Uploads',
};

const STEP_BUTTONS: Record<AdvancedId, string> = {
	extract: 'Extract Frames',
	inference: 'Run Inference',
	gvm: 'Run GVM Alpha',
	videomama: 'Run VideoMaMa',
	pipeline: 'Re-run Pipeline',
	upload: 'Upload',
};

const STEP_DESCRIPTIONS: Record<AdvancedId, string> = {
	extract: 'Split the uploaded video into frames.',
	inference: 'Key the footage using the existing alpha hints and write the output passes.',
	gvm: 'Generate alpha hints automatically (GVM).',
	videomama: 'Generate alpha hints from your uploaded mask (VideoMaMa).',
	pipeline: 'Run the whole pipeline again and replace the current outputs.',
	upload: '',
};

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

	const nextStep = getNextStep(clip ?? { state: 'RAW', has_outputs: false, error_message: null }, activeJobForClip);
	const estimateMinutes = (() => {
		if (!clip || clip.frame_count <= 0 || nextStep.estimateTypes.length === 0) return null;
		let total = 0;
		for (const t of nextStep.estimateTypes) {
			const est = costEstimates[t];
			if (!est) return null;
			total += est.estimated_gpu_minutes;
		}
		return total;
	})();
	const advancedList: AdvancedId[] = clip
		? [
				...advancedSteps(
					{ canExtract, canRunInference, canRunGVM, canRunVideoMaMa, canRunPipeline, hasOutputs: clip.has_outputs },
					nextStep.kind
				),
				...(canRunGVM || canRunVideoMaMa || canExtract ? (['upload'] as const) : []),
			]
		: [];
	const stepActions: Record<StepId, () => Promise<void>> = {
		extract: extractFrames,
		inference: runInference,
		gvm: runGVM,
		videomama: runVideoMaMa,
		pipeline: runPipeline,
	};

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
						className={cx(styles['state-pill'], clip.state === 'ERROR' && styles['state-pill-error'], 'mono')}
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
							previewRev={clip.preview_rev}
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
						<div className={cx(styles['next-step'], nextStep.kind === 'error' && styles['next-step-error'])}>
							<span className={cx(styles['next-step-label'], 'mono')}>NEXT STEP</span>
							<h2 className={styles['next-step-title']}>{nextStep.title}</h2>
							<p className={styles['next-step-desc']} role={nextStep.kind === 'error' ? 'alert' : undefined}>
								{nextStep.description}
							</p>
							{nextStep.kind === 'active' && (
								<Link href="/jobs" className={styles['text-link']}>View in Jobs</Link>
							)}
							{nextStep.kind === 'download' && (
								<a href={downloadUrl(clip.name, 'processed')} className={cx(styles.btn, styles['btn-hero'], styles['download-hero'])}>
									{DOWNLOAD_ICON}
									Download EXR
								</a>
							)}
							{nextStep.kind === 'pipeline' && (
								<button type="button" className={cx(styles.btn, styles['btn-hero'])} onClick={runPipeline} disabled={submitting} data-tour="clip-pipeline">
									Run full pipeline
								</button>
							)}
							{nextStep.kind === 'videomama' && (
								<button type="button" className={cx(styles.btn, styles['btn-hero'])} onClick={runVideoMaMa} disabled={submitting} data-tour="clip-pipeline">
									Run VideoMaMa
								</button>
							)}
							{nextStep.kind === 'inference' && (
								<button type="button" className={cx(styles.btn, styles['btn-hero'])} onClick={runInference} disabled={submitting} data-tour="clip-pipeline">
									{autoShard ? 'Run inference (sharded)' : 'Run inference'}
								</button>
							)}
							{estimateMinutes != null && (
								<span className={cx(styles.estimate, 'mono')} data-tour="clip-cost">
									Estimated GPU time · ~{estimateMinutes.toFixed(1)} min
								</span>
							)}
						</div>

						<InferenceForm
							params={params}
							outputConfig={outputConfig}
							onParamsChange={setParams}
							onOutputConfigChange={setOutputConfig}
						/>

						{advancedList.length > 0 && (
							<details className={styles.advanced}>
								<summary className={cx(styles['advanced-summary'], 'mono')} data-tour="clip-individual">
									Advanced steps · {advancedList.map((id) => STEP_NAMES[id]).join(' · ')}
								</summary>
								<div className={styles['advanced-body']}>
									{advancedList.map((id) => (
										<div key={id} className={styles['step-row']}>
											{id === 'upload' ? (
												<>
													<label className={cx(styles.btn, styles['btn-outline'], uploadingAlpha && styles.disabled)}>
														{UPLOAD_ICON}
														{uploadingAlpha ? 'Uploading...' : 'Upload Alpha Hints (.zip)'}
														<input type="file" accept=".zip" hidden onChange={onAlphaUpload} disabled={uploadingAlpha} />
													</label>
													<span className={styles['step-desc']}>Use your own alpha hint frames instead of generating them.</span>
													<label className={cx(styles.btn, styles['btn-outline'], uploadingMask && styles.disabled)}>
														{UPLOAD_ICON}
														{uploadingMask ? 'Uploading...' : 'Upload VideoMaMa Mask (.zip)'}
														<input type="file" accept=".zip" hidden onChange={onMaskUpload} disabled={uploadingMask} />
													</label>
													<span className={styles['step-desc']}>Provide a mask so VideoMaMa can generate alpha hints.</span>
												</>
											) : (
												<>
													<button type="button" className={cx(styles.btn, styles['btn-secondary'])} onClick={stepActions[id]} disabled={submitting}>
														{id === 'inference' && autoShard ? 'Run Inference (Sharded)' : STEP_BUTTONS[id]}
													</button>
													<span className={styles['step-desc']}>{STEP_DESCRIPTIONS[id]}</span>
												</>
											)}
										</div>
									))}
								</div>
							</details>
						)}

						{clip.has_outputs && (
							<div className={styles.downloads} data-tour="clip-download">
								<span className={cx(styles['downloads-label'], 'mono')}>DOWNLOADS</span>
								<div className={cx(styles['download-passes'], 'mono')}>
									<a href={downloadUrl(clip.name, 'processed')} className={styles['pass-dl']}>Processed EXR</a>
									<a href={downloadUrl(clip.name, 'fg')} className={styles['pass-dl']}>FG</a>
									<a href={downloadUrl(clip.name, 'matte')} className={styles['pass-dl']}>Matte</a>
									<a href={downloadUrl(clip.name, 'comp')} className={styles['pass-dl']}>Comp</a>
								</div>
							</div>
						)}

						<div className={styles['danger-footer']}>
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
