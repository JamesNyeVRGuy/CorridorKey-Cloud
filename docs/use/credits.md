# Credits and limits

Credits are GPU time. The numbers on this page are the ones for [corridorkey.cloud](https://corridorkey.cloud).

## Price

Keying costs a fixed **1.5 GPU-seconds per frame**, whichever GPU runs the job. Splitting a video into frames costs nothing.

- A failed job costs nothing.
- A cancelled job costs only the frames that were already keyed.
- Queued and running jobs count against your balance when you start a new one.

## Free credits

| When | Credits | Frames | At 24 fps |
|---|---|---|---|
| When you join, once | 2 hours | 4,800 | 3 min 20 s |
| Every month | 2 hours | 4,800 | 3 min 20 s |
| For every frame your GPU keys for others | 3 seconds | 2 | |

- Unused credits stay on your account.
- Sharing your GPU pays double: each frame it keys for someone else gives you two frames of your own.
- Your own clips on your own GPU are free. They cost no credits and earn none.
- Free credits belong to your account. All organizations that you own share them.
- Credits can only be used for keying. They have no cash value.

## Limits per account

**Settings** > **Account** shows your account type as **Tier**. A new account is a member. An admin can change it.

| Account type | Frames per job | Jobs at once | Video: longest side | Video: frame rate | Video: length |
|---|---|---|---|---|---|
| member | 1,000 | 3 | 1920 px | 30 fps | 60 s |
| contributor | 2,000 | 5 | 2160 px | 60 fps | 120 s |
| org_admin | 5,000 | 10 | 4096 px | 120 fps | 300 s |

- The frame limit grows with the number of frames your nodes have processed.
- The frame limit counts the frames you key. Use a [frame range](clip-page.md#frame-range) to key a long clip in parts.
- "Jobs at once" counts running and queued jobs.
- The video limits apply to video files, not to image sequences. A 2048 x 1080 video is wider than 1920 px, so a member account cannot upload it as a video.

## Storage

| Where | Space |
|---|---|
| Your personal workspace | 50 GB |
| Your team organizations, together | 200 GB |

The **Orgs** page shows how much you use. One upload can be up to 10 GB.

## How long clips are kept

By default the site deletes the **keyed results** after a number of days. Your uploaded source stays.

| Account type of the owner | Days |
|---|---|
| member | 30 |
| contributor, org_admin | 90 |

The days count from when you added the clip, and start again each time a keying of it succeeds. Keying a part of the clip counts too. A failed or cancelled job does not, and neither does opening or downloading. Moving or renaming a clip never makes its date earlier.

A clip that was added before the site started to keep these dates counts from when its **project** was created, or for a clip in a folder, from when the folder of the clip last changed. Key it again to start the days again.

The site does not clear a clip while a job for it is waiting or running. A job that has waited or run for 7 days no longer counts.

The clip page shows the date once there are results. Check it, and download what you need.
