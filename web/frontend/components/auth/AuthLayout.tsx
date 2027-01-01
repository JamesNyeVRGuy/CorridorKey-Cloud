import type { ReactNode } from 'react';
import Link from 'next/link';
import Wordmark from '@/components/Wordmark';
import styles from './auth.module.css';

/** Shared frame for login, signup and the email pages: wordmark, heading, then the page's own content. */
export default function AuthLayout({
	title,
	subtitle,
	children,
}: {
	title: string;
	subtitle?: ReactNode;
	children: ReactNode;
}) {
	return (
		<div className={styles['auth-page']}>
			<div className={styles['auth-art']} aria-hidden="true" />
			<div className={styles['auth-panel']}>
				<div className={styles['auth-content']}>
					<Link href="/" className={styles['auth-logo']}>
						<Wordmark />
					</Link>
					<h1 className={styles['auth-title']}>{title}</h1>
					{subtitle && <p className={styles['auth-subtitle']}>{subtitle}</p>}
					{children}
				</div>
			</div>
		</div>
	);
}
