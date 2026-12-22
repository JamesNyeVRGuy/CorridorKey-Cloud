import type { NextConfig } from 'next';

const assetExtensions = 'svg|png|jpg|jpeg|webp|gif|ico|woff|woff2|ttf|otf';

// Unversioned public brand assets served from public/. One-day freshness with
// a week of stale-while-revalidate keeps CDNs fast while bounding staleness
// after a deploy. Add new brand assets here; exact sources keep build output
// under /_next/static on Next's own headers.
const brandAssets = ['/Corridor_Digital_Logo.svg', '/favicon.svg', '/og-image.png'];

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
	// API proxying (/api, /ws including WebSocket upgrades) is handled by the
	// custom server (server.js) so the same server works in dev and prod.
	// No rewrites are needed here.
	reactStrictMode: true,
	async headers() {
		return [
			...brandAssets.map((source) => ({
				source,
				headers: [
					{
						key: 'Cache-Control',
						value: 'public, max-age=86400, stale-while-revalidate=604800',
					},
				],
			})),
			{
				// Content-addressed assets (name-<hash>.ext) never change, so
				// they can be cached for a year.
				source: `/(.*)-([a-f0-9]{6,})\\.(${assetExtensions})`,
				headers: [
					{
						key: 'Cache-Control',
						value: 'public, max-age=31536000, immutable',
					},
				],
			},
			...publicPages.map((source) => ({
				source,
				headers: [
					{
						key: 'Cache-Control',
						value: 'public, max-age=0, must-revalidate',
					},
				],
			})),
		];
	},
};

export default nextConfig;