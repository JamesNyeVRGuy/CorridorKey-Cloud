# Adding nodes

Nodes work as on the public site, but connect to your server.

1. Make sure `SITE_URL` is an address that the node computers can reach. Not `localhost`.
2. Log in to your site and open **Nodes** > **Add node**.
3. Create a token for each machine.
4. Follow [Windows](../share/windows.md) or [Docker](../share/docker.md). In the Windows app, enter your own server URL.

The Compose file that your site shows already points at your server.

- With sign-in on, every node needs its own token. A shared secret is not accepted.
- Nodes download the model files from Hugging Face, or from your server if they cannot reach it.
- A new node is **Private**. Set it to **Shared** to let it work for other organizations.
- `CK_MIN_NODE_VRAM_GB` sets the smallest GPU that may register. The default is 4. It is not in the production Compose list, see [Settings](settings.md).

A node on a shared network drive can skip file transfers with `CK_SHARED_STORAGE`. [`docker-compose.node.yml`](https://github.com/JamesNyeVRGuy/CorridorKey-Cloud/blob/main/deploy/docker-compose.node.yml) is an example.
