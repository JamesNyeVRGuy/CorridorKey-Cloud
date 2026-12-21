import type { Metadata } from 'next';
import type { ReactNode } from 'react';

export const metadata: Metadata = {
	title: 'Confirm Your Email — CorridorKey',
};

export default function PendingLayout({ children }: { children: ReactNode }) {
	return children;
}
