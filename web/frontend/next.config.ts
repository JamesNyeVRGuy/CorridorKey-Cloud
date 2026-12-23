import type { NextConfig } from 'next';

// Statically prerendered public pages. Next serves them with s-maxage=31536000
// and the edge would cache them for a year; these force revalidation so auth,
// Turnstile, and config changes ship with the next deploy. ETags make the
// revalidation cheap.
const publicPages = [
	'/',
	'/login',
	'/signup',
	'/pending',
	'/status',
	'/auth/confirm',
	'/terms',
	'/privacy',
];

const nextConfig: NextConfig = {
	// Emit a self-contained server bundle (.next/standalone/server.js) for the
	// runtime container; Caddy handles API proxying and static assets.
	output: 'standalone',
	reactStrictMode: true,
	async headers() {
		return publicPages.map((source) => ({
			source,
			headers: [
				{
					key: 'Cache-Control',
					value: 'public, max-age=0, must-revalidate',
				},
			],
		}));
	},
};

export default nextConfig;