'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '@/lib/api';
import { toast } from '@/lib/stores/toasts';
import type { InferenceParams, OutputConfig, Preset } from '@/lib/api';
import styles from './PresetSelector.module.css';

interface PresetSelectorProps {
	onApply: (params: InferenceParams, outputConfig: OutputConfig) => void;
	currentParams: InferenceParams;
	currentOutputConfig: OutputConfig;
	allowSetDefault?: boolean;
}

export default function PresetSelector({
	onApply,
	currentParams,
	currentOutputConfig,
	allowSetDefault = false,
}: PresetSelectorProps) {
	const [presets, setPresets] = useState<Preset[]>([]);
	const [selectedId, setSelectedId] = useState('');
	const [loading, setLoading] = useState(false);
	const [saving, setSaving] = useState(false);
	const [editing, setEditing] = useState(false);
	const [settingDefault, setSettingDefault] = useState(false);
	const [showSaveDialog, setShowSaveDialog] = useState(false);
	const [showEditDialog, setShowEditDialog] = useState(false);
	const [saveName, setSaveName] = useState('');
	const [saveDesc, setSaveDesc] = useState('');
	const [editName, setEditName] = useState('');
	const [editDesc, setEditDesc] = useState('');
	const [error, setError] = useState<string | null>(null);

	// loadPresets must not depend on onApply's identity (parents typically pass
	// an inline function), so keep the latest callback in a ref.
	const onApplyRef = useRef(onApply);
	useEffect(() => {
		onApplyRef.current = onApply;
	}, [onApply]);

	const loadPresets = useCallback(async () => {
		setLoading(true);
		let defaultId = '';
		try {
			const res = await api.presets.list();
			setPresets(res.presets);
			const def = res.presets.find((p) => p.is_default);
			if (def) {
				defaultId = def.id;
				onApplyRef.current({ ...def.params }, { ...def.output_config });
			}
		} catch (e) {
			setError(e instanceof Error ? e.message : String(e));
		} finally {
			// Batch loading=false and selectedId together so the <select> is
			// created with its <option> children already present in the same
			// commit (React 18+ batches updates in async continuations).
			setLoading(false);
			if (defaultId) setSelectedId(defaultId);
		}
	}, []);

	useEffect(() => {
		void loadPresets();
	}, [loadPresets]);

	function applyPreset() {
		const preset = presets.find((p) => p.id === selectedId);
		if (!preset) {
			toast.warning('Preset no longer exists — refreshing list.');
			setSelectedId('');
			void loadPresets();
			return;
		}
		onApplyRef.current({ ...preset.params }, { ...preset.output_config });
	}

	async function saveAsPreset() {
		if (!saveName.trim()) return;
		setSaving(true);
		setError(null);
		try {
			const created = await api.presets.create({
				name: saveName.trim(),
				description: saveDesc.trim(),
				params: currentParams,
				output_config: currentOutputConfig,
			});
			setPresets((prev) => [...prev, created]);
			setSelectedId(created.id);
			setShowSaveDialog(false);
			setSaveName('');
			setSaveDesc('');
		} catch (e) {
			setError(e instanceof Error ? e.message : String(e));
		} finally {
			setSaving(false);
		}
	}

	async function editPreset() {
		if (!editName.trim() || !selectedId) return;
		setEditing(true);
		setError(null);
		try {
			const updated = await api.presets.update(selectedId, {
				name: editName.trim(),
				description: editDesc.trim(),
			});
			setPresets((prev) => prev.map((p) => (p.id === updated.id ? updated : p)));
			setShowEditDialog(false);
		} catch (e) {
			setError(e instanceof Error ? e.message : String(e));
		} finally {
			setEditing(false);
		}
	}

	async function setDefault(id: string) {
		setSettingDefault(true);
		setError(null);
		try {
			await api.presets.update(id, { is_default: true });
			// Update local list: clear all is_default, set the chosen one, re-sort
			setPresets((prev) =>
				prev
					.map((p) => ({ ...p, is_default: p.id === id }))
					.sort((a, b) =>
						a.is_default === b.is_default ? a.name.localeCompare(b.name) : a.is_default ? -1 : 1
					)
			);
		} catch (e) {
			setError(e instanceof Error ? e.message : String(e));
		} finally {
			setSettingDefault(false);
		}
	}

	async function deletePreset(id: string) {
		try {
			await api.presets.delete(id);
			setPresets((prev) => prev.filter((p) => p.id !== id));
			if (selectedId === id) {
				setSelectedId('');
				setShowEditDialog(false);
			}
		} catch (e) {
			setError(e instanceof Error ? e.message : String(e));
		}
	}

	const selected = presets.find((p) => p.id === selectedId);

	return (
		<div className={styles['preset-panel']}>
			<h3 className={`${styles['section-title']} mono`}>PRESETS</h3>

			<div className={styles['preset-row']}>
				{loading ? (
					<>
						<div className={`${styles.skeleton} ${styles['skeleton-select']}`} />
						<div className={`${styles.skeleton} ${styles['skeleton-btn']}`} />
					</>
				) : (
					<>
						<select
							className={styles['preset-select']}
							value={selectedId}
							disabled={loading}
							onChange={(e) => setSelectedId(e.target.value)}
						>
							<option value="">Select Preset</option>
							{presets.map((preset) => (
								<option key={preset.id} value={preset.id}>
									{preset.name}
								</option>
							))}
						</select>

						<button
							className={styles['btn-sm']}
							onClick={applyPreset}
							disabled={!selectedId}
							title="Load preset"
						>
							Load
						</button>
					</>
				)}
			</div>

			{selectedId &&
				(showEditDialog ? (
					<div className={styles['save-dialog']}>
						<input
							className={styles['save-input']}
							type="text"
							placeholder="Preset name"
							value={editName}
							onChange={(e) => setEditName(e.target.value)}
							maxLength={100}
						/>
						<input
							className={styles['save-input']}
							type="text"
							placeholder="Description (optional)"
							value={editDesc}
							onChange={(e) => setEditDesc(e.target.value)}
							maxLength={500}
						/>
						<div className={styles['save-actions']}>
							<button
								className={styles['btn-sm']}
								onClick={editPreset}
								disabled={editing || !editName.trim()}
							>
								{editing ? 'Saving…' : 'Save'}
							</button>
							<button
								className={`${styles['btn-sm']} ${styles['btn-muted']}`}
								onClick={() => setShowEditDialog(false)}
							>
								Cancel
							</button>
						</div>
					</div>
				) : (
					<>
						{selected?.description && (
							<p className={styles['preset-desc']}>{selected.description}</p>
						)}
						<div className={styles['preset-actions']}>
							<button
								className={`${styles['btn-sm']} ${styles['btn-muted']}`}
								onClick={() => {
									if (selected) {
										setEditName(selected.name);
										setEditDesc(selected.description);
										setShowEditDialog(true);
									}
								}}
								title="Rename this preset"
							>
								Rename
							</button>
							{selected?.is_default ? (
								<span className={styles['default-badge']} title="This is the default preset">
									★ Default
								</span>
							) : allowSetDefault ? (
								<button
									className={`${styles['btn-sm']} ${styles['btn-muted']}`}
									onClick={() => {
										if (selected) void setDefault(selected.id);
									}}
									disabled={settingDefault}
									title="Load this preset automatically on page open"
								>
									{settingDefault ? '…' : 'Set Default'}
								</button>
							) : null}
							<button
								className={`${styles['btn-sm']} ${styles['btn-danger']}`}
								onClick={() => {
									if (selected) void deletePreset(selected.id);
								}}
								title="Delete this preset"
							>
								Delete
							</button>
						</div>
					</>
				))}

			<div className={styles['save-row']}>
				{showSaveDialog ? (
					<div className={styles['save-dialog']}>
						<input
							className={styles['save-input']}
							type="text"
							placeholder="Preset name"
							value={saveName}
							onChange={(e) => setSaveName(e.target.value)}
							maxLength={100}
						/>
						<input
							className={styles['save-input']}
							type="text"
							placeholder="Description (optional)"
							value={saveDesc}
							onChange={(e) => setSaveDesc(e.target.value)}
							maxLength={500}
						/>
						<div className={styles['save-actions']}>
							<button
								className={styles['btn-sm']}
								onClick={saveAsPreset}
								disabled={saving || !saveName.trim()}
							>
								{saving ? 'Saving…' : 'Save'}
							</button>
							<button
								className={`${styles['btn-sm']} ${styles['btn-muted']}`}
								onClick={() => setShowSaveDialog(false)}
							>
								Cancel
							</button>
						</div>
					</div>
				) : (
					<button
						className={`${styles['btn-sm']} ${styles['btn-muted']}`}
						onClick={() => setShowSaveDialog(true)}
					>
						Save Current as Preset
					</button>
				)}
			</div>

			{error && <p className={styles['preset-error']}>{error}</p>}
		</div>
	);
}