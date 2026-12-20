'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { logout, refreshToken } from '@/lib/auth';
import styles from './page.module.css';

type Status = 'pending' | 'approved' | 'rejected' | 'checking';

export default function PendingPage() {
	const router = useRouter();
	const [checking, setChecking] = useState(false);
	const [lastChecked, setLastChecked] = useState('');
	const [status, setStatus] = useState<Status>('pending');
	const [queuePosition, setQueuePosition] = useState(0);
	const [queueTotal, setQueueTotal] = useState(0);
	const [serverOverloaded, setServerOverloaded] = useState(false);

	useEffect(() => {
		let redirectTimer: ReturnType<typeof setTimeout> | undefined;
		const timers: { poll?: ReturnType<typeof setInterval> } = {};

		async function checkApproval() {
			setChecking(true);
			try {
				// Refresh the token first to get updated app_metadata
				const session = await refreshToken();
				if (!session) {
					// No refresh token — user needs to log in
					setStatus('pending');
					return;
				}

				// Check the fresh token's tier
				const token = session.access_token;
				const res = await fetch('/api/auth/me', {
					headers: { Authorization: `Bearer ${token}` },
				});

				if (res.status === 503 || res.status === 502) {
					setServerOverloaded(true);
					return;
				}
				setServerOverloaded(false);

				if (!res.ok) return;

				const data = await res.json();
				if (data.queue_position) setQueuePosition(data.queue_position);
				if (data.queue_total) setQueueTotal(data.queue_total);

				if (data.tier === 'rejected') {
					setStatus('rejected');
					// Terminal state: stop polling (the session is cleared below).
					clearInterval(timers.poll);
					logout();
				} else if (data.tier && data.tier !== 'pending') {
					setStatus('approved');
					// Update stored user with new tier
					const stored = localStorage.getItem('ck:auth_user');
					if (stored) {
						const user = JSON.parse(stored);
						user.tier = data.tier;
						localStorage.setItem('ck:auth_user', JSON.stringify(user));
					}
					redirectTimer = setTimeout(() => router.push('/clips'), 1000);
				}
			} catch {
				// Network error — might be overloaded
				setServerOverloaded(true);
			} finally {
				setChecking(false);
				setLastChecked(new Date().toLocaleTimeString());
			}
		}

		checkApproval();
		timers.poll = setInterval(checkApproval, 8000);
		return () => {
			clearInterval(timers.poll);
			if (redirectTimer) clearTimeout(redirectTimer);
		};
	}, [router]);

	return (
		<>
			<title>Pending Approval — CorridorKey</title>
			<div className={styles['auth-page']}>
				<div className={styles['auth-card']}>
					{/* eslint-disable-next-line @next/next/no-img-element -- static SVG logo */}
					<img src="/Corridor_Digital_Logo.svg" alt="Corridor Digital" className={styles['auth-logo']} />
					<div className={styles['logo-row']}>
						<h1 className={`${styles['auth-title']} mono`}>CORRIDORKEY</h1>
						<span className={`${styles['beta-badge']} mono`}>BETA</span>
					</div>

					{serverOverloaded ? (
						<>
							<div className={`${styles['status-icon']} ${styles.overloaded}`}>
								<svg width="48" height="48" viewBox="0 0 48 48" fill="none">
									<circle cx="24" cy="24" r="20" stroke="var(--accent)" strokeWidth="2" />
									<path d="M24 16v10" stroke="var(--accent)" strokeWidth="2.5" strokeLinecap="round" />
									<circle cx="24" cy="32" r="1.5" fill="var(--accent)" />
								</svg>
							</div>
							<h2 className={styles['pending-title']}>High Demand</h2>
							<p className={styles['pending-text']}>
								We&apos;re experiencing high traffic right now. The server is temporarily busy — your account is
								safe. We&apos;ll keep checking automatically.
							</p>
						</>
					) : status === 'approved' ? (
						<>
							<div className={`${styles['status-icon']} ${styles.approved}`}>
								<svg width="48" height="48" viewBox="0 0 48 48" fill="none">
									<circle cx="24" cy="24" r="20" stroke="var(--state-complete)" strokeWidth="2" />
									<path
										d="M16 24l6 6 10-12"
										stroke="var(--state-complete)"
										strokeWidth="2.5"
										strokeLinecap="round"
										strokeLinejoin="round"
									/>
								</svg>
							</div>
							<h2 className={styles['pending-title']}>Account Approved</h2>
							<p className={styles['pending-text']}>Redirecting to dashboard...</p>
						</>
					) : status === 'rejected' ? (
						<>
							<div className={`${styles['status-icon']} ${styles.rejected}`}>
								<svg width="48" height="48" viewBox="0 0 48 48" fill="none">
									<circle cx="24" cy="24" r="20" stroke="var(--state-error)" strokeWidth="2" />
									<path
										d="M18 18l12 12M30 18l-12 12"
										stroke="var(--state-error)"
										strokeWidth="2.5"
										strokeLinecap="round"
									/>
								</svg>
							</div>
							<h2 className={styles['pending-title']}>Account Not Approved</h2>
							<p className={styles['pending-text']}>Your account was not approved. Contact an administrator.</p>
						</>
					) : (
						<>
							<div className={`${styles['status-icon']} ${styles.pending}`}>
								<svg width="48" height="48" viewBox="0 0 48 48" fill="none">
									<circle
										cx="24"
										cy="24"
										r="20"
										stroke="var(--state-queued)"
										strokeWidth="2"
										className={styles['spin-circle']}
									/>
									<path d="M24 14v12l8 4" stroke="var(--state-queued)" strokeWidth="2" strokeLinecap="round" />
								</svg>
							</div>
							<h2 className={styles['pending-title']}>Account Pending Approval</h2>
							<p className={styles['pending-text']}>
								Your account has been created. An admin will review and approve your access. Once approved you will
								receive a confirmation email.
							</p>
							{queuePosition > 0 && queueTotal > 0 && (
								<div className={`${styles['queue-info']} mono`}>
									You are <span className={styles['queue-highlight']}>#{queuePosition}</span> of {queueTotal} in the
									approval queue
								</div>
							)}
							<div className={`${styles['check-status']} mono`}>
								{checking ? 'Checking...' : lastChecked ? `Last checked: ${lastChecked}` : null}
							</div>
						</>
					)}

					<div className={styles['support-cta']}>
						<a
							href="https://buymeacoffee.com/dcrepublic"
							target="_blank"
							rel="noopener"
							className={styles['support-link']}
						>
							Support CorridorKey&apos;s server costs
						</a>
					</div>

					<div className={styles['auth-footer']}>
						<Link href="/login">Back to sign in</Link>
					</div>
				</div>
			</div>
		</>
	);
}
