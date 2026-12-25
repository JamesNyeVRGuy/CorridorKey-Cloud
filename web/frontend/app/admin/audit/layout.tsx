import type { Metadata } from 'next';
import type { ReactNode } from 'react';

export const metadata: Metadata = {
	title: 'Audit Log — Admin — CorridorKey',
};

export default function AdminAuditLayout({ children }: { children: ReactNode }) {
	return children;
}
