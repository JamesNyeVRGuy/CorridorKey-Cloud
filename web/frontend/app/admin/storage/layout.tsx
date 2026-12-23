import type { Metadata } from 'next';
import type { ReactNode } from 'react';

export const metadata: Metadata = {
	title: 'Storage — Admin — CorridorKey',
};

export default function AdminStorageLayout({ children }: { children: ReactNode }) {
	return children;
}
