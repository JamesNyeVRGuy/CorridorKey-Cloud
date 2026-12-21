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
import { createServer, STATUS_CODES } from 'node:http';
import { isIP } from 'node:net';
import httpProxy from 'http-proxy';
import next from 'next';

const dev = process.env.NODE_ENV !== 'production';
const hostname = process.env.HOST || '0.0.0.0';
const port = parseInt(process.env.PORT || '5173', 10);
const apiTarget = process.env.CK_API_PROXY || 'http://localhost:3000';
const apiProxyTimeoutMs = Number.parseInt(process.env.CK_API_PROXY_TIMEOUT_MS || '300000', 10);
const proxyTimeoutMs = Number.parseInt(process.env.CK_PROXY_TIMEOUT_MS || '300000', 10);
function parseTimeoutMs(name, raw, fallback) {
	if (raw === undefined) return fallback;
	const value = Number.parseInt(raw, 10);
	if (!Number.isSafeInteger(value) || value < 0) {
		console.warn(`[server] ${name}="${raw}" is not a non-negative integer; using ${fallback}.`);
		return fallback;
	}
	return value;
}

const requestTimeoutMs = parseTimeoutMs('CK_REQUEST_TIMEOUT_MS', process.env.CK_REQUEST_TIMEOUT_MS, 0);
let headersTimeoutMs = parseTimeoutMs('CK_HEADERS_TIMEOUT_MS', process.env.CK_HEADERS_TIMEOUT_MS, 60000);
if (requestTimeoutMs > 0 && headersTimeoutMs > requestTimeoutMs) {
	console.warn(
		`[server] CK_HEADERS_TIMEOUT_MS (${headersTimeoutMs}) must be <= CK_REQUEST_TIMEOUT_MS (${requestTimeoutMs}); clamping headersTimeout to ${requestTimeoutMs}.`
	);
	headersTimeoutMs = requestTimeoutMs;
}
const trustedProxyEntries = (process.env.CK_TRUSTED_PROXIES || '127.0.0.1,::1')
	.split(',')
	.map((entry) => entry.trim())
	.filter(Boolean);
let configuredPublicHost = '';
if (process.env.CK_PUBLIC_URL) {
	try {
		configuredPublicHost = new URL(process.env.CK_PUBLIC_URL).host;
	} catch {
		console.warn('[server] CK_PUBLIC_URL is invalid; ignoring it for forwarded-host handling.');
	}
}

// Trusted entries are exact addresses (IPv4 or IPv6) or IPv4 CIDRs; IPv6
// entries match exact addresses only (IPv6 CIDR matching is not supported).
function isTrustedProxy(remoteAddress) {
	const address = remoteAddress?.replace(/^::ffff:/, '') || '';
	if (!isIP(address)) return false;
	return trustedProxyEntries.some((entry) => {
		const [network, prefix] = entry.split('/');
		if (!isIP(network)) return false;
		if (prefix === undefined) return address === network;
		if (isIP(address) !== 4 || isIP(network) !== 4) return false;
		const bits = Number.parseInt(prefix, 10);
		if (!Number.isInteger(bits) || bits < 0 || bits > 32) return false;
		const asInt = (ip) => ip.split('.').reduce((value, octet) => (value * 256) + Number(octet), 0) >>> 0;
		const mask = bits === 0 ? 0 : (0xffffffff << (32 - bits)) >>> 0;
		return (asInt(address) & mask) === (asInt(network) & mask);
	});
}

const app = next({ dev, hostname, port });
const handle = app.getRequestHandler();

const proxy = httpProxy.createProxyServer({
	target: apiTarget,
	changeOrigin: true,
	ws: true,
	xfwd: false,
	proxyTimeout: apiProxyTimeoutMs,
	timeout: proxyTimeoutMs,
});

// Only accept forwarded headers from explicitly trusted ingress proxies.
// changeOrigin replaces Host with the configured API target host.
function setForwardedProto(proxyReq, req) {
	const trustedProxy = isTrustedProxy(req.socket.remoteAddress);
	const forwardedProto = trustedProxy ? req.headers['x-forwarded-proto'] : undefined;
	const proto = typeof forwardedProto === 'string' && /^(http|https)$/.test(forwardedProto.trim())
		? forwardedProto.trim()
		: (req.socket.encrypted ? 'https' : 'http');
	proxyReq.setHeader('X-Forwarded-Proto', proto);
	const forwardedHost = trustedProxy
		? req.headers.host
		: configuredPublicHost;
	if (forwardedHost) {
		proxyReq.setHeader('X-Forwarded-Host', forwardedHost);
	} else {
		proxyReq.removeHeader('x-forwarded-host');
	}

	const forwardedFor = trustedProxy ? req.headers['x-forwarded-for'] : undefined;
	const clientAddress = typeof forwardedFor === 'string'
		? forwardedFor.split(',').map((part) => part.trim()).filter(Boolean).at(-1)
		: undefined;
	proxyReq.setHeader('X-Forwarded-For', clientAddress || req.socket.remoteAddress || 'unknown');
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

	const server = createServer({ requestTimeout: requestTimeoutMs, headersTimeout: headersTimeoutMs }, (req, res) => {
		try {
			const parsedUrl = new URL(req.url || '/', 'http://localhost');
			const pathname = parsedUrl.pathname;
			if (!pathname) {
				res.writeHead(400).end('Bad Request');
				return;
			}
			const isApiPath = pathname === '/api' || pathname.startsWith('/api/');
			const isWebSocketPath = pathname === '/ws' || pathname.startsWith('/ws/');
			const isApiUtilityPath = pathname === '/metrics' || pathname === '/docs' || pathname.startsWith('/docs/') || pathname === '/redoc' || pathname === '/openapi.json';
			if (isApiPath || isWebSocketPath || isApiUtilityPath) {
				proxy.web(req, res, { target: apiTarget });
				return;
			}
			// Never forward parsedUrl here: Next re-serializes it onto req.url, so a
			// base-derived host (http://localhost/) would leak into origin-form
			// requests and trigger a redirect to port 80. Next parses req.url itself.
			Promise.resolve(handle(req, res)).catch((err) => {
				console.error('[server] request error:', err);
				if (!res.headersSent) res.writeHead(400).end('Bad Request');
				else res.destroy();
			});
		} catch (err) {
			console.error('[server] request error:', err);
			if (!res.headersSent) res.writeHead(400).end('Bad Request');
			else res.destroy();
		}
	});

	// Only /ws and /api upgrades go to the API backend. Every other upgrade
	// (notably the dev-mode HMR websocket under /_next/) belongs to Next.js;
	// destroying it leaves the dev client unable to hydrate.
	const handleNextUpgrade = app.getUpgradeHandler();
	server.on('upgrade', (req, socket, head) => {
		try {
			const pathname = new URL(req.url || '/', 'http://localhost').pathname;
			if (!pathname) {
				socket.end('HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n');
			} else if (pathname === '/ws' || pathname.startsWith('/ws/') || pathname === '/api' || pathname.startsWith('/api/')) {
				proxy.ws(req, socket, head);
			} else handleNextUpgrade(req, socket, head);
		} catch (err) {
			console.error('[server] upgrade error:', err);
			socket.end('HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n');
		}
	});
	// Mirror Node's default clientError handling: 408 for request timeouts,
	// 431 for oversized headers, 400 otherwise; only write a response while the
	// socket is still writable and no response is in flight, else destroy it so
	// a late error never corrupts a streaming response.
	server.on('clientError', (err, socket) => {
		const status = err.code === 'ERR_HTTP_REQUEST_TIMEOUT' ? 408
			: err.code === 'HPE_HEADER_OVERFLOW' ? 431
			: 400;
		if (socket.writable && !socket._httpMessage?.headersSent) {
			socket.end(`HTTP/1.1 ${status} ${STATUS_CODES[status]}\r\nConnection: close\r\n\r\n`);
		} else {
			socket.destroy();
		}
	});
	server.on('error', (err) => console.error('[server] listener error:', err));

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
