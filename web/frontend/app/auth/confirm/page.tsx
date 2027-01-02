'use client';

import { Suspense, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import { SESSION_HEADERS, storeSession, withSessionLock } from '@/lib/auth';
import { consumeAfterAuthPath } from '@/lib/entry';
import ResetPasswordForm from './ResetPasswordForm';
import AuthLayout from '@/components/auth/AuthLayout';
import { Button } from '@/components/ui/button';
import styles from '@/components/auth/auth.module.css';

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
				const { res, data } = await withSessionLock(async () => {
					const res = await fetch('/api/auth/verify', {
						method: 'POST',
						headers: SESSION_HEADERS,
						body: JSON.stringify({ token_hash: tokenHash, type }),
						signal: AbortSignal.timeout(30_000),
					});
					const data = await res.json().catch(() => ({}));
					if (res.ok && type === 'signup') storeSession(data);
					return { res, data };
				});
				if (!res.ok) {
					fail(data.code ?? '', data.detail ?? 'We could not verify this link.');
					return;
				}
				if (type === 'recovery') {
					setRecoveryToken(data.reset_token);
					setMode('recovery');
					return;
				}
				router.replace(consumeAfterAuthPath());
			} catch {
				fail('', 'We could not verify this link. Please try again.');
			}
		}
		verify();
	}, [router, tokenHash, type]);

	const recovery = type === 'recovery';
	const title =
		mode === 'error'
			? recovery
				? 'Reset link problem'
				: 'Confirmation failed'
			: mode === 'recovery'
				? 'Set a new password'
				: 'Checking your link...';

	return (
		<>
			<AuthLayout title={title}>
				{mode === 'error' ? (
					<>
						<p className={styles['auth-text']}>{error}</p>
						{errorCode !== 'banned' && (
							<Button asChild size="xl" variant="outline" className="mt-8 self-start">
								<Link href={recovery ? '/login' : '/pending'}>
									{recovery ? 'Request a new reset link' : 'Resend confirmation email'}
								</Link>
							</Button>
						)}
					</>
				) : mode === 'recovery' ? (
					<>
						<ResetPasswordForm resetToken={recoveryToken} onSuccess={() => router.replace('/login?reset=done')} />
					</>
				) : (
					<>
						<p className={styles['auth-text']}>One moment please.</p>
					</>
				)}
				<div className={styles['auth-footer']}>
					<Link href="/login">Back to log in</Link>
				</div>
			</AuthLayout>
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
