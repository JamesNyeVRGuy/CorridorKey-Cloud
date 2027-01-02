'use client';

import type { ReactNode } from 'react';
import { dismissAlert, type TokenAction } from '@/components/AddressAlertPopup';
import { alertText, barePreview, confirmAlertLabel, formatTime, nodeStatusText, type MyNode } from '@/lib/myNodes';
import type { NodeInfo } from '@/lib/stores/nodes';
import buttons from './page.module.css';
import styles from './NodeRow.module.css';

interface Props {
	/** Missing for a token no node is using. */
	node?: NodeInfo;
	/** Present when the node is mine. */
	token?: MyNode;
	status?: { key: string; label: string };
	showOrg: boolean;
	expanded: boolean;
	selected: boolean;
	onToggle: () => void;
	onTokenAction: (action: TokenAction) => void;
	/** Shown while expanded. */
	children?: ReactNode;
}

function gpuText(node: NodeInfo): string {
	const names = node.gpus?.length ? node.gpus.map((g) => g.name) : node.gpu_name ? [node.gpu_name] : [];
	const counts = new Map<string, number>();
	for (const name of names) counts.set(name, (counts.get(name) ?? 0) + 1);
	return [...counts].map(([name, n]) => (n > 1 ? `${n} × ${name}` : name)).join(', ') || '—';
}

function vramText(node: NodeInfo): string {
	const gpus = node.gpus?.length ? node.gpus : [node];
	const total = gpus.reduce((sum, g) => sum + g.vram_total_gb, 0);
	const free = gpus.reduce((sum, g) => sum + g.vram_free_gb, 0);
	return total > 0 ? `${free.toFixed(0)} of ${total.toFixed(0)} GB free` : '—';
}

/** One node in the list view. My own nodes also show their token and its buttons. */
export default function NodeRow({ node, token, status, showOrg, expanded, selected, onToggle, onTokenAction, children }: Props) {
	const label = token?.label || node?.name || '';
	const name = node?.name ?? token?.node_name;
	const live = token && !token.revoked ? token : null;
	const alert = live?.alert;
	const ask = (kind: TokenAction['kind']) => live && onTokenAction({ kind, token_preview: live.token_preview, label });
	const tokenButtons = (
		<>
			<button type="button" className={buttons.btnSm} onClick={() => ask('reroll')} aria-label={`Re-roll token: ${label}`}>
				Re-roll token
			</button>
			<button type="button" className={`${buttons.btnSm} ${buttons.btnDangerSm}`} onClick={() => ask('revoke')} aria-label={`Revoke: ${label}`}>
				Revoke
			</button>
		</>
	);

	return (
		<li data-node-id={node?.node_id} className={`${styles.row} ${selected ? styles.selected : ''}`}>
			<div className={styles.top}>
				<h3 className={styles.label}>
					{label}
					{name && name !== label && <span className={styles.nodeName}> {name}</span>}
				</h3>
				{node?.visibility === 'shared' && <span className={buttons.tagSched}>Shared</span>}
				{node?.schedule?.enabled && <span className={buttons.tagSched}>{node.schedule.start}–{node.schedule.end}</span>}
				{node?.model_compiled && <span className={buttons.tagCompiled}>Compiled</span>}
				<div className={`${styles.actions} ${styles.right}`}>
					{live && !alert && tokenButtons}
					{node && (
						<button type="button" className={buttons.btnSm} aria-expanded={expanded} onClick={onToggle} aria-label={`Details: ${label}`}>
							Details <span aria-hidden="true">{expanded ? '▾' : '▸'}</span>
						</button>
					)}
				</div>
			</div>
			<dl className={styles.facts}>
				<div>
					<dt>Status</dt>
					<dd data-status={status?.key ?? 'none'}>{token?.revoked ? 'Revoked' : status?.label ?? nodeStatusText(token?.node_status ?? null)}</dd>
				</div>
				{node && (
					<>
						<div><dt>GPU</dt><dd>{gpuText(node)}</dd></div>
						<div><dt>GPU memory</dt><dd>{vramText(node)}</dd></div>
						<div data-tour="nodes-reputation"><dt>Reputation</dt><dd>{node.reputation?.score ?? '—'}</dd></div>
					</>
				)}
				{showOrg && <div><dt>Organization</dt><dd>{node?.org_name || token?.org_name || '—'}</dd></div>}
				{token && (
					<>
						<div><dt>Last used</dt><dd>{formatTime(token.last_used_at)}</dd></div>
						<div><dt>Last address</dt><dd>{token.last_ip ?? '—'}</dd></div>
						<div><dt>Token</dt><dd className="mono">{barePreview(token.token_preview)}…</dd></div>
					</>
				)}
			</dl>
			{live && alert && (
				<div className={styles.alert}>
					<p>{alertText(alert)}</p>
					<div className={styles.actions}>
						<button type="button" className={buttons.btnSm} onClick={() => dismissAlert(live.token_preview, alert.at)} aria-label={`${confirmAlertLabel(alert)}: ${label}`}>
							{confirmAlertLabel(alert)}
						</button>
						{tokenButtons}
					</div>
				</div>
			)}
			{expanded && children}
		</li>
	);
}
