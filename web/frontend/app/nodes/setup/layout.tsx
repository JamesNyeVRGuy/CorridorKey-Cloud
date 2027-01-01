import type { Metadata } from 'next';
import type { ReactNode } from 'react';

export const metadata: Metadata = {
	title: 'Add a node — CorridorKey',
};

export default function NodesSetupLayout({ children }: { children: ReactNode }) {
	return children;
}
