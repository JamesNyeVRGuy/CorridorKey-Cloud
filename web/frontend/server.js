/**
 * CorridorKey WebUI — custom server.
 *
 * Proxies /api and /ws (including WebSocket upgrades) to the API backend
 * (CK_API_PROXY) and serves the Next.js app for everything else.
 * Used in both development (`npm run dev`) and production (`npm start`).
 *
 * CK_API_PROXY defaults:
 * - local dev:   http://localhost:3000
 * - dev container: http://api:3000 (set in develop/compose.yaml)
 * - prod image:  http://corridorkey-api:3000 (compose API service)
 */
import { createServer } from 'node:http';
import { parse } from 'node:url';
import httpProxy from 'http-proxy';
import next from 'next';

const dev = process.env.NODE_ENV !== 'production';
const hostname = process.env.HOST || '0.0.0.0';
const port = parseInt(process.env.PORT || '5173', 10);
const apiTarget = process.env.CK_API_PROXY || 'http://localhost:3000';

const app = next({ dev, hostname, port });
const handle = app.getRequestHandler();

const proxy = httpProxy.createProxyServer({
	target: apiTarget,
	changeOrigin: true,
	ws: true,
	xfwd: true,
});

// Use the actual connection scheme for upstream proxy-header handling. The
// incoming Host is replaced by http-proxy's target Host (changeOrigin above).
function setForwardedProto(proxyReq, req) {
	const forwardedProto = req.headers['x-forwarded-proto'];
	const proto = typeof forwardedProto === 'string' && /^(http|https)$/.test(forwardedProto)
		? forwardedProto
		: (req.socket.encrypted ? 'https' : 'http');
	proxyReq.setHeader('X-Forwarded-Proto', proto);
}
proxy.on('proxyReq', setForwardedProto);
proxy.on('proxyReqWs', setForwardedProto);

proxy.on('error', (err, req, res) => {
	console.error('[proxy] error:', err.message);
	try {
		if (res && typeof res.writeHead === 'function' && !res.headersSent) {
			res.writeHead(502, { 'Content-Type': 'application/json' });
			res.end(JSON.stringify({ detail: 'API backend unavailable' }));
		} else if (res && typeof res.destroy === 'function' && !res.destroyed) {
			res.destroy();
		}
	} catch {
		// cleanup best-effort; ignore
	}
});

async function start() {
	await app.prepare();

	const server = createServer((req, res) => {
		const { pathname } = parse(req.url || '/', true);
		if (pathname.startsWith('/api/') || pathname === '/api' || (pathname === '/ws' || pathname.startsWith('/ws/'))) {
			proxy.web(req, res, { target: apiTarget });
			return;
		}
		handle(req, res, parse(req.url || '/', true));
	});

	// Only /ws and /api upgrades go to the API backend. Every other upgrade
	// (notably the dev-mode HMR websocket under /_next/) belongs to Next.js;
	// destroying it leaves the dev client unable to hydrate.
	const handleNextUpgrade = app.getUpgradeHandler();
	server.on('upgrade', (req, socket, head) => {
		const { pathname } = parse(req.url || '/', true);
		if (pathname === '/ws' || pathname.startsWith('/ws/') || pathname === '/api' || pathname.startsWith('/api/')) {
			proxy.ws(req, socket, head);
		} else {
			handleNextUpgrade(req, socket, head);
		}
	});

	server.listen(port, hostname, () => {
		console.log(
			`> CorridorKey WebUI ready on http://${hostname}:${port} (mode: ${dev ? 'development' : 'production'})`
		);
		console.log(`> Proxying /api and /ws -> ${apiTarget}`);
	});
}

start().catch((err) => {
	console.error('Failed to start server:', err);
	process.exit(1);
});
