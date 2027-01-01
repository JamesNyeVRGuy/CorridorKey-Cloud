'use client';

import { useEffect, useId, useRef, useState } from 'react';
import Link from 'next/link';
import { usePathname } from 'next/navigation';
import ConfirmDialog from '@/components/ConfirmDialog';
import { ApiError, api } from '@/lib/api';
import { REROLL_WARNING, alertText, canOpenAlertPopup, confirmAlertLabel, type OpenAlert } from '@/lib/myNodes';
import { toast } from '@/lib/stores/toasts';
import { useDialogFocus } from '@/lib/useDialogFocus';
import dialog from './ConfirmDialog.module.css';
import styles from './AddressAlertPopup.module.css';

const LATER_KEY = 'ck:address_alerts_later';
const CHANGED_EVENT = 'ck:my-nodes-changed';
/** Next.js fires no hashchange for a link on the same page. */
export const SHOW_MY_NODES_EVENT = 'ck:show-my-nodes';

export interface TokenAction {
	kind: 'reroll' | 'revoke';
	token_preview: string;
	label: string;
}

// One alerts request per page load, even if the shell remounts.
let alertsRequest: Promise<OpenAlert[]> | null = null;
const resolved = new Set<string>();

function loadAlerts(): Promise<OpenAlert[]> {
	// An older API or a failed request shows nothing.
	alertsRequest ??= api.myNodes.alerts().then(
		(res) => (Array.isArray(res?.alerts) ? res.alerts : []),
		() => [],
	);
	return alertsRequest;
}

interface Change {
	/** A token whose alert is closed. */
	closed?: string;
	/** Open alerts as just reloaded. */
	alerts?: OpenAlert[];
}

/** Tell every view of my nodes that something changed. */
function announce(change: Change) {
	if (change.closed) resolved.add(change.closed);
	window.dispatchEvent(new CustomEvent(CHANGED_EVENT, { detail: change }));
}

export function onMyNodesChanged(listener: (change: Change) => void): () => void {
	const handle = (e: Event) => listener((e as CustomEvent<Change>).detail);
	window.addEventListener(CHANGED_EVENT, handle);
	return () => window.removeEventListener(CHANGED_EVENT, handle);
}

export async function dismissAlert(preview: string, at: number): Promise<void> {
	try {
		await api.myNodes.dismissAlert(preview, at);
	} catch (e) {
		const status = e instanceof ApiError ? e.status : 0;
		if (status === 409) {
			toast.warning('This token has since been used from another address. Check it again.');
			alertsRequest = null;
			announce({ alerts: await loadAlerts() });
			return;
		}
		if (status !== 404) {
			toast.error(`Could not save that: ${e instanceof Error ? e.message : e}`);
			return;
		}
		toast.info('That token is no longer active.');
	}
	announce({ closed: preview });
}

function NewTokenDialog({ label, token, onDone }: { label: string; token: string; onDone: () => void }) {
	const ref = useRef<HTMLDivElement>(null);
	const copyRef = useRef<HTMLButtonElement>(null);
	const titleId = useId();
	const bodyId = useId();
	// No Escape or backdrop close: the token is only shown here.
	useDialogFocus(ref, { open: true, initialFocus: copyRef });

	useEffect(() => {
		const warn = (e: BeforeUnloadEvent) => e.preventDefault();
		window.addEventListener('beforeunload', warn);
		return () => window.removeEventListener('beforeunload', warn);
	}, []);

	async function copy() {
		try {
			await navigator.clipboard.writeText(token);
			toast.success('Token copied');
		} catch {
			toast.error('Could not copy. Select the token and copy it by hand.');
		}
	}

	return (
		<div className={dialog.backdrop}>
			<div ref={ref} tabIndex={-1} className={`${dialog.dialog} ${styles.scroll}`} role="dialog" aria-modal="true" aria-labelledby={titleId} aria-describedby={bodyId}>
				<h3 id={titleId} className={dialog.title}>New token for {label}</h3>
				<div id={bodyId} className={dialog.body}>
					<p>Copy it now. It won&apos;t be shown again.</p>
					<p>
						Put it in <code className="mono">CK_AUTH_TOKEN</code> in docker-compose.yml and run{' '}
						<code className="mono">docker compose up -d</code>. In the Windows app, put it in the app&apos;s settings.
					</p>
				</div>
				<input
					type="text"
					readOnly
					value={token}
					aria-label="New token"
					className={`${dialog.input} mono`}
					onFocus={(e) => e.currentTarget.select()}
				/>
				<div className={dialog.actions}>
					<button ref={copyRef} type="button" className={dialog.confirm} onClick={copy}>Copy</button>
					<button type="button" className={dialog.cancel} onClick={onDone}>Done</button>
				</div>
			</div>
		</div>
	);
}

/** Confirm a re-roll or revoke, then show a re-rolled token until "Done". */
export function TokenActionDialog({ action, onClose }: { action: TokenAction; onClose: () => void }) {
	const [newToken, setNewToken] = useState('');
	const { kind, token_preview, label } = action;

	if (newToken) return <NewTokenDialog label={label} token={newToken} onDone={onClose} />;

	async function confirm() {
		if (kind === 'reroll') {
			const res = await api.myNodes.reroll(token_preview);
			setNewToken(res.token);
			announce({ closed: token_preview });
		} else {
			await api.myNodes.revoke(token_preview);
			toast.success('Token revoked');
			announce({ closed: token_preview });
			onClose();
		}
	}

	return kind === 'reroll' ? (
		<ConfirmDialog
			title={`Re-roll token for ${label}?`}
			body={REROLL_WARNING}
			confirmLabel="Re-roll token"
			onCancel={onClose}
			onConfirm={confirm}
		/>
	) : (
		<ConfirmDialog
			danger
			title={`Revoke ${label}?`}
			body="The token stops working right away and the node using it is disconnected."
			confirmLabel="Revoke token"
			onCancel={onClose}
			onConfirm={confirm}
		/>
	);
}

function AlertList({ alerts, onLater, onClose, onAction }: {
	alerts: OpenAlert[];
	onLater: () => void;
	onClose: () => void;
	onAction: (action: TokenAction) => void;
}) {
	const ref = useRef<HTMLDivElement>(null);
	const laterRef = useRef<HTMLButtonElement>(null);
	const titleId = useId();
	const bodyId = useId();
	const [busy, setBusy] = useState<string | null>(null);
	useDialogFocus(ref, { open: true, onEscape: onLater, initialFocus: laterRef });

	async function wasMe({ token_preview, at }: OpenAlert) {
		setBusy(token_preview);
		await dismissAlert(token_preview, at);
		setBusy(null);
	}

	return (
		<div className={dialog.backdrop}>
			<div ref={ref} tabIndex={-1} className={`${dialog.dialog} ${styles.scroll}`} role="dialog" aria-modal="true" aria-labelledby={titleId} aria-describedby={bodyId}>
				<h3 id={titleId} className={dialog.title}>Your node was used from a new address</h3>
				<p id={bodyId} className={dialog.body}>
					An address change at home is normal. If you don&apos;t recognize an address, re-roll the token.
				</p>
				<ul className={styles.list}>
					{alerts.map((a) => (
						<li key={a.token_preview} className={styles.item}>
							<strong>{a.node_name && a.node_name !== a.label ? `${a.label} (${a.node_name})` : a.label}</strong>
							<span className={styles.text}>{alertText(a)}</span>
							<div className={`${dialog.actions} ${styles.choices}`}>
								<button type="button" className={dialog.cancel} disabled={busy === a.token_preview} onClick={() => wasMe(a)} aria-label={`${confirmAlertLabel(a)}: ${a.label}`}>
									{confirmAlertLabel(a)}
								</button>
								<button type="button" className={dialog.confirm} onClick={() => onAction({ kind: 'reroll', token_preview: a.token_preview, label: a.label })} aria-label={`Re-roll token: ${a.label}`}>
									Re-roll token
								</button>
								<button type="button" className={dialog.danger} onClick={() => onAction({ kind: 'revoke', token_preview: a.token_preview, label: a.label })} aria-label={`Revoke: ${a.label}`}>
									Revoke
								</button>
							</div>
						</li>
					))}
				</ul>
				<div className={`${dialog.actions} ${styles.footer}`}>
					<Link href="/nodes#my-nodes" className={styles.link} onClick={() => { window.dispatchEvent(new Event(SHOW_MY_NODES_EVENT)); onClose(); }}>Go to My nodes</Link>
					<button ref={laterRef} type="button" className={dialog.cancel} onClick={onLater}>Later</button>
				</div>
			</div>
		</div>
	);
}

function chosenLater(): boolean {
	try {
		return sessionStorage.getItem(LATER_KEY) === '1';
	} catch {
		return false;
	}
}

export default function AddressAlertPopup() {
	const pathname = usePathname();
	const [alerts, setAlerts] = useState<OpenAlert[]>([]);
	const [open, setOpen] = useState(false);
	const [action, setAction] = useState<TokenAction | null>(null);

	useEffect(() => {
		if (chosenLater()) return;
		let live = true;
		void loadAlerts().then((list) => {
			if (live) setAlerts(list.filter((a) => !resolved.has(a.token_preview)));
		});
		const unsubscribe = onMyNodesChanged(({ closed, alerts: reloaded }) =>
			setAlerts((list) => (reloaded ?? list).filter((a) => !resolved.has(a.token_preview) && a.token_preview !== closed)),
		);
		return () => {
			live = false;
			unsubscribe();
		};
	}, []);

	// Wait for any other dialog (or the guided tour) to close before opening.
	useEffect(() => {
		if (open || alerts.length === 0) return;
		const timer = setInterval(() => {
			const otherDialogOpen = document.querySelector('[role="dialog"], [role="alertdialog"], [role="menu"]') !== null;
			if (canOpenAlertPopup({ alertCount: alerts.length, pathname, later: chosenLater(), otherDialogOpen })) setOpen(true);
		}, 300);
		return () => clearInterval(timer);
	}, [open, alerts.length, pathname]);

	function later() {
		try {
			sessionStorage.setItem(LATER_KEY, '1');
		} catch {
			// Storage is unavailable; it stays hidden until the next page load.
		}
		setAlerts([]);
		setOpen(false);
	}

	// Kept apart from the list so a new token stays up after its alert is gone.
	if (action) return <TokenActionDialog action={action} onClose={() => setAction(null)} />;
	if (!open || alerts.length === 0) return null;
	return <AlertList alerts={alerts} onLater={later} onClose={() => setAlerts([])} onAction={setAction} />;
}
