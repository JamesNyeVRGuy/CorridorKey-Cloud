import type { ReactNode } from 'react';

// The HTML holds no user data (the page fetches it in the browser), so render
// each path on its first request and cache it.
export const dynamicParams = true;

export function generateStaticParams() {
	return [];
}

export default function OrgDetailLayout({ children }: { children: ReactNode }) {
	return children;
}
