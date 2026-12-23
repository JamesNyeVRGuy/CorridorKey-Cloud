import type { Metadata } from 'next';
import type { ReactNode } from 'react';

export const metadata: Metadata = {
	title: 'System — Admin — CorridorKey',
};

export default function AdminSystemLayout({ children }: { children: ReactNode }) {
	return children;
}
