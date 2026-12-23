import type { NextConfig } from 'next';
import {
	BRAND_ASSETS,
	BRAND_CACHE_CONTROL,
	CACHED_PAGES,
	NO_STORE_CACHE_CONTROL,
	PAGE_CACHE_CONTROL,
} from './cache-policy';

const cacheControl = (source: string, value: string) => ({
	source,
	headers: [{ key: 'Cache-Control', value }],
});

// Every path except Next's build output, which keeps its immutable header.
const ALL_BUT_BUILD_OUTPUT = '/((?!_next/).*)';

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
		// The last matching rule wins: nothing is cacheable unless listed after
		// the default. Listed pages hold no user data (the browser fetches it).
		return [
			cacheControl(ALL_BUT_BUILD_OUTPUT, NO_STORE_CACHE_CONTROL),
			...CACHED_PAGES.map((source) => cacheControl(source, PAGE_CACHE_CONTROL)),
			// Client-side navigation asks the same URL for an RSC payload. Keep it
			// out of shared caches, or a CDN that ignores Vary could serve it as HTML.
			{
				...cacheControl(ALL_BUT_BUILD_OUTPUT, NO_STORE_CACHE_CONTROL),
				has: [{ type: 'header' as const, key: 'rsc' }],
			},
			...BRAND_ASSETS.map((source) => cacheControl(source, BRAND_CACHE_CONTROL)),
		];
	},
};

export default nextConfig;
