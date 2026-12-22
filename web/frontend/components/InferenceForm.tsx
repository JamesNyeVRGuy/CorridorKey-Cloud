'use client';

import type { ChangeEvent } from 'react';
import type { InferenceParams, OutputConfig } from '@/lib/api';
import PresetSelector from './PresetSelector';
import styles from './InferenceForm.module.css';

interface InferenceFormProps {
	params: InferenceParams;
	outputConfig: OutputConfig;
	onParamsChange: (params: InferenceParams) => void;
	onOutputConfigChange: (outputConfig: OutputConfig) => void;
	allowSetDefault?: boolean;
}

type PassKey = 'fg' | 'matte' | 'comp' | 'processed';

const PASSES: { key: PassKey; label: string; formats: [string, string] }[] = [
	{ key: 'fg', label: 'FG', formats: ['exr', 'png'] },
	{ key: 'matte', label: 'Matte', formats: ['exr', 'png'] },
	{ key: 'comp', label: 'Comp', formats: ['png', 'exr'] },
	{ key: 'processed', label: 'Processed', formats: ['exr', 'png'] },
];

function clamp(val: number, min: number, max: number): number {
	return Math.min(max, Math.max(min, val));
}

export default function InferenceForm({
	params,
	outputConfig,
	onParamsChange,
	onOutputConfigChange,
	allowSetDefault = false,
}: InferenceFormProps) {
	function setParam<K extends keyof InferenceParams>(key: K, value: InferenceParams[K]) {
		onParamsChange({ ...params, [key]: value });
	}

	function setOutput(patch: Partial<OutputConfig>) {
		onOutputConfigChange({ ...outputConfig, ...patch });
	}

	function applyPreset(p: InferenceParams, oc: OutputConfig) {
		onParamsChange({ ...p });
		onOutputConfigChange({ ...oc });
	}

	function slider(
		label: string,
		key: 'despill_strength' | 'refiner_scale' | 'despeckle_size',
		min: number,
		max: number,
		step: number,
		integer = false
	) {
		const value = params[key];
		return (
			<label className={styles.field}>
				<span className={styles['field-label']}>{label}</span>
				<div className={styles['slider-row']}>
					<input
						type="range"
						min={min}
						max={max}
						step={step}
						value={value}
						onChange={(e: ChangeEvent<HTMLInputElement>) => setParam(key, e.target.valueAsNumber)}
						className={styles.slider}
					/>
					<input
						// Remount when the value changes elsewhere so the uncontrolled
						// text stays in sync (the Svelte original used a one-way value).
						key={value}
						type="number"
						min={min}
						max={max}
						step={step}
						className={`${styles['num-input']} mono`}
						defaultValue={integer ? value : value.toFixed(2)}
						onChange={() => {}}
						onBlur={(e) => {
							const n = integer ? parseInt(e.target.value) || min : parseFloat(e.target.value) || 0;
							const next = clamp(n, min, max);
							e.target.value = integer ? String(next) : next.toFixed(2);
							setParam(key, next);
						}}
						onKeyDown={(e) => {
							if (e.key === 'Enter') e.currentTarget.blur();
						}}
					/>
				</div>
			</label>
		);
	}

	return (
		<div className={styles['form-panel']} data-tour="clip-inference-form settings-outputs">
			<PresetSelector
				onApply={applyPreset}
				currentParams={params}
				currentOutputConfig={outputConfig}
				allowSetDefault={allowSetDefault}
			/>

			<div className={styles['form-section']}>
				<h3 className={`${styles['section-title']} mono`}>INFERENCE PARAMS</h3>

				{slider('Despill Strength', 'despill_strength', 0, 1, 0.01)}
				{slider('Refiner Scale', 'refiner_scale', 0, 2, 0.01)}
				{slider('Despeckle Size', 'despeckle_size', 1, 2000, 1, true)}

				<div className={styles['toggle-group']}>
					<label className={styles['toggle-field']}>
						<input
							type="checkbox"
							checked={params.auto_despeckle}
							onChange={(e) => setParam('auto_despeckle', e.target.checked)}
							className={styles.toggle}
						/>
						<span>Auto Despeckle</span>
					</label>
					<label className={styles['toggle-field']}>
						<input
							type="checkbox"
							checked={params.input_is_linear}
							onChange={(e) => setParam('input_is_linear', e.target.checked)}
							className={styles.toggle}
						/>
						<span>Input is Linear</span>
					</label>
				</div>
			</div>

			<div className={styles['form-section']} data-tour="clip-output-config">
				<h3 className={`${styles['section-title']} mono`}>OUTPUT PASSES</h3>

				<div className={styles['output-grid']}>
					{PASSES.map(({ key, label, formats }) => {
						const enabledKey = `${key}_enabled` as const;
						const formatKey = `${key}_format` as const;
						return (
							<div key={key} className={styles['output-row']}>
								<label className={styles['toggle-field']}>
									<input
										type="checkbox"
										checked={outputConfig[enabledKey]}
										onChange={(e) => setOutput({ [enabledKey]: e.target.checked })}
										className={styles.toggle}
									/>
									<span>{label}</span>
								</label>
								<select
									value={outputConfig[formatKey]}
									onChange={(e) => setOutput({ [formatKey]: e.target.value })}
									className={`${styles['format-select']} mono`}
									disabled={!outputConfig[enabledKey]}
								>
									{formats.map((f) => (
										<option key={f} value={f}>{f.toUpperCase()}</option>
									))}
								</select>
							</div>
						);
					})}
				</div>
			</div>
		</div>
	);
}
