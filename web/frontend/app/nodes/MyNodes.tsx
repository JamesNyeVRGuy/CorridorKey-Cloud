'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { dismissAlert, onMyNodesChanged, TokenActionDialog, type TokenAction } from '@/components/AddressAlertPopup';
import { LoadError, LoadingState } from '@/components/AsyncState';
import { api } from '@/lib/api';
import { alertText, barePreview, confirmAlertLabel, formatTime, nodeStatusText, type MyNode } from '@/lib/myNodes';
import { hasTeamOrg } from '@/lib/orgAccess';
import { useOrgs } from '@/lib/stores/orgs';
import buttons from './page.module.css';
import styles from './MyNodes.module.css';

export default function MyNodes() {
	const [nodes, setNodes] = useState<MyNode[] | null>(null);
	const [error, setError] = useState('');
	const [showRevoked, setShowRevoked] = useState(false);
	const [action, setAction] = useState<TokenAction | null>(null);
	const showOrg = useOrgs((s) => hasTeamOrg(s.userOrgs));
	const sectionRef = useRef<HTMLElement>(null);
	const scrolled = useRef(false);

	// The button that had focus may be gone with its row.
	const keepFocus = useCallback(() => {
		requestAnimationFrame(() => {
			if (document.activeElement === document.body) sectionRef.current?.focus({ preventScroll: true });
		});
	}, []);

	const load = useCallback(async () => {
		try {
			const res = await api.myNodes.list();
			setNodes(res.nodes);
			setError('');
		} catch (e) {
			setError(e instanceof Error ? e.message : String(e));
		}
	}, []);

	useEffect(() => {
		void load();
		return onMyNodesChanged(() => void load().then(keepFocus));
	}, [load, keepFocus]);

	// Content above loads late and moves the anchor, so scroll to it again once filled.
	useEffect(() => {
		if (!nodes || scrolled.current) return;
		scrolled.current = true;
		if (window.location.hash === '#my-nodes') sectionRef.current?.scrollIntoView();
	}, [nodes]);

	const active = nodes?.filter((n) => !n.revoked) ?? [];
	const revoked = nodes?.filter((n) => n.revoked) ?? [];

	function renderRow(node: MyNode) {
		const alert = node.revoked ? null : node.alert;
		const ask = (kind: TokenAction['kind']) => setAction({ kind, token_preview: node.token_preview, label: node.label });
		return (
			<li key={node.token_preview} className={styles.row}>
				<div className={styles.top}>
					<h3 className={styles.label}>{node.label}</h3>
					{!node.revoked && (
						<div className={styles.actions}>
							<button type="button" className={buttons.btnSm} onClick={() => ask('reroll')} aria-label={`Re-roll token: ${node.label}`}>
								Re-roll token
							</button>
							<button type="button" className={`${buttons.btnSm} ${buttons.btnDangerSm}`} onClick={() => ask('revoke')} aria-label={`Revoke: ${node.label}`}>
								Revoke
							</button>
						</div>
					)}
				</div>
				<dl className={styles.facts}>
					<div><dt>Node</dt><dd>{node.node_name ?? '—'}</dd></div>
					{!node.revoked && <div><dt>Status</dt><dd data-status={node.node_status ?? 'none'}>{nodeStatusText(node.node_status)}</dd></div>}
					<div><dt>Last used</dt><dd>{formatTime(node.last_used_at)}</dd></div>
					<div><dt>Last address</dt><dd>{node.last_ip ?? '—'}</dd></div>
					<div><dt>Token</dt><dd className="mono">{barePreview(node.token_preview)}…</dd></div>
					{showOrg && <div><dt>Organization</dt><dd>{node.org_name}</dd></div>}
				</dl>
				{alert && (
					<div className={styles.alert}>
						<p>{alertText(alert)}</p>
						<div className={styles.actions}>
							<button type="button" className={buttons.btnSm} onClick={() => dismissAlert(node.token_preview, alert.at)} aria-label={`${confirmAlertLabel(alert)}: ${node.label}`}>
								{confirmAlertLabel(alert)}
							</button>
							<button type="button" className={buttons.btnSm} onClick={() => ask('reroll')} aria-label={`Re-roll token: ${node.label}`}>
								Re-roll token
							</button>
							<button type="button" className={`${buttons.btnSm} ${buttons.btnDangerSm}`} onClick={() => ask('revoke')} aria-label={`Revoke: ${node.label}`}>
								Revoke
							</button>
						</div>
					</div>
				)}
			</li>
		);
	}

	return (
		<section id="my-nodes" ref={sectionRef} tabIndex={-1} className={styles.section} aria-labelledby="my-nodes-title">
			<h2 id="my-nodes-title" className={styles.title}>My nodes</h2>
			{error && <LoadError title="Could not load your nodes" message={error} onRetry={load} />}
			{!nodes ? (
				!error && <LoadingState label="Loading your nodes" />
			) : (
				<>
					{active.length > 0 ? (
						<ul className={styles.list}>{active.map(renderRow)}</ul>
					) : (
						<p className={styles.empty}>
							You have no active node tokens. <Link href="/nodes/setup">Add a node</Link>
						</p>
					)}
					{revoked.length > 0 && (
						<>
							<button type="button" className={styles.toggle} aria-expanded={showRevoked} onClick={() => setShowRevoked(!showRevoked)}>
								Revoked ({revoked.length}) <span aria-hidden="true">{showRevoked ? '▾' : '▸'}</span>
							</button>
							{showRevoked && <ul className={styles.list}>{revoked.map(renderRow)}</ul>}
						</>
					)}
				</>
			)}
			{action && <TokenActionDialog action={action} onClose={() => { setAction(null); keepFocus(); }} />}
		</section>
	);
}
