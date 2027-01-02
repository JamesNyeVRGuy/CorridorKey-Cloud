# Organizations

An organization is a shared space. Its members share clips, storage and GPU credits. Every account has a personal workspace. A team organization is an extra one.

Switch between them with the menu at the top of the sidebar.

## Create a team organization

Team organizations are for contributor accounts and above. A contributor can own 2, an org_admin 3. Ask an admin if you need one.

1. Open **Orgs**.
2. Under **New organization**, enter a name and create it.

## Manage members

Open the organization. Under **Members**, admins of the organization can:

1. Add a person by the email of their account, as **Member** or **Admin**. The person needs an account first.
2. Change a role.
3. Remove a member. They lose access at once, and the nodes they registered for the organization are removed.

To leave an organization yourself, open **Settings** > **Account**.

## Settings for an organization

| Setting | What it does |
|---|---|
| **Allow shared community nodes** | When off, only the organization's own nodes process its jobs. |
| **Webhooks** | Tell another service when a job finishes or fails. |
| **IP allowlist** | Only the listed network addresses can use the organization. Leave it empty to allow all. |

## Delete an organization

**Delete organization** stops its jobs and removes everyone's access at once. The owner can restore it from the **Orgs** page for 7 days. After that its clips are deleted.

## Credits in organizations

Credits that an organization earns with its nodes belong to that organization. Free credits belong to the owner's account and are shared by all organizations with the same owner, so more organizations do not give more free time.
