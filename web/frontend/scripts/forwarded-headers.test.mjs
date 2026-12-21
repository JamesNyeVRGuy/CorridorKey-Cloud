import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';

function pickPort(base) {
	return base + Math.floor(Math.random() * 20000);
}

function startEchoServer() {
	return new Promise((resolve, reject) => {
		const server = createServer((req, res) => {
			res.writeHead(200, { 'Content-Type': 'application/json' });
			res.end(JSON.stringify({
				forwardedFor: req.headers['x-forwarded-for'] ?? null,
				forwardedHost: req.headers['x-forwarded-host'] ?? null,
				forwardedProto: req.headers['x-forwarded-proto'] ?? null,
			}));
		});
		server.on('error', reject);
		server.listen(0, '127.0.0.1', () => resolve(server));
	});
}

function startWebServer(echoPort, trustedProxies, publicUrl = '') {
	const port = pickPort(19000);
	const child = spawn(process.execPath, ['server.js'], {
		cwd: new URL('..', import.meta.url),
		env: {
			...process.env,
			PORT: String(port),
			HOST: '127.0.0.1',
			NODE_ENV: 'production',
			CK_API_PROXY: `http://127.0.0.1:${echoPort}`,
			CK_TRUSTED_PROXIES: trustedProxies,
			CK_PUBLIC_URL: publicUrl,
		},
		stdio: ['ignore', 'pipe', 'pipe'],
	});
	const ready = new Promise((resolve, reject) => {
		const timer = setTimeout(() => reject(new Error('server did not start')), 30000);
		child.stdout.on('data', (chunk) => {
			if (chunk.toString().includes('ready on')) { clearTimeout(timer); resolve(port); }
		});
		child.once('exit', (code) => reject(new Error(`server exited during startup: ${code}`)));
	});
	return { child, ready };
}

const echo = await startEchoServer();
const echoPort = echo.address().port;

try {
	// Case 1: the client is not a trusted proxy, so the forwarded header is
	// overwritten with the socket address instead of the spoofed value.
	{
		const { child, ready } = startWebServer(echoPort, '10.255.255.1', 'https://public.example.test');
		const port = await ready;
		try {
			const response = await fetch(`http://127.0.0.1:${port}/api/health`, {
				headers: {
					'X-Forwarded-For': '203.0.113.9',
					'X-Forwarded-Host': 'attacker.example',
					Host: 'attacker.example',
					'X-Forwarded-Proto': 'https',
				},
			});
			const body = await response.json();
			assert.equal(response.status, 200);
			assert.match(body.forwardedFor ?? '', /^(::ffff:)?127\.0\.0\.1$/);
			assert.equal(body.forwardedHost, 'public.example.test');
			assert.equal(body.forwardedProto, 'http');
		} finally {
			child.kill('SIGTERM');
		}
	}

	// Case 2: the client is a trusted proxy, so the forwarded chain is kept.
	{
		const { child, ready } = startWebServer(echoPort, '127.0.0.1', 'https://public.example.test');
		const port = await ready;
		try {
			const response = await fetch(`http://127.0.0.1:${port}/api/health`, {
				headers: {
					'X-Forwarded-For': '203.0.113.9',
					'X-Forwarded-Host': 'attacker.example',
				},
			});
			const body = await response.json();
			assert.equal(response.status, 200);
			assert.equal(body.forwardedFor, '203.0.113.9');
			assert.match(body.forwardedHost ?? '', /^127\.0\.0\.1:\d+$/);
			assert.equal(body.forwardedProto, 'http');
		} finally {
			child.kill('SIGTERM');
		}
	}

	// Case 3: an untrusted client with no CK_PUBLIC_URL configured must not
	// receive an empty X-Forwarded-Host header; the header is omitted.
	{
		const { child, ready } = startWebServer(echoPort, '10.255.255.1', '');
		const port = await ready;
		try {
			const response = await fetch(`http://127.0.0.1:${port}/api/health`, {
				headers: {
					'X-Forwarded-Host': 'attacker.example',
					Host: 'attacker.example',
				},
			});
			const body = await response.json();
			assert.equal(response.status, 200);
			assert.equal(body.forwardedHost, null);
		} finally {
			child.kill('SIGTERM');
		}
	}

	console.log('forwarded headers honored only from trusted proxies');
} finally {
	echo.close();
}
