import type { NextConfig } from 'next';
import { BRAND_ASSETS, BRAND_CACHE_CONTROL, PAGE_CACHE_CONTROL } from './cache-policy';

const cacheControl = (source: string, value: string) => ({
	source,
	headers: [{ key: 'Cache-Control', value }],
});

const PAGE_SOURCE = '/((?!_next/|api/|ws$|ws/).*)';

const nextConfig: NextConfig = {
	// Emit a self-contained server bundle (.next/standalone/server.js) for the
	// runtime container; Caddy handles API proxying and static assets.
	output: 'standalone',
	reactStrictMode: true,
	experimental: {
		// /clips/[name] and /orgs/[id] are cached on first request and any path
		// can be requested, so keep those entries in the bounded memory cache
		// rather than writing one set of files per path to disk.
		isrFlushToDisk: false,
	},
	async headers() {
		// Pages hold no user data (the browser fetches it). Without this Next
		// sends s-maxage=31536000. /_next/static keeps Next's immutable header.
		// The last matching rule wins, so brand assets come after the pages.
		return [
			cacheControl(PAGE_SOURCE, PAGE_CACHE_CONTROL),
			// Client-side navigation asks the same URL for an RSC payload. Keep it
			// out of shared caches, or a CDN that ignores Vary could serve it as HTML.
			{ ...cacheControl(PAGE_SOURCE, 'private, no-store'), has: [{ type: 'header' as const, key: 'rsc' }] },
			...BRAND_ASSETS.map((source) => cacheControl(source, BRAND_CACHE_CONTROL)),
		];
	},
};

export default nextConfig;
