import type { Side } from './tourPlacement';

export interface TourStep {
	id: string;
	/** CSS selector for the target (data-tour attributes survive CSS-module hashing). */
	selector: string;
	title: string;
	text: string;
	side: Side;
	/** Where the step belongs; steps without a page introduce the navigation. */
	page?: (path: string) => boolean;
}

const is = (path: string) => (p: string) => p === path;
const clip = (p: string) => p.startsWith('/clips/');
const nav = (href: string) => `#app-nav [class*="nav-links"] a[href="${href}"]`;

/**
 * Each step is shown once. Only steps whose target is on the page take part, so
 * optional targets (such as a download button) are introduced when they first exist.
 */
export const TOUR_STEPS: TourStep[] = [
	{ id: 'clips-upload', selector: '[data-tour~="clips-upload"]', side: 'bottom', page: is('/clips'), title: 'Start with a clip', text: 'Upload green screen footage here, or drop files anywhere on this page. Videos, image sequences and ZIP files all work.' },
	{ id: 'nav-menu', selector: '[data-tour~="nav-menu"]', side: 'bottom', title: 'Find your way around', text: 'Your clips, jobs, GPU nodes and settings are all in this menu.' },
	{ id: 'nav-clips', selector: nav('/clips'), side: 'right', title: 'Clips', text: 'Everything you upload is kept here, grouped into projects.' },
	{ id: 'nav-jobs', selector: nav('/jobs'), side: 'right', title: 'Jobs', text: 'Follow what is running, waiting and finished.' },
	{ id: 'nav-nodes', selector: nav('/nodes'), side: 'right', title: 'Nodes', text: 'See the GPUs that do the work, or add your own.' },
	{ id: 'nav-settings', selector: nav('/settings'), side: 'right', title: 'Settings', text: 'Choose the defaults for new jobs. You can replay this tour from there too.' },

	{ id: 'clip-viewer', selector: '[data-tour~="clip-viewer"]', side: 'right', page: clip, title: 'Look through your clip', text: 'Scrub the timeline, and switch between the input and the keyed results once they exist.' },
	{ id: 'clip-inference-form', selector: '[data-tour~="clip-inference-form"]', side: 'left', page: clip, title: 'Adjust the key', text: 'The defaults suit most footage. Come back here if an edge or some green spill needs work.' },
	{ id: 'clip-output-config', selector: '[data-tour~="clip-output-config"]', side: 'left', page: clip, title: 'Pick your outputs', text: 'Processed is ready to drop into Nuke or After Effects. Foreground and matte are there if you want to composite by hand.' },
	{ id: 'clip-pipeline', selector: '[data-tour~="clip-pipeline"]', side: 'left', page: clip, title: 'Key it', text: 'One click does the rest. You can leave the page while it runs.' },
	{ id: 'clip-download', selector: '[data-tour~="clip-download"]', side: 'left', page: clip, title: 'More actions', text: 'Download single passes, or run a step again, from this menu.' },

	{ id: 'jobs-sections', selector: '[data-tour~="jobs-sections"]', side: 'bottom', page: is('/jobs'), title: 'Your jobs', text: 'Running, queued and finished jobs each have a tab below.' },
	{ id: 'jobs-running', selector: '[data-tour~="jobs-running"]', side: 'bottom', page: is('/jobs'), title: 'Progress', text: 'Progress updates as frames finish. Select a job to see its details, or why it failed.' },

	{ id: 'nodes-overview', selector: '[data-tour~="nodes-overview"]', side: 'bottom', page: is('/nodes'), title: 'The render farm', text: 'Every connected GPU, with its status and what it is working on.' },
	{ id: 'nodes-token', selector: '[data-tour~="nodes-token"]', side: 'bottom', page: is('/nodes'), title: 'Add your GPU', text: 'The setup guide takes a few minutes, and keying for others earns you credits.' },
	{ id: 'nodes-local-gpu', selector: '[data-tour~="nodes-local-gpu"]', side: 'bottom', page: is('/nodes'), title: 'This server\'s GPU', text: 'Turn it off to reserve it, or add a delay so other nodes get jobs first.' },
	{ id: 'nodes-reputation', selector: '[data-tour~="nodes-reputation"]', side: 'bottom', page: is('/nodes'), title: 'Reputation', text: 'Nodes that finish jobs quickly and stay online score higher. Select a score to see why.' },
	{ id: 'nodes-tokens', selector: '[data-tour~="nodes-tokens"]', side: 'top', page: is('/nodes/setup'), title: 'Node tokens', text: 'Each node signs in with its own token. Re-roll or revoke yours under My nodes.' },

	{ id: 'settings-outputs', selector: '[data-tour~="settings-outputs"]', side: 'left', page: is('/settings'), title: 'Default settings', text: 'New jobs start with these. You can still change them on each clip.' },
];

/** Steps for a page that have not been seen and whose target is available. */
export function pendingSteps(path: string, seen: ReadonlySet<string>, available: (selector: string) => boolean): TourStep[] {
	// The phone menu step replaces the sidebar steps, so either one counts for both.
	const knowsNav = seen.has('nav-clips');
	return TOUR_STEPS.filter((s) => !seen.has(s.id) && !(s.id === 'nav-menu' && knowsNav) && (!s.page || s.page(path)) && available(s.selector));
}
