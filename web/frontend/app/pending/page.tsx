'use client';

import { Suspense, useEffect, useState, useSyncExternalStore } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import { getStoredUser, hasSession, logout, refreshToken } from '@/lib/auth';
import { consumeAfterAuthPath } from '@/lib/entry';
import AuthLayout from '@/components/auth/AuthLayout';
import { Button } from '@/components/ui/button';
import styles from '@/components/auth/auth.module.css';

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
					await logout();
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
					redirectTimer = setTimeout(() => router.push(consumeAfterAuthPath()), 1000);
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

	const title =
		status === 'banned' ? 'Account suspended' : status === 'confirmed' ? 'Email confirmed' : 'Confirm your email';

	return (
		<>
			<AuthLayout title={title}>
				{status === 'banned' ? (
					<>
						<p className={styles['auth-text']}>{SUSPENDED}</p>
					</>
				) : status === 'confirmed' ? (
					<>
						<p className={styles['auth-text']}>Taking you to the app...</p>
					</>
				) : (
					<>
						<p className={styles['auth-text']}>
							{!needsEmail ? (
								<>
									We sent a confirmation link to <strong>{email}</strong>. Click it to activate your account.
								</>
							) : (
								'We sent you a confirmation link. Click it to activate your account.'
							)}
						</p>
						{serverOverloaded && (
							<p className={styles['auth-text']}>
								The server is busy right now. We&apos;ll keep checking automatically.
							</p>
						)}
						<div className={styles['auth-form']}>
							{needsEmail && (
								<input
									type="email"
									className={styles['auth-input']}
									value={typedEmail}
									onChange={(e) => setTypedEmail(e.target.value)}
									placeholder="you@studio.com"
									aria-label="Email"
								/>
							)}
							{(email || needsEmail) && (
								<Button
									size="xl"
									variant="outline"
									onClick={handleResend}
									disabled={!email || cooldown > 0 || resendState === 'sending'}
								>
									{resendState === 'sending'
										? 'Sending...'
										: cooldown > 0
											? `Resend in ${cooldown}s`
											: 'Resend confirmation email'}
								</Button>
							)}
							{resendState === 'sent' && <div className={styles.success}>Confirmation email sent</div>}
							{resendError && <div className={styles.error}>{resendError}</div>}
						</div>
					</>
				)}

				<div className={styles['auth-footer']}>
					<Link href="/login">Back to log in</Link>
					{' · '}
					<a href="https://buymeacoffee.com/dcrepublic" target="_blank" rel="noopener">
						Support our server costs
					</a>
				</div>
			</AuthLayout>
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
