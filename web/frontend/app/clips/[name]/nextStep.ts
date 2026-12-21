import type { Clip, Job } from '@/lib/api';

export type EstimateType = 'inference' | 'gvm_alpha' | 'videomama_alpha';

export type NextStepKind = 'active' | 'error' | 'download' | 'pipeline' | 'videomama' | 'inference';

export type NextStep = {
	kind: NextStepKind;
	title: string;
	description: string;
	estimateTypes: EstimateType[];
};

export type ActionFlags = {
	canExtract: boolean;
	canRunInference: boolean;
	canRunGVM: boolean;
	canRunVideoMaMa: boolean;
	canRunPipeline: boolean;
	hasOutputs: boolean;
};

export type StepId = 'extract' | 'inference' | 'gvm' | 'videomama' | 'pipeline';

const JOB_LABELS: Record<string, string> = {
	inference: 'Inference',
	gvm_alpha: 'GVM Alpha',
	videomama_alpha: 'VideoMaMa',
	extract: 'Frame extraction',
	pipeline: 'Pipeline',
};

function jobLabel(jobType: string): string {
	return JOB_LABELS[jobType] ?? jobType;
}

export const ERROR_FALLBACK_MESSAGE = 'Processing failed. No error details were recorded.';

export function getNextStep(
	clip: Pick<Clip, 'state' | 'has_outputs' | 'error_message'>,
	activeJob: Pick<Job, 'status' | 'job_type' | 'current_frame' | 'total_frames' | 'queue_position'> | null
): NextStep {
	if (activeJob) {
		const label = jobLabel(activeJob.job_type);
		if (activeJob.status === 'running') {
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
			title: 'Processing failed',
			description: `${msg} Delete the clip and upload it again.`,
			estimateTypes: [],
		};
	}
	if (clip.has_outputs) {
		return { kind: 'download', title: 'Outputs ready', description: 'Download the processed EXR sequence.', estimateTypes: [] };
	}
	switch (clip.state) {
		case 'EXTRACTING':
			return {
				kind: 'pipeline',
				title: 'Run full pipeline',
				description: 'Extract frames, generate alpha hints (GVM) and key the footage.',
				estimateTypes: ['gvm_alpha', 'inference'],
			};
		case 'RAW':
			return {
				kind: 'pipeline',
				title: 'Run full pipeline',
				description: 'Generate alpha hints (GVM), then key the footage.',
				estimateTypes: ['gvm_alpha', 'inference'],
			};
		case 'READY':
			return {
				kind: 'pipeline',
				title: 'Run full pipeline',
				description: 'Alpha hints are ready. Key the footage.',
				estimateTypes: ['inference'],
			};
		case 'MASKED':
			return {
				kind: 'videomama',
				title: 'Run VideoMaMa',
				description: 'Generate alpha hints from your uploaded mask (VideoMaMa).',
				estimateTypes: ['videomama_alpha'],
			};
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
		case 'videomama':
			return 'videomama';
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
	if (flags.canRunGVM) steps.push('gvm');
	if (flags.canRunVideoMaMa) steps.push('videomama');
	// Pipeline is only offered here as "Re-run Pipeline" when outputs exist.
	if (flags.hasOutputs && flags.canRunPipeline) steps.push('pipeline');
	const primary = primaryStepId(primaryKind);
	return steps.filter((s) => s !== primary);
}
