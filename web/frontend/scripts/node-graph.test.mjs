import assert from 'node:assert/strict';
import test from 'node:test';
import { PerspectiveCamera, Raycaster, Vector2, Vector3 } from 'three';
import {
	RING_BASE_RADIUS,
	RING_SPACING,
	buildGraphAriaLabel,
	computeOrbitLayouts,
	computePanelViewOffset,
	distributeLedsAcrossUnits,
	formatAgentVersion,
	formatRelativeHeartbeat,
	getNodeGpuCount,
	getNodePositionAtTime,
	getNodeStatus,
	getNodeVramSummary,
	getPhaseAnimationState,
	getServerLedCount,
	getServerScale,
	getServerUnitCount,
	hashNodeId,
	isLocalGpuNode,
	normalizeJobPhase,
	resolveNodeActivity,
	resolveNodePhase,
} from '../lib/nodeGraph.ts';

const NOW = 1_700_000_000;

function makeNode(overrides = {}) {
	return {
		node_id: 'node-1',
		name: 'Alpha',
		status: 'online',
		paused: false,
		last_heartbeat: NOW - 5,
		version_ok: true,
		version_match: true,
		gpus: [{ index: 0, name: 'RTX 4090', vram_total_gb: 24, vram_free_gb: 16 }],
		gpu_name: 'RTX 4090',
		vram_total_gb: 24,
		vram_free_gb: 16,
		current_job_id: null,
		reputation: { score: 92 },
		phase: null,
		...overrides,
	};
}

test('hashNodeId is deterministic and unsigned 32-bit', () => {
	const a = hashNodeId('node-alpha');
	const b = hashNodeId('node-alpha');
	const c = hashNodeId('node-beta');
	assert.equal(a, b);
	assert.notEqual(a, c);
	assert.ok(a >= 0 && a <= 0xffffffff);
});

test('getNodeStatus matches card statusClass precedence', () => {
	assert.equal(getNodeStatus(makeNode({ last_heartbeat: NOW - 61 }), NOW), 'offline');
	assert.equal(getNodeStatus(makeNode({ status: 'offline', last_heartbeat: NOW }), NOW), 'offline');
	assert.equal(getNodeStatus(makeNode({ version_match: false, status: 'busy' }), NOW), 'outdated');
	assert.equal(getNodeStatus(makeNode({ version_ok: false }), NOW), 'outdated');
	assert.equal(getNodeStatus(makeNode({ status: 'busy', paused: true }), NOW), 'busy');
	assert.equal(getNodeStatus(makeNode({ paused: true }), NOW), 'paused');
	assert.equal(getNodeStatus(makeNode(), NOW), 'online');
});

test('normalizeJobPhase maps internal phases cleanly', () => {
	assert.equal(normalizeJobPhase('downloading'), 'downloading');
	assert.equal(normalizeJobPhase('uploading'), 'uploading');
	assert.equal(normalizeJobPhase('first_pass'), 'processing');
	assert.equal(normalizeJobPhase('keying'), 'processing');
	assert.equal(normalizeJobPhase('processing'), 'processing');
	assert.equal(normalizeJobPhase(''), null);
	assert.equal(normalizeJobPhase(null), null);
});

test('resolveNodePhase and resolveNodeActivity match by node_id or name and omit masked fields', () => {
	const node = makeNode({ node_id: 'n-abc', name: 'Workstation-1', status: 'busy', current_job_id: null });
	assert.deepEqual(
		resolveNodePhase(node, [{ id: 'j-1', clip_name: 'shot01', claimed_by: 'Workstation-1', phase: 'downloading', phase_current: 20, phase_total: 100 }]),
		{ phase: 'downloading', current: 20, total: 100 },
	);
	assert.deepEqual(
		resolveNodePhase(node, [{ claimed_by: 'n-abc', phase: 'first_pass', phase_current: 3, phase_total: 10 }]),
		{ phase: 'processing', current: 3, total: 10 },
	);
	assert.deepEqual(
		resolveNodePhase(node, [{ claimed_by: 'n-abc', phase: 'keying', current_frame: 40, total_frames: 100 }]),
		{ phase: 'processing', current: 40, total: 100 },
	);
	assert.deepEqual(
		resolveNodeActivity(makeNode({ status: 'busy', phase: 'uploading', current_job_id: null }), []),
		{
			phase: 'uploading',
			label: 'Uploading results',
			current: 0,
			total: 0,
			progressRatio: null,
			clipName: null,
			jobId: null,
		},
	);
	assert.deepEqual(
		resolveNodeActivity(node, [{ id: 'j-1', clip_name: 'shot01', claimed_by: 'n-abc', phase: 'uploading', phase_current: 75, phase_total: 100 }]),
		{
			phase: 'uploading',
			label: 'Uploading results',
			current: 75,
			total: 100,
			progressRatio: 0.75,
			clipName: 'shot01',
			jobId: 'j-1',
		},
	);
	assert.deepEqual(
		resolveNodePhase(makeNode({ node_id: 'local', name: 'local', status: 'busy', phase: 'uploading' }), [
			{ claimed_by: 'local', phase: 'uploading', phase_current: 1, phase_total: 2 },
		]),
		{ phase: null, current: 0, total: 0 },
	);
});

test('wireframe server unit count, LED count, distribution, and scale helpers', () => {
	assert.equal(getServerUnitCount(1), 1);
	assert.equal(getServerUnitCount(2), 1);
	assert.equal(getServerUnitCount(3), 2);
	assert.equal(getServerUnitCount(4), 2);
	assert.equal(getServerUnitCount(5), 3);
	assert.equal(getServerUnitCount(12), 3);

	assert.equal(getServerLedCount(0), 1);
	assert.equal(getServerLedCount(1), 1);
	assert.equal(getServerLedCount(4), 4);
	assert.equal(getServerLedCount(8), 8);
	assert.equal(getServerLedCount(16), 8);

	assert.deepEqual(distributeLedsAcrossUnits(1, 1), [1]);
	assert.deepEqual(distributeLedsAcrossUnits(2, 1), [2]);
	assert.deepEqual(distributeLedsAcrossUnits(4, 2), [2, 2]);
	assert.deepEqual(distributeLedsAcrossUnits(5, 3), [2, 2, 1]);
	assert.deepEqual(distributeLedsAcrossUnits(8, 3), [3, 3, 2]);

	assert.ok(getServerScale(2) > getServerScale(1));
	assert.ok(getServerScale(4) > getServerScale(2));
	assert.equal(getServerScale(12), getServerScale(6));
});

test('getNodeGpuCount and getNodeVramSummary handle multi-GPU and legacy nodes', () => {
	const dual = makeNode({
		gpus: [
			{ index: 0, name: 'A6000', vram_total_gb: 48, vram_free_gb: 36 },
			{ index: 1, name: 'A6000', vram_total_gb: 48, vram_free_gb: 12 },
		],
	});
	assert.equal(getNodeGpuCount(dual), 2);
	assert.deepEqual(getNodeVramSummary(dual), {
		usedGb: 48,
		totalGb: 96,
		freeGb: 48,
		usedPct: 50,
	});

	const legacy = makeNode({ gpus: [], gpu_name: 'L40', vram_total_gb: 40, vram_free_gb: 10 });
	assert.equal(getNodeGpuCount(legacy), 1);
	assert.deepEqual(getNodeVramSummary(legacy), {
		usedGb: 30,
		totalGb: 40,
		freeGb: 10,
		usedPct: 75,
	});
});

test('formatRelativeHeartbeat renders compact human ages', () => {
	assert.equal(formatRelativeHeartbeat(0, NOW), 'Never');
	assert.equal(formatRelativeHeartbeat(NOW - 2, NOW), 'Just now');
	assert.equal(formatRelativeHeartbeat(NOW - 18, NOW), '18s ago');
	assert.equal(formatRelativeHeartbeat(NOW - 185, NOW), '3m ago');
	assert.equal(formatRelativeHeartbeat(NOW - 7200, NOW), '2h ago');
	assert.equal(formatRelativeHeartbeat(NOW - 172800, NOW), '2d ago');
});

test('computeOrbitLayouts is stable across poll ordering, excludes local, and expands rings for 50+ nodes', () => {
	const fleet = Array.from({ length: 54 }, (_, i) => makeNode({ node_id: `node-${i}`, name: `Node ${i}` }));
	fleet.push(makeNode({ node_id: 'local', name: 'Local Server' }));

	const first = computeOrbitLayouts(fleet);
	const reversed = computeOrbitLayouts([...fleet].reverse());

	assert.equal(isLocalGpuNode({ node_id: 'local' }), true);
	assert.equal(first.has('local'), false);
	assert.equal(first.size, 54);

	let maxRing = 0;
	for (const [id, layout] of first.entries()) {
		const other = reversed.get(id);
		assert.deepEqual(layout, other);
		maxRing = Math.max(maxRing, layout.ringIndex);
		assert.ok(layout.ringRadius >= RING_BASE_RADIUS - 0.25);
		assert.ok(layout.ringRadius <= RING_BASE_RADIUS + 4 * RING_SPACING);
	}
	assert.ok(maxRing >= 3);
});

test('getNodePositionAtTime stays static with reduced motion and moves otherwise', () => {
	const layouts = computeOrbitLayouts([makeNode({ node_id: 'n-pos' })]);
	const layout = layouts.get('n-pos');
	assert.ok(layout);

	assert.deepEqual(getNodePositionAtTime(layout, 0, true), getNodePositionAtTime(layout, 12.5, true));
	assert.notDeepEqual(getNodePositionAtTime(layout, 0, false), getNodePositionAtTime(layout, 4.0, false));
});

test('getPhaseAnimationState reflects direction, pulse, offline dim, and reduced motion', () => {
	const dl = getPhaseAnimationState('busy', { phase: 'downloading', current: 50, total: 100 }, false);
	assert.equal(dl.lineActive, true);
	assert.equal(dl.flowDirection, 'out');
	assert.equal(dl.progressRatio, 0.5);
	assert.ok(dl.flowSpeed > 0);

	const ul = getPhaseAnimationState('busy', { phase: 'uploading', current: 0, total: 0 }, false);
	assert.equal(ul.lineActive, true);
	assert.equal(ul.flowDirection, 'in');
	assert.equal(ul.progressRatio, null);

	const proc = getPhaseAnimationState('busy', { phase: 'processing', current: 4, total: 10 }, false);
	assert.equal(proc.lineActive, true);
	assert.equal(proc.flowDirection, 'none');
	assert.equal(proc.pulse, true);
	assert.ok(proc.pulseStrength > 0.5);

	const off = getPhaseAnimationState('offline', { phase: 'downloading', current: 0, total: 0 }, false);
	assert.equal(off.lineActive, false);
	assert.equal(off.pulse, false);
	assert.ok(off.dimFactor < 0.6);

	const reduced = getPhaseAnimationState('busy', { phase: 'downloading', current: 50, total: 100 }, true);
	assert.equal(reduced.pulse, false);
	assert.equal(reduced.flowSpeed, 0);
	assert.equal(reduced.lineActive, true);
	assert.equal(reduced.flowDirection, 'out');
});

test('buildGraphAriaLabel summarizes online and busy remote nodes', () => {
	const label = buildGraphAriaLabel(
		[
			makeNode({ node_id: 'n1', status: 'online' }),
			makeNode({ node_id: 'n2', status: 'busy' }),
			makeNode({ node_id: 'n3', status: 'offline' }),
			makeNode({ node_id: 'local', status: 'busy' }),
		],
		NOW,
	);
	assert.equal(label, 'Render farm 3D graph: 2 nodes online, 1 busy, 3 total');
});

test('computePanelViewOffset handles closed, desktop, narrow desktop, 768 px limit, and partial factor', () => {
	// Closed and non-positive factors
	assert.deepEqual(computePanelViewOffset(1440, 900, 0), { offsetX: 0, offsetY: 0 });
	assert.deepEqual(computePanelViewOffset(1440, 900, -0.5), { offsetX: 0, offsetY: 0 });

	// 768 px limit and narrower viewports
	assert.deepEqual(computePanelViewOffset(768, 900, 1), { offsetX: 0, offsetY: 0 });
	assert.deepEqual(computePanelViewOffset(390, 844, 1), { offsetX: 0, offsetY: 0 });
	assert.deepEqual(computePanelViewOffset(769, 900, 1), { offsetX: 186, offsetY: 0 });

	// Desktop and narrow desktop
	assert.deepEqual(computePanelViewOffset(1440, 900, 1), { offsetX: 186, offsetY: 0 });
	assert.deepEqual(computePanelViewOffset(900, 700, 1), { offsetX: 186, offsetY: 0 });

	// Partial easing factor
	assert.deepEqual(computePanelViewOffset(1200, 800, 0.5), { offsetX: 93, offsetY: 0 });
	assert.deepEqual(computePanelViewOffset(1200, 800, 0.25), { offsetX: 46.5, offsetY: 0 });
});

test('camera view offset centres the hub in the free area and preserves raycast picking', () => {
	const width = 1200;
	const height = 800;
	const camera = new PerspectiveCamera(44, width / height, 0.2, 160);
	camera.position.set(0, 0, 17.6);
	camera.lookAt(0, 0, 0);
	camera.updateMatrixWorld();

	const hub = new Vector3(0, 0, 0);
	const nodePos = new Vector3(3.5, 1.2, -1.0);
	const toPx = (ndc) => ((ndc.x + 1) / 2) * width;

	const unshiftedHubX = toPx(hub.clone().project(camera));
	assert.ok(Math.abs(unshiftedHubX - width / 2) < 1e-6);

	const { offsetX, offsetY } = computePanelViewOffset(width, height, 1);
	camera.setViewOffset(width, height, offsetX, offsetY, width, height);

	// Free area left of the panel (360px wide, 12px from right edge) is [0, 828], centre is 414 px
	const shiftedHubX = toPx(hub.clone().project(camera));
	assert.ok(Math.abs(shiftedHubX - (width - 372) / 2) < 1e-6);

	// Raycasting through a shifted node's screen position still hits that node
	const projectedNode = nodePos.clone().project(camera);
	const raycaster = new Raycaster();
	raycaster.setFromCamera(new Vector2(projectedNode.x, projectedNode.y), camera);
	const t = (nodePos.z - raycaster.ray.origin.z) / raycaster.ray.direction.z;
	const hit = raycaster.ray.origin.clone().addScaledVector(raycaster.ray.direction, t);
	assert.ok(hit.distanceTo(nodePos) < 1e-6);

	// Clearing the offset restores the hub to canvas centre
	camera.clearViewOffset();
	const clearedHubX = toPx(hub.clone().project(camera));
	assert.ok(Math.abs(clearedHubX - width / 2) < 1e-6);
});

test('formatAgentVersion shows versions whole and shortens commits', () => {
	assert.equal(formatAgentVersion('2.0.0'), '2.0.0');
	assert.equal(formatAgentVersion('2.1.0-beta.1'), '2.1.0-beta.1');
	assert.equal(formatAgentVersion('0123456789abcdef'), '01234567');
	assert.equal(formatAgentVersion(''), '—');
	assert.equal(formatAgentVersion(undefined), '—');
});
