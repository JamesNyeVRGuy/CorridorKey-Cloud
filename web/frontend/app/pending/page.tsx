'use client';

import { Suspense, useEffect, useState, useSyncExternalStore } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import { getStoredUser, hasSession, logout, refreshToken } from '@/lib/auth';
import styles from './page.module.css';

type Status = 'pending' | 'confirmed' | 'banned';

const RESEND_COOLDOWN = 60;
const SUSPENDED = 'This account has been suspended.';

function PendingView() {
	const router = useRouter();
	const queryEmail = useSearchParams().get('email') ?? '';
	const storedEmail = useSyncExternalStore(
		() => () => {},
		() => getStoredUser()?.email ?? '',
		() => '',
	);
	const [typedEmail, setTypedEmail] = useState('');
	const needsEmail = !queryEmail && !storedEmail;
	const email = queryEmail || storedEmail || typedEmail.trim();
	const [status, setStatus] = useState<Status>('pending');
	const [serverOverloaded, setServerOverloaded] = useState(false);
	const [cooldown, setCooldown] = useState(0);
	const [resendState, setResendState] = useState<'idle' | 'sending' | 'sent'>('idle');
	const [resendError, setResendError] = useState('');

	useEffect(() => {
		let redirectTimer: ReturnType<typeof setTimeout> | undefined;
		const timers: { poll?: ReturnType<typeof setInterval> } = {};

		// Only poll when a session is stored; otherwise the user just waits for the email link.
		if (!hasSession()) return;

		async function checkTier() {
			try {
				// Refresh the token first to get updated app_metadata
				const session = await refreshToken();
				if (!session) return;

				const res = await fetch('/api/auth/me', {
					headers: { Authorization: `Bearer ${session.access_token}` },
				});

				if (res.status === 503 || res.status === 502) {
					setServerOverloaded(true);
					return;
				}
				setServerOverloaded(false);

				const data = await res.json().catch(() => ({}));
				const user = data.user ?? data;
				if (res.status === 403 && data.code === 'banned') user.banned = true;
				if (user.banned) {
					setStatus('banned');
					// Terminal state: stop polling and drop the session.
					clearInterval(timers.poll);
					logout();
					return;
				}
				if (!res.ok) return;

				if (user.tier && user.tier !== 'pending') {
					setStatus('confirmed');
					clearInterval(timers.poll);
					const stored = localStorage.getItem('ck:auth_user');
					if (stored) {
						const u = JSON.parse(stored);
						u.tier = user.tier;
						localStorage.setItem('ck:auth_user', JSON.stringify(u));
					}
					redirectTimer = setTimeout(() => router.push('/clips'), 1000);
				}
			} catch {
				// Network error — might be overloaded
				setServerOverloaded(true);
			}
		}

		checkTier();
		timers.poll = setInterval(checkTier, 8000);
		return () => {
			clearInterval(timers.poll);
			if (redirectTimer) clearTimeout(redirectTimer);
		};
	}, [router]);

	// Resend cooldown countdown.
	useEffect(() => {
		if (cooldown <= 0) return;
		const t = setTimeout(() => setCooldown((c) => c - 1), 1000);
		return () => clearTimeout(t);
	}, [cooldown]);

	async function handleResend() {
		if (!email || cooldown > 0 || resendState === 'sending') return;
		setResendState('sending');
		setResendError('');
		try {
			const res = await fetch('/api/auth/resend-confirmation', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ email }),
			});
			if (!res.ok) {
				const data = await res.json().catch(() => ({}));
				setResendError(
					data.code === 'smtp_not_configured'
						? 'Email sending is not configured on this server.'
						: (data.detail ?? 'Could not resend the email.'),
				);
				setResendState('idle');
				return;
			}
			setResendState('sent');
			setCooldown(RESEND_COOLDOWN);
		} catch {
			setResendError('Could not resend the email.');
			setResendState('idle');
		}
	}

	return (
		<>
			<title>Confirm Your Email — CorridorKey</title>
			<div className={styles['auth-page']}>
				<div className={styles['auth-card']}>
					{/* eslint-disable-next-line @next/next/no-img-element -- static SVG logo */}
					<img src="/Corridor_Digital_Logo.svg" alt="Corridor Digital" className={styles['auth-logo']} />
					<div className={styles['logo-row']}>
						<h1 className={`${styles['auth-title']} mono`}>CORRIDORKEY</h1>
						<span className={`${styles['beta-badge']} mono`}>BETA</span>
					</div>

					{status === 'banned' ? (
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
							<h2 className={styles['pending-title']}>Account Suspended</h2>
							<p className={styles['pending-text']}>{SUSPENDED}</p>
						</>
					) : status === 'confirmed' ? (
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
							<h2 className={styles['pending-title']}>Email Confirmed</h2>
							<p className={styles['pending-text']}>Redirecting to dashboard...</p>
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
							<h2 className={styles['pending-title']}>Confirm Your Email</h2>
							<p className={styles['pending-text']}>
								{!needsEmail ? (
									<>
										We sent a confirmation link to <strong>{email}</strong>. Click it to activate your account.
									</>
								) : (
									'We sent you a confirmation link. Click it to activate your account.'
								)}
							</p>
							{serverOverloaded && (
								<p className={styles['pending-text']}>
									The server is busy right now. We&apos;ll keep checking automatically.
								</p>
							)}
							{needsEmail && (
								<input
									type="email"
									className={styles['email-input']}
									value={typedEmail}
									onChange={(e) => setTypedEmail(e.target.value)}
									placeholder="you@studio.com"
								/>
							)}
							{(email || needsEmail) && (
								<button
									className={styles['resend-btn']}
									onClick={handleResend}
									disabled={!email || cooldown > 0 || resendState === 'sending'}
								>
									{resendState === 'sending'
										? 'Sending...'
										: cooldown > 0
											? `Resend in ${cooldown}s`
											: 'Resend confirmation email'}
								</button>
							)}
							{resendState === 'sent' && <div className={`${styles['resend-sent']} mono`}>Confirmation email sent</div>}
							{resendError && <div className={`${styles['resend-error']} mono`}>{resendError}</div>}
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

export default function PendingPage() {
	return (
		<Suspense>
			<PendingView />
		</Suspense>
	);
}
