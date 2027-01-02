# Windows

![The first step of the Add a node page, where you choose NVIDIA or AMD and download the installer](../images/add-node.webp)

## Install

1. Log in and open **Nodes**, then choose **Add node**.
2. Choose **NVIDIA** or **AMD** and download the installer. A portable ZIP is also there.
3. Choose **Next: Generate token**. A token is the password of one node.
4. Enter a **Node label**, for example the name of your GPU. If you belong to a team, choose the organization.
5. Choose **Generate token** and copy it. It is shown only once.
6. Run the installer. You can tick **Start CorridorKey Node when Windows starts**.
7. In **CorridorKey Node Setup**, keep the server URL `https://corridorkey.cloud`, paste the token and choose a node name.

The node downloads what it needs on first start and then appears on the **Nodes** page.

## While it runs

The node has an icon in the notification area. Its menu has **Pause** or **Resume**, **Open Dashboard**, **Settings** and **Quit**. The settings window shows the status, the GPU and the current job.

## Updates

The app looks for new versions by itself and downloads them. When one is ready, choose **Update & Restart** in the icon menu.

## Uninstall

Remove it from Windows as you would any app. Your settings file, which holds the token, is kept for a reinstall. To stop using the token for good, [revoke it](manage.md#tokens).
