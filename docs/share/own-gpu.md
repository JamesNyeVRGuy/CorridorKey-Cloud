# Use only your own GPU

You can keep your clips on your own hardware. They then cost no credits.

1. Set up a node on [Windows](windows.md) or [Docker](docker.md). Register it to the organization that owns your clips.
2. Keep it [**Private**](manage.md#private-or-shared).
3. Open **Settings** and turn off **Allow shared community nodes**. For a team organization you can also do this on its page under **Orgs**.

![The Processing settings with the Allow shared community nodes switch](../images/processing-settings.webp){ width="560" }

Your clips then run only on your own nodes. Jobs wait until one of them is online.

!!! warning "Your clips are still uploaded"
    The files go to the site and are stored there. If they must not leave your network, [run your own server](../host/index.md).
