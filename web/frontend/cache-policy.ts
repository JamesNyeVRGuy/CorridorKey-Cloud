// Cache-Control values sent by the Next.js server. The edge serves
// /_next/static and the brand assets itself, so keep deploy/Caddyfile in step.

// Prerendered HTML. Browsers revalidate every time (ETag); a shared cache keeps
// it for a minute, then serves it stale while refetching, so no purge is needed
// on deploy. If the deploy purges the CDN, raise s-maxage (e.g. 31536000) and
// drop stale-while-revalidate.
export const PAGE_CACHE_CONTROL = 'public, max-age=0, s-maxage=60, stale-while-revalidate=86400';

// The only pages a shared cache may store. Everything else the server renders
// gets NO_STORE_CACHE_CONTROL, so a new page stays uncached until listed here.
// /auth/* carries confirmation and reset state and is deliberately left out.
export const CACHED_PAGES = [
	'/',
	'/admin',
	'/admin/audit',
	'/admin/system',
	'/admin/users',
	'/clips',
	'/clips/:name',
	'/jobs',
	'/login',
	'/nodes',
	'/nodes/setup',
	'/orgs',
	'/orgs/:id',
	'/pending',
	'/privacy',
	'/profile',
	'/settings',
	'/signup',
	'/status',
	'/terms',
];

export const NO_STORE_CACHE_CONTROL = 'private, no-store';

// Unversioned files in public/.
export const BRAND_CACHE_CONTROL = 'public, max-age=86400, stale-while-revalidate=604800';

export const BRAND_ASSETS = [
	'/Corridor_Digital_Logo.svg',
	'/favicon.svg',
	'/og-image.png',
	'/landing/:path*',
];
