'use client';

import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import ConfirmDialog from '@/components/ConfirmDialog';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { api, ApiError } from '@/lib/api';
import { toast } from '@/lib/stores/toasts';
import { formatBytes } from '@/lib/uploadProgress';
import {
	clearableBytes,
	removalSummary,
	runTitle,
	validatePolicy,
	POLL_INTERVAL_MS,
	POLL_TIMEOUT_MS,
	type CacheRun,
	type CacheStats,
	type ClearMode,
} from '@/lib/previewCache';
import styles from './page.module.css';

const errorText = (e: unknown) => (e instanceof Error ? e.message : String(e));

interface Props {
	stats: CacheStats;
	/** Reload stats and history. */
	onChanged: () => Promise<void>;
}

export function CacheActions({ stats, onChanged }: Props) {
	const [starting, setStarting] = useState(false);
	const [pendingId, setPendingId] = useState<string | null>(null);
	const [result, setResult] = useState<CacheRun | null>(null);
	const [cooldown, setCooldown] = useState(0);
	const [confirmMode, setConfirmMode] = useState<Exclude<ClearMode, 'sweep_now'> | null>(null);
	const statusRef = useRef<HTMLDivElement>(null);

	// Wait for the started run to show up in the history.
	useEffect(() => {
		if (!pendingId) return;
		let cancelled = false;
		let timer: ReturnType<typeof setTimeout>;
		const deadline = Date.now() + POLL_TIMEOUT_MS;
		const poll = async () => {
			try {
				const { runs } = await api.previewCache.runs('preview_cache_sweep', 20);
				if (cancelled) return;
				const run = runs.find((r) => r.id === pendingId);
				if (run) {
					setResult(run);
					setPendingId(null);
					if (run.error) toast.error(`${runTitle(run)} failed: ${run.error}`);
					else toast.success(`${runTitle(run)} finished`);
					await onChanged();
					return;
				}
			} catch {
				// Transient; keep polling until the deadline.
			}
			if (cancelled) return;
			if (Date.now() >= deadline) {
				setPendingId(null);
				toast.warning('The run has not finished after 2 minutes. Check the history later.');
				await onChanged();
				return;
			}
			timer = setTimeout(poll, POLL_INTERVAL_MS);
		};
		timer = setTimeout(poll, POLL_INTERVAL_MS);
		return () => {
			cancelled = true;
			clearTimeout(timer);
		};
	}, [pendingId, onChanged]);

	useEffect(() => {
		if (!cooldown) return;
		const timer = setTimeout(() => setCooldown(0), cooldown * 1000);
		return () => clearTimeout(timer);
	}, [cooldown]);

	// The clicked button becomes disabled, so move focus to the progress message.
	useEffect(() => {
		if (pendingId) statusRef.current?.focus();
	}, [pendingId]);

	const start = useCallback(
		async (mode: ClearMode) => {
			setStarting(true);
			setResult(null);
			try {
				const { run_id } = await api.previewCache.clear(mode);
				setPendingId(run_id);
			} catch (e) {
				if (e instanceof ApiError && e.status === 409) {
					toast.warning('A cleanup run is already in progress.');
					await onChanged();
				} else if (e instanceof ApiError && e.status === 429) {
					const wait = e.retryAfter ?? 30;
					setCooldown(wait);
					toast.warning(`A manual run was just started. Try again in ${wait}s.`);
				} else {
					toast.error(`Could not start the run: ${errorText(e)}`);
				}
			} finally {
				setStarting(false);
			}
		},
		[onChanged],
	);

	const busy = starting || pendingId !== null || stats.in_progress;
	const disabled = busy || cooldown > 0;
	const freed = confirmMode ? clearableBytes(stats.sizes, confirmMode) : null;

	return (
		<section className={styles.card} aria-labelledby="actions-heading">
			<h2 id="actions-heading" className={`${styles.title} mono`}>ACTIONS</h2>
			<div className={styles.buttons}>
				<Button disabled={disabled} onClick={() => start('sweep_now')}>Run sweep now</Button>
				<Button variant="outline" disabled={disabled} onClick={() => setConfirmMode('clear_previews')}>
					Clear previews (keep thumbnails)
				</Button>
				<Button variant="destructive" disabled={disabled} onClick={() => setConfirmMode('clear_all')}>
					Clear everything
				</Button>
			</div>
			<div ref={statusRef} tabIndex={-1} role="status">
				{busy && <p>A cleanup run is in progress…</p>}
				{result && (
					<p className={result.error ? styles.error : undefined}>
						{runTitle(result)}: {removalSummary(result)} · {formatBytes(result.bytes_freed)} freed
						{result.error && ` · ${result.error}`}
					</p>
				)}
			</div>
			<PolicyForm stats={stats} disabled={busy} onSaved={onChanged} />
			{confirmMode && (
				<ConfirmDialog
					role="alertdialog"
					title={confirmMode === 'clear_all' ? 'Clear everything?' : 'Clear previews?'}
					body={
						<>
							{confirmMode === 'clear_all'
								? 'Deletes all frame previews, MP4s and thumbnails. They are regenerated on demand.'
								: 'Deletes all frame previews and MP4s. Thumbnails are kept.'}{' '}
							{freed === null
								? 'The size to be freed is unknown until a sweep has measured the cache.'
								: `About ${formatBytes(freed)} will be freed, based on the last measurement.`}
						</>
					}
					confirmLabel={confirmMode === 'clear_all' ? 'Clear everything' : 'Clear previews'}
					danger
					onCancel={() => setConfirmMode(null)}
					onConfirm={() => {
						setConfirmMode(null);
						void start(confirmMode);
					}}
				/>
			)}
		</section>
	);
}

function PolicyForm({ stats, disabled, onSaved }: { stats: CacheStats; disabled: boolean; onSaved: () => Promise<void> }) {
	const [capDraft, setCapDraft] = useState<string | null>(null);
	const [ttlDraft, setTtlDraft] = useState<string | null>(null);
	const [saving, setSaving] = useState(false);
	const cap = capDraft ?? String(stats.cap_gb);
	const ttl = ttlDraft ?? String(stats.ttl_days);
	const { capGb, ttlDays, capError, ttlError } = validatePolicy(cap, ttl);
	const dirty = capDraft !== null || ttlDraft !== null;

	async function save(e: FormEvent) {
		e.preventDefault();
		if (capGb === null || ttlDays === null) return;
		setSaving(true);
		try {
			await api.previewCache.updateSettings(capGb, ttlDays);
			await onSaved();
			setCapDraft(null);
			setTtlDraft(null);
			toast.success('Saved. Applies from the next sweep.');
		} catch (err) {
			toast.error(`Could not save: ${errorText(err)}`);
		} finally {
			setSaving(false);
		}
	}

	return (
		<form className={styles.policy} onSubmit={save} noValidate>
			<div className={styles.field}>
				<label htmlFor="cache-cap">Cap (GB)</label>
				<Input
					id="cache-cap"
					type="number"
					min={1}
					max={10000}
					step="any"
					value={cap}
					onChange={(e) => setCapDraft(e.target.value)}
					aria-invalid={capError !== null}
					aria-describedby={capError ? 'cache-cap-error' : undefined}
				/>
				{capError && <span id="cache-cap-error" className={styles.error}>{capError}</span>}
			</div>
			<div className={styles.field}>
				<label htmlFor="cache-ttl">Expiry (days, 0 = none)</label>
				<Input
					id="cache-ttl"
					type="number"
					min={0}
					max={365}
					step="any"
					value={ttl}
					onChange={(e) => setTtlDraft(e.target.value)}
					aria-invalid={ttlError !== null}
					aria-describedby={ttlError ? 'cache-ttl-error' : undefined}
				/>
				{ttlError && <span id="cache-ttl-error" className={styles.error}>{ttlError}</span>}
			</div>
			<Button type="submit" variant="outline" disabled={disabled || saving || !dirty || !!capError || !!ttlError}>
				{saving ? 'Saving…' : 'Save limits'}
			</Button>
		</form>
	);
}
