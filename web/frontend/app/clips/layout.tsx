import type { Metadata } from 'next';
import type { ReactNode } from 'react';

export const metadata: Metadata = {
	title: 'Clips — CorridorKey',
};

export default function ClipsLayout({ children }: { children: ReactNode }) {
	return children;
}
