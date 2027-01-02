# Manage your nodes

Open **Nodes** and choose **List**. **My nodes** shows your nodes and their tokens. Choose **Details** on a node to see the buttons below.

![One node in the list, with its status and the Pause, Schedule, Accepted types and Shared buttons](../images/my-node.webp)

## Private or shared

The button under **Manage** shows **Private** or **Shared**. Click it to change.

| Setting | Who the node works for |
|---|---|
| **Private** | Only your organization. This is the default. |
| **Shared** | Everyone who allows shared nodes. This earns credits. |

## Pause

**Pause** stops the node from taking new jobs. **Resume** starts it again.

## Schedule

A schedule sets the hours in which the node takes jobs, for example only at night.

1. Choose **Schedule**.
2. Tick **Enabled** and set the start and end time. A range such as 20:00 to 08:00 runs over midnight.
3. Choose **Save**.

The times are in the server's time zone. The page shows it, with the current server time, next to the fields.

## Remove a node

**Remove node** disconnects it. It does not come back until the node program is restarted and registers again. The token stays valid, so revoke it if the machine is no longer yours.

## Tokens

- A token works until you revoke or re-roll it, even if you delete the container.
- **Re-roll token** stops the old token and shows a new one. Put the new one on the node and restart it. Wait until the node is idle.
- **Revoke** stops the token at once.
- Use one token for one machine.

Organization tokens are on the **Add a node** page for admins of the organization.

## Address alerts

When a token is used from a network address that the site has not seen for it, you get an alert on the site and an email. The node keeps working.

- If that was you, for example after your internet address changed, choose **This was me** (or **These were all me**).
- If it was not you, choose **Re-roll token** or **Revoke**.

## Updates

**Outdated** means that a newer version is available. The node keeps working, unless it is too old for the site's current model. Then it gets no jobs until you update it. See [Windows](windows.md#updates) or [Docker](docker.md#updates).
