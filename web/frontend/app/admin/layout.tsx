'use client';

import { useEffect, useState, type ReactNode } from 'react';
import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { getStoredUser } from '@/lib/auth';
import styles from './layout.module.css';

const navItems = [
	{ href: '/admin', label: 'Overview', icon: 'grid' },
	{ href: '/admin/users', label: 'Users', icon: 'users' },
	{ href: '/admin/system', label: 'System', icon: 'settings' },
	{ href: '/admin/audit', label: 'Audit Log', icon: 'scroll' },
];

export default function AdminLayout({ children }: { children: ReactNode }) {
	const pathname = usePathname();
	const [authorized, setAuthorized] = useState(false);
	const [checked, setChecked] = useState(false);

	useEffect(() => {
		const user = getStoredUser();
		// eslint-disable-next-line react-hooks/set-state-in-effect -- localStorage is only readable on the client
		setAuthorized(user?.tier === 'platform_admin');
		setChecked(true);
	}, []);

	function isActive(href: string): boolean {
		if (href === '/admin') return pathname === '/admin';
		return pathname.startsWith(href);
	}

	if (checked && !authorized) {
		return (
			<div className={styles['denied-wrap']}>
				<div className={styles['denied-card']}>
					<span className={`${styles['denied-label']} mono`}>ACCESS DENIED</span>
					<p className={styles['denied-text']}>Platform admin access required.</p>
					<Link href="/clips" className={`${styles['denied-link']} mono`}>
						Back to dashboard
					</Link>
				</div>
			</div>
		);
	}
	if (!checked) return null;

	return (
		<div className={styles['admin-shell']}>
			<header className={styles['admin-header']}>
				<h1 className={styles['admin-title']}>Admin</h1>
				<nav className={styles['admin-nav']}>
					{navItems.map((item) => (
						<Link
							key={item.href}
							href={item.href}
							className={`${styles['nav-item']} mono${isActive(item.href) ? ` ${styles.active}` : ''}`}
						>
							{item.label}
						</Link>
					))}
				</nav>
			</header>
			<div className={styles['admin-content']}>{children}</div>
		</div>
	);
}
