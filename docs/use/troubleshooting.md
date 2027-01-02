# Troubleshooting and questions

## I cannot log in

- **Confirm your email** appears: open the link in the email, or choose **Resend confirmation email**.
- You forgot your password: choose **Forgot password?** on the login page.
- **This account has been suspended**: ask for help on [Discord](https://discord.gg/nzz5ecPwCM).

## My files are refused

- Image frames must be PNG, JPG or EXR. Convert TIFF, DPX and other formats first.
- A video can be too large, too fast or too long for your account. See [Limits per account](credits.md#limits-per-account). Trim or scale it, or upload an image sequence.
- You can run out of storage. Delete clips you no longer need.

## I cannot start a job

- **Frame limit**: key a [part of the clip](clip-page.md#frame-range).
- **Credit limit**: wait for the monthly credits, or [share a GPU](../share/requirements.md). If your own node is connected, the job can still run on it for free.
- Too many jobs: wait until one finishes.

## My job waits in the queue

- **Waiting for a node with at least ... GB VRAM**: no connected node has enough GPU memory. VRAM is the memory on the graphics card. 4K needs 6 GB.
- **Waiting for a node with your own GPU**: you are out of credits, so the job only runs on your own node. Keep it connected. Once you have credits again, cancel the job and start it again to use other GPUs.
- If **Allow shared community nodes** is off, at least one node of your organization must be online, not paused and within its schedule.

## The matte is not good enough

1. Try **Time awareness**: **Long** is steadier.
2. Add an [alpha hint](clip-page.md#alpha-hint).
3. For EXR plates, check **Input is linear**.
4. Test on a short [frame range](clip-page.md#frame-range) before you key the whole clip.

## My edges look bright or green

The alpha in **Processed** is straight. [Premultiply it](clip-page.md#which-pass-to-use) in your compositing program.

## Can one clip use several GPUs?

No. One GPU keys the whole clip. Several clips can run on several GPUs at the same time.

## Still stuck?

Ask on [Discord](https://discord.gg/nzz5ecPwCM) or [open an issue](https://github.com/JamesNyeVRGuy/CorridorKey-Cloud/issues).
