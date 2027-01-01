'use client';

import { useEffect, useState, type ReactNode } from 'react';
import Link from 'next/link';
import { LinkTabs, Page, PageHeader } from '@/components/page';
import { usePathname } from 'next/navigation';
import { getStoredUser } from '@/lib/auth';
import styles from './layout.module.css';

const navItems = [
	{ href: '/admin', label: 'Overview' },
	{ href: '/admin/users', label: 'Users' },
	{ href: '/admin/system', label: 'System' },
	{ href: '/admin/storage', label: 'Storage' },
	{ href: '/admin/audit', label: 'Audit log' },
];

export default function AdminShell({ children }: { children: ReactNode }) {
	const pathname = usePathname();
	const [authorized, setAuthorized] = useState(false);
	const [checked, setChecked] = useState(false);

	useEffect(() => {
		const user = getStoredUser();
		setAuthorized(user?.tier === 'platform_admin');
		setChecked(true);
	}, []);

	function isActive(href: string): boolean {
		if (href === '/admin') return pathname === '/admin';
		return pathname === href || pathname.startsWith(href + '/');
	}

	if (checked && !authorized) {
		return (
			<div className={styles['denied-wrap']}>
				<div className={styles['denied-card']}>
					<span className={styles['denied-label']}>Access denied</span>
					<p className={styles['denied-text']}>Platform admin access required.</p>
					<Link href="/clips" className={styles['denied-link']}>
						Back to dashboard
					</Link>
				</div>
			</div>
		);
	}
	if (!checked) return null;

	return (
		<Page>
			<PageHeader title="Admin" />
			<LinkTabs label="Admin sections" tabs={navItems} isActive={isActive} />
			{children}
		</Page>
	);
}
