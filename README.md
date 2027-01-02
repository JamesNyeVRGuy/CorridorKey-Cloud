<div align="center">

# CorridorKey Cloud

**Free AI green screen keying, powered by GPUs the community shares.**

[**corridorkey.cloud**](https://corridorkey.cloud) · [Free credits](#free-credits) · [Share your GPU](#share-your-gpu) · [Self-host](#self-host) · [Discord](https://discord.gg/nzz5ecPwCM)

![Status](https://corridorkey.cloud/api/status/badge)

<img src="docs/images/clip-page.webp" alt="A green screen clip in CorridorKey Cloud, with the original on the left and the keyed result on the right" width="100%">

</div>

CorridorKey Cloud runs [CorridorKey](https://github.com/nikopueringer/CorridorKey2.0) in your browser. Upload a green screen shot, and a GPU in the community network keys it and returns EXR files that are ready for compositing. You don't need a GPU or an installation.

CorridorKey is the open keying model by Niko Pueringer and [Corridor Crew](https://www.youtube.com/@CorridorCrew). It started with the [original CorridorKey](https://github.com/nikopueringer/CorridorKey), and version 2.0 was designed and trained by Zachary Harris together with Corridor Digital. They give the model away for free. This project adds a shared GPU network, so artists can use it without paying each other for computing time.

[corridorkey.cloud](https://corridorkey.cloud) is the public site that runs this code. You can also [host your own](#self-host). This is a community project, not an official Corridor Digital product.

> [!NOTE]
> GitHub shows this repository as a fork of the original CorridorKey, because it started there. The model it runs today comes from **[CorridorKey 2.0](https://github.com/nikopueringer/CorridorKey2.0)**, which is the upstream project for the keying code.

## Now on CorridorKey 2.0

Every node now runs CorridorKey 2.0. Compared with the first version, it:

- is faster and needs fewer resources: 4 GB of GPU memory for shots up to 1440p, 6 GB for 4K
- looks at neighbouring frames, for steadier mattes
- needs no alpha hint; you can still upload one to guide the result

## How it works

1. **Upload** a video (MP4, MOV, MKV, MXF and more) or an image sequence (EXR, PNG, JPG).
2. **Key** it. The next available GPU in the network takes the job.
3. **Compare** the original and the result in the browser.
4. **Download** the passes you need:

| Pass | Contents |
|---|---|
| **Processed** | Keyed foreground with alpha, spill removed |
| **Foreground** | Foreground color without the green screen |
| **Matte** | Alpha channel |
| **Comp** | Preview over a checkerboard |

Each pass can be saved as EXR or PNG. Color in EXR files is scene-linear, and **Processed** has straight (unpremultiplied) alpha, so premultiply it in your compositor if needed.

## Free credits

Credits are measured in GPU time. Keying costs a fixed **1.5 GPU-seconds per frame**, whichever GPU runs the job.

| On corridorkey.cloud | Credits | Frames | At 24 fps |
|---|---|---|---|
| When you join, once | 2 hours | 4,800 | 3 min 20 s |
| Every month | 2 hours | 4,800 | 3 min 20 s |
| For every frame your GPU keys for others | 3 seconds | 2 | – |

- **Unused credits stay** on your account.
- **Sharing your GPU pays double:** each frame it keys for someone else gives you two frames of your own.
- **Your own clips on your own GPU are free.** They cost no credits and earn none.
- **Limits:** a new account can key clips of up to 1,000 frames. The limit grows with the frames your GPU has processed.

Credits can only be used for keying. They have no cash value. We plan to review the free amount, and hope to raise it, as we see how usage balances out.

## Share your GPU

A node is a small program that connects your GPU to the network. While it is connected, it keys clips for other people and earns you credits.

| GPU | Windows app | Docker on Linux |
|---|---|---|
| NVIDIA RTX 20 series or newer, 4 GB or more | ✓ | ✓ |
| AMD RX 7800 XT or better | ✓ | ✓ (ROCm) |

4K jobs only go to GPUs with 6 GB or more.

1. [Sign in](https://corridorkey.cloud) and open **Nodes**.
2. Follow the setup guide. It creates a token and gives you the Windows installer or a ready-made Docker Compose file.
3. Start the node. It downloads the model and appears on the Nodes page.
4. Open its details and change **Private** to **Shared**. A new node is private and only works for you; a shared one earns credits.

You stay in control: pause the node, set the hours it works, or make it private at any time.

### Use only your own GPU

Want your clips to stay on your own hardware? Set your node to **Private** and turn off **Allow shared community nodes** in Settings. Your clips then run only on your own nodes, for free. They are still uploaded to the site; if they must not leave your network, [self-host](#self-host).

### What a node can see

A node that keys your clip receives its frames. It gets a job number instead of your clip and file names. If that is not acceptable for a project, use only your own GPU.

<details>
<summary>Node settings for Docker</summary>

| Variable | Default | Description |
|---|---|---|
| `CK_MAIN_URL` | `http://localhost:3000` | Server address |
| `CK_AUTH_TOKEN` | | Token from the Nodes page |
| `CK_NODE_NAME` | hostname | Name shown on the site |
| `CK_NODE_GPUS` | `auto` | GPUs to use: `auto`, `0` or `0,1` |
| `CK_NODE_PREWARM` | `true` | Load the model at startup |
| `CK_SHARED_STORAGE` | | Path to storage shared with your own server, to skip file transfers |

Images: `ghcr.io/jamesnyevrguy/corridorkey-node:nvidia` and `:amd`. Compose files are in [`deploy/`](deploy/).

</details>

## Self-host

You can run the whole platform on your own server, for a studio or a home network. You need Docker with Compose, and at least one GPU on the server or on a node.

```bash
git clone https://github.com/JamesNyeVRGuy/CorridorKey-Cloud.git
cd CorridorKey-Cloud/deploy
cp .env.example .env
sh scripts/generate-keys.sh --update-env   # creates the passwords and keys
# Edit .env: set CK_AUTH_ENABLED=true, SITE_URL and the email settings
./prod-up.sh
./create-admin.sh admin@example.com 'a-long-password'
```

The site is then on port 3000. `prod-up.sh` runs `docker-compose.supabase.yml` and `docker-compose.web.yml`. Read the [deployment guide](deploy/DEPLOY.md) first: it covers the settings, email, HTTPS, backups, monitoring and updates. On a server that the internet can reach, block ports 54321 to 54324 in your firewall: they belong to the database and its tools.

## What's next

**Split long clips across several GPUs.** With CorridorKey 1.0, a clip could be split into parts that several GPUs keyed at the same time, because every frame was keyed on its own. CorridorKey 2.0 works on overlapping groups of frames, called [Hann windows](https://github.com/nikopueringer/CorridorKey2.0#hann-windows), and passes information along from one window to the next. That makes results steadier, but a clip that is simply cut into parts can show a visible change where the parts meet. For now, one GPU keys the whole clip.

We want to find a reliable way to split the work again, so that large jobs can use the whole network. If you have ideas, [open an issue](https://github.com/JamesNyeVRGuy/CorridorKey-Cloud/issues) or join us on [Discord](https://discord.gg/nzz5ecPwCM).

## Development

```bash
git clone https://github.com/JamesNyeVRGuy/CorridorKey-Cloud.git
cd CorridorKey-Cloud/develop
./scripts/bootstrap.sh   # creates .env, builds and starts everything with hot reload
```

Then open <http://localhost:5173>. See [`develop/README.md`](develop/README.md) for the options. To test the full stack with sign-in, use `deploy/docker-compose.dev.yml`.

| Directory | Contents |
|---|---|
| `web/frontend/` | Website (Next.js) |
| `web/api/` | API server (FastAPI): accounts, credits, job queue, nodes |
| `web/node/` | Node program for Windows and Docker |
| `backend/` | Clips, jobs, frame files, and the connection to the model |
| `corridorkey/` | CorridorKey 2.0 model code, from [upstream](https://github.com/nikopueringer/CorridorKey2.0) |
| `deploy/`, `develop/` | Production and development setups |

Contributions are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) explains the setup, tests and code style.

## Credits

- **CorridorKey** by [Niko Pueringer](https://github.com/nikopueringer) and [Corridor Digital](https://www.youtube.com/@CorridorCrew). Version 2.0 was designed and trained by Zachary Harris. If you'd rather key inside your editing software, they also sell an [official plugin](https://corridorkey.com).
- **CorridorKey Cloud** by [James Nye](https://github.com/JamesNyeVRGuy) and [DCRepublic](https://github.com/DCRepublic).
- CorridorKey 2.0 builds on [C-RADIO](https://github.com/NVlabs/RADIO), [MoGe](https://github.com/microsoft/MoGe) and [RVM](https://github.com/google-deepmind/representations4d).

## License

What you make with CorridorKey is yours, including for commercial work. The code and model use a variation of [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) with extra terms. In short:

- You may not sell CorridorKey or offer it as a paid service.
- Versions you release must stay free, keep the same license and keep the CorridorKey name.
- Organizations with more than US $20 million in yearly revenue need a seat of the [official plugin](https://corridorkey.com) for each person who uses CorridorKey 2.0.

The full terms are in [LICENSE](LICENSE), and in [corridorkey/LICENSE](corridorkey/LICENSE) for the CorridorKey 2.0 model.
