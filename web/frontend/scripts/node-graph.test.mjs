import assert from 'node:assert/strict';
import test from 'node:test';
import {
	DEFAULT_GRAPH_STYLE,
	GRAPH_STYLES,
	RING_BASE_RADIUS,
	RING_SPACING,
	buildGraphAriaLabel,
	computeOrbitLayouts,
	getBlockSlabCount,
	getGraphStyleConfig,
	getHexNodeRadius,
	getNetworkNodeRadius,
	getNodeGpuCount,
	getNodePositionAtTime,
	getNodeRadiusForStyle,
	getNodeSphereRadius,
	getNodeStatus,
	getNodeVramSummary,
	getPhaseAnimationState,
	hashNodeId,
	isLocalGpuNode,
	normalizeJobPhase,
	parseGraphStyle,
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

test('resolveNodePhase matches by node_id or display name and ignores local', () => {
	const node = makeNode({ node_id: 'n-abc', name: 'Workstation-1', status: 'busy' });
	assert.deepEqual(
		resolveNodePhase(node, [{ claimed_by: 'Workstation-1', phase: 'downloading', phase_current: 20, phase_total: 100 }]),
		{ phase: 'downloading', current: 20, total: 100 },
	);
	assert.deepEqual(
		resolveNodePhase(node, [{ claimed_by: 'n-abc', phase: 'first_pass', phase_current: 3, phase_total: 10 }]),
		{ phase: 'processing', current: 3, total: 10 },
	);
	assert.deepEqual(
		resolveNodePhase(node, [{ claimed_by: 'n-abc', phase: '' }]),
		{ phase: 'processing', current: 0, total: 0 },
	);
	assert.deepEqual(
		resolveNodePhase(makeNode({ node_id: 'local', name: 'local', status: 'busy', phase: 'uploading' }), [
			{ claimed_by: 'local', phase: 'uploading', phase_current: 1, phase_total: 2 },
		]),
		{ phase: null, current: 0, total: 0 },
	);
	// Falls back to public node.phase from /api/farm when job isn't in viewer's runningJobs
	assert.deepEqual(resolveNodePhase(makeNode({ status: 'busy', phase: 'uploading' }), []), {
		phase: 'uploading',
		current: 0,
		total: 0,
	});
	// Falls back to GPU slot phase
	assert.deepEqual(
		resolveNodePhase(
			makeNode({
				status: 'busy',
				phase: null,
				gpus: [{ index: 0, name: 'RTX 4090', vram_total_gb: 24, vram_free_gb: 12, phase: 'downloading' }],
			}),
			[],
		),
		{ phase: 'downloading', current: 0, total: 0 },
	);
});

test('getNodeGpuCount, getNodeVramSummary, and getNodeSphereRadius', () => {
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
	assert.ok(getNodeSphereRadius(2) > getNodeSphereRadius(1));
	assert.equal(getNodeSphereRadius(16), getNodeSphereRadius(5));

	const legacy = makeNode({ gpus: [], gpu_name: 'L40', vram_total_gb: 40, vram_free_gb: 10 });
	assert.equal(getNodeGpuCount(legacy), 1);
	assert.deepEqual(getNodeVramSummary(legacy), {
		usedGb: 30,
		totalGb: 40,
		freeGb: 10,
		usedPct: 75,
	});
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

	const r0 = getNodePositionAtTime(layout, 0, true);
	const r1 = getNodePositionAtTime(layout, 12.5, true);
	assert.deepEqual(r0, r1);

	const m0 = getNodePositionAtTime(layout, 0, false);
	const m1 = getNodePositionAtTime(layout, 4.0, false);
	assert.notDeepEqual(m0, m1);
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

test('parseGraphStyle accepts known styles case-insensitively and falls back to orbit', () => {
	assert.equal(DEFAULT_GRAPH_STYLE, 'orbit');
	for (const style of GRAPH_STYLES) {
		assert.equal(parseGraphStyle(style), style);
		assert.equal(parseGraphStyle(` ${style.toUpperCase()} `), style);
	}
	assert.equal(parseGraphStyle(''), 'orbit');
	assert.equal(parseGraphStyle(null), 'orbit');
	assert.equal(parseGraphStyle(undefined), 'orbit');
	assert.equal(parseGraphStyle('planets'), 'orbit');
});

test('style-specific sizing scales network by GPU count, hex by VRAM, and blocks by clamped slabs', () => {
	const net1 = getNetworkNodeRadius(1);
	const net4 = getNetworkNodeRadius(4);
	assert.ok(net4 > net1 * 2);
	assert.equal(getNetworkNodeRadius(8), net4);

	const hexSmall = getHexNodeRadius(4);
	const hexMin = getHexNodeRadius(8);
	const hexMid = getHexNodeRadius(48);
	const hex96 = getHexNodeRadius(96);
	const hexHuge = getHexNodeRadius(192);
	assert.equal(hexSmall, hexMin);
	assert.ok(hexMid > hexMin);
	assert.ok(hex96 > hexMid);
	assert.equal(hexHuge, hex96);

	assert.equal(getBlockSlabCount(0), 1);
	assert.equal(getBlockSlabCount(1), 1);
	assert.equal(getBlockSlabCount(3), 3);
	assert.equal(getBlockSlabCount(4), 4);
	assert.equal(getBlockSlabCount(9), 4);

	assert.equal(getNodeRadiusForStyle('orbit', 2, 48), getNodeSphereRadius(2));
	assert.equal(getNodeRadiusForStyle('network', 3, 24), getNetworkNodeRadius(3));
	assert.equal(getNodeRadiusForStyle('hex', 1, 96), getHexNodeRadius(96));
	assert.equal(getNodeRadiusForStyle('wire', 4, 24), getNetworkNodeRadius(4));
	assert.equal(getNodeRadiusForStyle('blocks', 2, 48), getNodeSphereRadius(2));

	const smallVram = makeNode({
		node_id: 'small',
		gpus: [{ index: 0, name: 'RTX 3070', vram_total_gb: 8, vram_free_gb: 6 }],
	});
	const bigVram = makeNode({
		node_id: 'big',
		gpus: [
			{ index: 0, name: 'A6000', vram_total_gb: 48, vram_free_gb: 24 },
			{ index: 1, name: 'A6000', vram_total_gb: 48, vram_free_gb: 24 },
		],
	});
	const hexLayouts = computeOrbitLayouts([smallVram, bigVram], 'hex');
	assert.ok((hexLayouts.get('big')?.radius ?? 0) > (hexLayouts.get('small')?.radius ?? 0) * 2);
});

test('getGraphStyleConfig distinguishes orbit from graph styles', () => {
	const orbitCfg = getGraphStyleConfig('orbit');
	assert.equal(orbitCfg.showStarfield, true);
	assert.equal(orbitCfg.showOrbitRings, true);
	assert.equal(orbitCfg.showIdleEdges, false);
	assert.equal(orbitCfg.showNodeLabels, false);

	const netCfg = getGraphStyleConfig('network');
	assert.equal(netCfg.showStarfield, false);
	assert.equal(netCfg.showOrbitRings, false);
	assert.equal(netCfg.showIdleEdges, true);
	assert.equal(netCfg.showNodeLabels, true);
	assert.equal(netCfg.billboarded, true);
	assert.ok(netCfg.idleEdgeOpacity >= 0.15 && netCfg.idleEdgeOpacity <= 0.22);

	const wireCfg = getGraphStyleConfig('wire');
	assert.equal(wireCfg.showStarfield, false);
	assert.equal(wireCfg.showIdleEdges, true);
	assert.equal(wireCfg.showNodeLabels, true);
	assert.equal(wireCfg.billboarded, false);
});
