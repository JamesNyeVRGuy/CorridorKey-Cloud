import type { NextConfig } from 'next';

const nextConfig: NextConfig = {
	// API proxying (/api, /ws including WebSocket upgrades) is handled by the
	// custom server (server.js) so the same server works in dev and prod.
	// No rewrites are needed here.
	reactStrictMode: true,
};

export default nextConfig;