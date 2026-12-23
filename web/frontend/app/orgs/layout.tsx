import type { Metadata } from 'next';
import type { ReactNode } from 'react';

export const metadata: Metadata = {
	title: 'Organizations — CorridorKey',
};

export default function OrgsLayout({ children }: { children: ReactNode }) {
	return children;
}
