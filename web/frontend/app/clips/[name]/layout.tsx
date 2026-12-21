import type { Metadata } from 'next';
import type { ReactNode } from 'react';

export async function generateMetadata({ params }: { params: Promise<{ name: string }> }): Promise<Metadata> {
	const { name } = await params;
	let clipName = name;
	try {
		clipName = decodeURIComponent(name);
	} catch {
		// keep the raw segment
	}
	return { title: `${clipName} — CorridorKey` };
}

export default function ClipDetailLayout({ children }: { children: ReactNode }) {
	return children;
}
