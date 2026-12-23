import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import net from 'node:net';

const port = 19000 + Math.floor(Math.random() * 20000);
const child = spawn(process.execPath, ['server.js'], {
	 cwd: new URL('..', import.meta.url),
	 env: { ...process.env, PORT: String(port), HOST: '127.0.0.1', NODE_ENV: 'production' },
	 stdio: ['ignore', 'pipe', 'pipe'],
});

try {
	await new Promise((resolve, reject) => {
		const timer = setTimeout(() => reject(new Error('server did not start')), 30000);
		child.stdout.on('data', (chunk) => {
			if (chunk.toString().includes('ready on')) { clearTimeout(timer); resolve(); }
		});
		child.once('exit', (code) => reject(new Error(`server exited during startup: ${code}`)));
	});

	const badResponse = await new Promise((resolve, reject) => {
		const socket = net.connect(port, '127.0.0.1');
		let response = '';
		socket.on('connect', () => socket.write('GET http:// HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n'));
		socket.on('data', (chunk) => { response += chunk.toString(); });
		socket.on('end', () => resolve(response));
		socket.on('error', reject);
	});
	assert.match(badResponse, /^HTTP\/1\.1 400/);
	const healthyResponse = await fetch(`http://127.0.0.1:${port}/`);
	assert.equal(healthyResponse.status, 200);
	console.log('bad absolute-form request returned 400; server remained healthy');
} finally {
	child.kill('SIGTERM');
}
