import assert from 'node:assert/strict';
import test from 'node:test';
import { canShowOrgsNav, hasTeamOrg } from '../lib/orgAccess.ts';

test('tiers that manage orgs always see Orgs nav even before orgs load', () => {
	assert.equal(canShowOrgsNav('contributor', []), true);
	assert.equal(canShowOrgsNav('org_admin', []), true);
	assert.equal(canShowOrgsNav('platform_admin', []), true);
});

test('members and pending users do not see Orgs nav before orgs load or with only a personal org', () => {
	assert.equal(canShowOrgsNav('member', []), false);
	assert.equal(canShowOrgsNav('pending', []), false);
	assert.equal(canShowOrgsNav(undefined, []), false);
	assert.equal(canShowOrgsNav(null, []), false);
	assert.equal(canShowOrgsNav('member', [{ personal: true }]), false);
	assert.equal(canShowOrgsNav('pending', [{ personal: true }]), false);
});

test('members invited to any non-personal org see Orgs nav', () => {
	assert.equal(canShowOrgsNav('member', [{ personal: true }, { personal: false }]), true);
	assert.equal(canShowOrgsNav('member', [{ personal: false }]), true);
	assert.equal(canShowOrgsNav('pending', [{ personal: false }]), true);
});

test('accounts with only deleted orgs to restore still see Orgs nav', () => {
	assert.equal(canShowOrgsNav('member', [{ personal: true }], [{ org_id: 'del-1' }]), true);
	assert.equal(canShowOrgsNav('pending', [], [{ org_id: 'del-1' }]), true);
	assert.equal(canShowOrgsNav('member', [{ personal: true }], []), false);
});

test('a personal org alone does not count as a team', () => {
	assert.equal(hasTeamOrg([]), false);
	assert.equal(hasTeamOrg([{ personal: true }]), false);
	assert.equal(hasTeamOrg([{ personal: true }, { personal: false }]), true);
});
