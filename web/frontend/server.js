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
 * - prod image:  http://127.0.0.1:3001 (internal uvicorn)
 */
import { createServer } from 'node:http';
import { parse } from 'node:url';
import httpProxy from 'http-proxy';
import next from 'next';

const dev = process.env.NODE_ENV !== 'production';
const hostname = process.env.HOST || '0.0.0.0';
const port = parseInt(process.env.PORT || (dev ? '5173' : '3000'), 10);
const apiTarget = process.env.CK_API_PROXY || 'http://localhost:3000';

const app = next({ dev, hostname, port });
const handle = app.getRequestHandler();

const proxy = httpProxy.createProxyServer({
	target: apiTarget,
	changeOrigin: true,
	ws: true,
});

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
		if (pathname.startsWith('/api/') || pathname === '/api' || pathname.startsWith('/ws')) {
			proxy.web(req, res, { target: apiTarget });
			return;
		}
		handle(req, res, parse(req.url || '/', true));
	});

	server.on('upgrade', (req, socket, head) => {
		const { pathname } = parse(req.url || '/', true);
		if (pathname.startsWith('/ws')) {
			proxy.ws(req, socket, head);
		} else {
			socket.destroy();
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