# Share your GPU

A node is a small program that connects your GPU to the site. While it is connected, it can key clips for other people and earn you [credits](../use/credits.md).

!!! note "New nodes are private"
    A new node only works for your own organization. To key clips for other people and earn credits, [set it to Shared](manage.md#private-or-shared).

## Hardware

| GPU | Windows app | Docker on Linux |
|---|---|---|
| NVIDIA RTX 20 series or newer, 4 GB or more | yes | yes |
| AMD RX 7800 XT or better | yes | yes, with ROCm |

4K jobs only go to GPUs with 6 GB or more.

## Software and network

- Your computer must be able to reach the site over HTTPS. You do not open any ports.
- You need free disk space for the model files, which the node downloads.
- Linux: Docker with Compose v2, plus the [NVIDIA Container Toolkit or ROCm](docker.md#prepare-linux).
- Windows: the installer. No other software.

## Next step

- [Windows](windows.md)
- [Docker on Linux](docker.md)
