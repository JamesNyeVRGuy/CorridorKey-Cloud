import type { Metadata } from 'next';
import type { ReactNode } from 'react';

// The HTML depends only on the path (the title is the clip name from the URL; the
// page fetches clip data in the browser), so render each path once and cache it.
export const dynamicParams = true;

export function generateStaticParams() {
	return [];
}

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
