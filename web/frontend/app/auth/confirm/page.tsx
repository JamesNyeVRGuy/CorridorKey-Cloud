'use client';

import { Suspense, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import { storeTokens } from '@/lib/auth';
import ResetPasswordForm from './ResetPasswordForm';
import styles from './page.module.css';

const ERROR_TEXT: Record<string, string> = {
	invalid_or_expired_link: 'This link is invalid or has expired.',
	banned: 'This account has been suspended.',
};

type Mode = 'working' | 'recovery' | 'error';

function ConfirmView() {
	const router = useRouter();
	const params = useSearchParams();
	const tokenHash = params.get('token_hash') ?? '';
	const type = params.get('type') ?? '';
	const started = useRef(false);
	const [mode, setMode] = useState<Mode>('working');
	const [error, setError] = useState('');
	const [errorCode, setErrorCode] = useState('');
	const [recoveryToken, setRecoveryToken] = useState('');

	useEffect(() => {
		// token_hash is single use: never verify twice (StrictMode re-runs effects).
		if (started.current) return;
		started.current = true;

		function fail(code: string, fallback: string) {
			setErrorCode(code);
			setError(ERROR_TEXT[code] ?? fallback);
			setMode('error');
		}

		async function verify() {
			if (!tokenHash || (type !== 'signup' && type !== 'recovery')) {
				fail('invalid_or_expired_link', 'This link is invalid or has expired.');
				return;
			}
			try {
				const res = await fetch('/api/auth/verify', {
					method: 'POST',
					headers: { 'Content-Type': 'application/json' },
					body: JSON.stringify({ token_hash: tokenHash, type }),
				});
				const data = await res.json().catch(() => ({}));
				if (!res.ok) {
					fail(data.code ?? '', data.detail ?? 'We could not verify this link.');
					return;
				}
				if (type === 'recovery') {
					setRecoveryToken(data.access_token);
					setMode('recovery');
					return;
				}
				storeTokens(data.access_token, data.refresh_token, data.user);
				router.replace('/clips');
			} catch {
				fail('', 'We could not verify this link. Please try again.');
			}
		}
		verify();
	}, [router, tokenHash, type]);

	return (
		<>
			<title>Confirming Email — CorridorKey</title>
			<div className={styles['auth-page']}>
				<div className={styles['auth-card']}>
					{/* eslint-disable-next-line @next/next/no-img-element -- static SVG logo */}
					<img src="/Corridor_Digital_Logo.svg" alt="Corridor Digital" className={styles['auth-logo']} />
					<div className={styles['logo-row']}>
						<h1 className={`${styles['auth-title']} mono`}>CORRIDORKEY</h1>
						<span className={`${styles['beta-badge']} mono`}>BETA</span>
					</div>
					{mode === 'error' ? (
						<>
							<h2 className={styles['pending-title']}>
								{type === 'recovery' ? 'Reset Link Problem' : 'Confirmation Failed'}
							</h2>
							<p className={styles['pending-text']}>{error}</p>
							{errorCode !== 'banned' && (
								<Link href={type === 'recovery' ? '/login' : '/pending'} className={styles['resend-btn']}>
									{type === 'recovery' ? 'Request a new reset link' : 'Resend confirmation email'}
								</Link>
							)}
						</>
					) : mode === 'recovery' ? (
						<>
							<h2 className={styles['pending-title']}>Set a New Password</h2>
							<ResetPasswordForm
								accessToken={recoveryToken}
								onSuccess={() => router.replace('/login?reset=done')}
							/>
						</>
					) : (
						<>
							<h2 className={styles['pending-title']}>Verifying your link...</h2>
							<p className={styles['pending-text']}>One moment please.</p>
						</>
					)}
					<div className={styles['auth-footer']}>
						<Link href="/login">Back to sign in</Link>
					</div>
				</div>
			</div>
		</>
	);
}

export default function ConfirmPage() {
	return (
		<Suspense>
			<ConfirmView />
		</Suspense>
	);
}
