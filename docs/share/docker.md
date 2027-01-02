# Docker on Linux

## Prepare Linux

=== "NVIDIA"

    Install the NVIDIA driver, Docker with Compose v2 and the NVIDIA Container Toolkit. The **Run** step of the **Add a node** page has the commands for Ubuntu, Debian, Arch and Fedora.

    Check that Docker sees your GPU:

    ```bash
    docker run --rm --gpus all nvidia/cuda:12.6.0-base-ubuntu22.04 nvidia-smi
    ```

=== "AMD"

    Install the ROCm drivers on the host, and add your user to the `video` and `render` groups. Log out and back in. The **Run** step of the **Add a node** page has the commands.

    Check that Docker sees your GPU:

    ```bash
    docker run --rm --device=/dev/kfd --device=/dev/dri --group-add video rocm/dev-ubuntu-22.04 rocminfo
    ```

## Start a node

1. Log in and open **Nodes**, then choose **Add node**.
2. Choose **NVIDIA** or **AMD**, then **Next: Generate token**.
3. Enter a **Node label** and choose **Generate token**.
4. Copy the Docker Compose file. It already contains your token, so keep it private.
5. Save it as `docker-compose.yml` in an empty folder.
6. Run `docker compose up -d` in that folder.

The node downloads the model files on first start and appears on the **Nodes** page.

## Updates

The file from the site also starts Watchtower, a tool that checks for a new node image every hour and restarts the node with it. It needs access to the Docker socket, which gives it control over Docker on your computer. If you prefer to update by hand, remove the `watchtower` service and run:

```bash
docker compose pull
docker compose up -d
```

## Stop

Run `docker compose down`.

## Settings

| Variable | Default | Description |
|---|---|---|
| `CK_MAIN_URL` | set by the site | Server address |
| `CK_AUTH_TOKEN` | set by the site | Token of this node |
| `CK_NODE_NAME` | your node label | Name shown on the site |
| `CK_NODE_GPUS` | `auto` | GPUs to use: `auto`, `0` or `0,1` |
| `CK_NODE_PREWARM` | `true` | Load the model at startup |
