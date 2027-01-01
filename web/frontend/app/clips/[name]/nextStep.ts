import type { Clip, Job } from '@/lib/api';

export type EstimateType = 'inference';

export type NextStepKind = 'active' | 'error' | 'download' | 'pipeline' | 'inference';

export type NextStep = {
	kind: NextStepKind;
	title: string;
	description: string;
	estimateTypes: EstimateType[];
};

export type ActionFlags = {
	canExtract: boolean;
	canRunInference: boolean;
	canRunPipeline: boolean;
	hasOutputs: boolean;
};

export type StepId = 'extract' | 'inference' | 'pipeline';

const JOB_LABELS: Record<string, string> = {
	inference: 'Inference',
	extract: 'Frame extraction',
	pipeline: 'Pipeline',
};

function jobLabel(jobType: string): string {
	return JOB_LABELS[jobType] ?? jobType;
}

function formatUploadBytes(bytes: number): string {
	if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
	if (bytes < 1024) return `${Math.round(bytes)} B`;
	const kb = bytes / 1024;
	if (kb < 1024) return `${Math.round(kb)} KB`;
	const mb = kb / 1024;
	if (mb < 1024) return `${mb >= 10 ? Math.round(mb) : mb.toFixed(1)} MB`;
	const gb = mb / 1024;
	return `${gb.toFixed(gb >= 10 ? 1 : 2)} GB`;
}

export const ERROR_FALLBACK_MESSAGE = 'Processing failed. No error details were recorded.';

export function getNextStep(
	clip: Pick<Clip, 'state' | 'has_outputs' | 'error_message'> & Partial<Pick<Clip, 'frame_count'>>,
	activeJob: Pick<
		Job,
		'status' | 'job_type' | 'current_frame' | 'total_frames' | 'queue_position' | 'phase' | 'phase_current' | 'phase_total' | 'fps'
	> | null
): NextStep {
	if (activeJob) {
		const label = jobLabel(activeJob.job_type);
		if (activeJob.status === 'running') {
			if (activeJob.phase === 'first_pass') {
				const pTot = activeJob.phase_total ?? 0;
				const pCur = activeJob.phase_current ?? 0;
				const description = pTot > 0 ? `First pass · window ${pCur} of ${pTot}` : 'First pass';
				return { kind: 'active', title: 'Processing', description, estimateTypes: [] };
			}
			if (activeJob.phase === 'uploading') {
				const pTot = activeJob.phase_total ?? 0;
				const pCur = activeJob.phase_current ?? 0;
				if (pTot > 0) {
					if (pCur === 0) {
						return { kind: 'active', title: 'Processing', description: 'Uploading · preparing…', estimateTypes: [] };
					}
					const pct = Math.min(100, Math.round((pCur / pTot) * 100));
					return {
						kind: 'active',
						title: 'Processing',
						description: `Uploading · ${pct}% (${formatUploadBytes(pCur)} of ${formatUploadBytes(pTot)})`,
						estimateTypes: [],
					};
				}
				return { kind: 'active', title: 'Processing', description: 'Uploading', estimateTypes: [] };
			}
			if (activeJob.phase === 'keying') {
				if (activeJob.total_frames > 0) {
					const fpsPart = activeJob.fps > 0 ? ` · ${activeJob.fps.toFixed(1)} fps` : '';
					return {
						kind: 'active',
						title: 'Processing',
						description: `Keying · ${activeJob.current_frame} of ${activeJob.total_frames} frames${fpsPart}`,
						estimateTypes: [],
					};
				}
				return { kind: 'active', title: 'Processing', description: 'Keying', estimateTypes: [] };
			}
			const progress =
				activeJob.total_frames > 0 ? ` (${activeJob.current_frame}/${activeJob.total_frames} frames)` : '';
			return { kind: 'active', title: 'Processing', description: `${label}${progress}`, estimateTypes: [] };
		}
		const pos = activeJob.queue_position != null ? ` #${activeJob.queue_position}` : '';
		return { kind: 'active', title: `Queued${pos}`, description: `${label} is waiting for a worker.`, estimateTypes: [] };
	}
	if (clip.state === 'ERROR') {
		const msg = clip.error_message?.trim() || ERROR_FALLBACK_MESSAGE;
		return {
			kind: 'error',
			title: clip.frame_count === 0 ? 'Cannot key this clip' : 'Processing failed',
			description: `${msg} Delete the clip and upload it again.`,
			estimateTypes: [],
		};
	}
	if (clip.has_outputs) {
		return { kind: 'download', title: 'Outputs ready', description: 'Download the processed EXR sequence.', estimateTypes: ['inference'] };
	}
	switch (clip.state) {
		case 'EXTRACTING':
			return {
				kind: 'pipeline',
				title: 'Run inference',
				description: 'Extract frames and key the footage with CorridorKey 2.0.',
				estimateTypes: ['inference'],
			};
		case 'RAW':
			return {
				kind: 'pipeline',
				title: 'Run inference',
				description: 'Key the footage with CorridorKey 2.0.',
				estimateTypes: ['inference'],
			};
		case 'READY':
			return {
				kind: 'pipeline',
				title: 'Run inference',
				description: 'Key the footage with CorridorKey 2.0.',
				estimateTypes: ['inference'],
			};
		case 'MASKED':
			return { kind: 'inference', title: 'Run inference', description: 'Key the footage with CorridorKey 2.0.', estimateTypes: ['inference'] };
		case 'COMPLETE':
			return { kind: 'inference', title: 'Run inference', description: 'Re-key the footage.', estimateTypes: ['inference'] };
		default:
			return { kind: 'error', title: 'Unknown state', description: `Unrecognised clip state: ${clip.state}.`, estimateTypes: [] };
	}
}

/** Which step id the primary button of a given next step covers (null = none). */
function primaryStepId(kind: NextStepKind): StepId | null {
	switch (kind) {
		case 'pipeline':
			return 'pipeline';
		case 'inference':
			return 'inference';
		default:
			return null;
	}
}

/** Ordered list of steps for the Advanced section, excluding the one used as primary. */
export function advancedSteps(flags: ActionFlags, primaryKind: NextStepKind): StepId[] {
	const steps: StepId[] = [];
	if (flags.canExtract) steps.push('extract');
	if (flags.canRunInference) steps.push('inference');
	// Pipeline is only offered here as "Re-run Pipeline" when outputs exist.
	if (flags.hasOutputs && flags.canRunPipeline) steps.push('pipeline');
	const primary = primaryStepId(primaryKind);
	return steps.filter((s) => s !== primary);
}

/** The step behind the Re-run button next to Download (null = no button). */
export function rerunStep(steps: StepId[], primaryKind: NextStepKind): StepId | null {
	if (primaryKind !== 'download') return null;
	return steps.find((step) => step !== 'extract') ?? null;
}
