import { createJobAnnouncer } from '@/lib/jobAnnouncer';
import { useJobs } from '@/lib/stores/jobs';
import { toast } from '@/lib/stores/toasts';

const announcer = createJobAnnouncer(toast);

// Whatever updates the store (socket event, resync or poll) passes through here.
useJobs.subscribe((s) => {
	if (!s.loaded) return;
	announcer.observe([...s.runningJobs, ...s.queuedJobs, ...s.jobHistory]);
});

export const announceJobFinish = announcer.announce;
