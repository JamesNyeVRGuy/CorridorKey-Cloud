// Load test: many idle live-update sockets plus a light REST mix.
// See README.md in this directory.
import http from 'k6/http';
import ws from 'k6/ws';
import { check, sleep } from 'k6';
import { SharedArray } from 'k6/data';
import { Counter, Rate, Trend } from 'k6/metrics';

const BASE_URL = (__ENV.BASE_URL || 'http://localhost:3000').replace(/\/$/, '');
const WS_URL = __ENV.WS_URL || `${BASE_URL.replace(/^http/, 'ws')}/ws`;
const SOCKETS = Number(__ENV.SOCKETS || 10);
const RAMP = __ENV.RAMP || '30s';
const HOLD = __ENV.HOLD || '1m';
const REST_RPS = Number(__ENV.REST_RPS || 5);
const TOPICS = (__ENV.TOPICS || 'jobs').split(',').filter(Boolean);

// Empty when the target runs with auth disabled.
const tokens = new SharedArray('tokens', () =>
	__ENV.TOKENS ? JSON.parse(open(__ENV.TOKENS)) : [''],
);

const readyTime = new Trend('ws_ready_time', true);
const readyRate = new Rate('ws_ready');
const restarts = new Counter('ws_close_restart');
const authCloses = new Counter('ws_close_auth');
const limitCloses = new Counter('ws_close_limit');

export const options = {
	scenarios: {
		sockets: {
			executor: 'ramping-vus',
			exec: 'socket',
			startVUs: 0,
			stages: [
				{ duration: RAMP, target: SOCKETS },
				{ duration: HOLD, target: SOCKETS },
			],
			gracefulRampDown: '5s',
			gracefulStop: '5s',
		},
		rest: {
			executor: 'constant-arrival-rate',
			exec: 'rest',
			rate: REST_RPS,
			timeUnit: '1s',
			duration: HOLD,
			startTime: RAMP,
			preAllocatedVUs: Math.max(5, REST_RPS),
			maxVUs: Math.max(20, REST_RPS * 4),
		},
	},
	thresholds: {
		http_req_duration: ['p(95)<200'],
		http_req_failed: ['rate<0.01'],
		ws_ready: ['rate>0.99'],
		ws_ready_time: ['p(95)<1000'],
		ws_close_auth: ['count==0'],
		ws_close_limit: ['count==0'],
	},
};

const tokenFor = (n) => tokens[n % tokens.length];

export function socket() {
	const token = tokenFor(__VU);
	const started = Date.now();
	let ready = false;
	let counted = false; // a failed handshake is recorded once

	ws.connect(WS_URL, {}, (conn) => {
		conn.on('open', () => conn.send(JSON.stringify({ type: 'auth', token })));
		conn.on('message', (data) => {
			if (ready || JSON.parse(data).type !== 'ready') return;
			ready = true;
			readyTime.add(Date.now() - started);
			readyRate.add(true);
			// Servers with topic subscriptions only deliver events for subscribed topics.
			conn.send(JSON.stringify({ type: 'subscribe', topics: TOPICS }));
		});
		conn.on('close', (code) => {
			if (!ready && !counted) {
				counted = true;
				readyRate.add(false);
			}
			if (code === 1012) restarts.add(1);
			else if (code === 4001) authCloses.add(1);
			else if (code === 4029) limitCloses.add(1);
		});
		conn.setTimeout(() => {
			if (!ready) conn.close();
		}, 10000);
	});

	// ws_ready is recorded inside the handlers: sockets held to the end of the
	// test are stopped before ws.connect returns.
	// The connection ended: wait with jitter before reconnecting, like the browser.
	sleep(Math.random() * 5);
}

function get(path, name, token) {
	const headers = token ? { Authorization: `Bearer ${token}` } : {};
	const res = http.get(`${BASE_URL}${path}`, { headers, tags: { name } });
	check(res, { [`${name} 200`]: (r) => r.status === 200 });
}

export function rest() {
	// Spread requests over users so the per-user rate limit is not what gets measured.
	const token = tokenFor(Math.floor(Math.random() * tokens.length));
	const pick = Math.random();
	if (pick < 0.35) get('/api/clips', 'list_clips', token);
	else if (pick < 0.7) get('/api/jobs', 'list_jobs', token);
	else if (pick < 0.85) get('/api/projects', 'list_projects', token);
	else get('/api/status', 'status', token);
}
