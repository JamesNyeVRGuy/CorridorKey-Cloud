# Settings

Settings are environment variables. Most go in `deploy/.env`. [`.env.example`](https://github.com/JamesNyeVRGuy/CorridorKey-Cloud/blob/main/deploy/.env.example) describes them.

!!! warning "Not every variable is passed on"
    The production server only gets the variables listed under `environment:` for `corridorkey-api` in `deploy/docker-compose.web.yml`. The ones marked * below are not in that list. To change one, add a line such as `- CK_STARTER_CREDITS=${CK_STARTER_CREDITS:-7200}` there, and set the value in `.env`.

Run `./prod-up.sh` again after a change.

## Basics

| Variable | Default | Description |
|---|---|---|
| `SITE_URL` | `http://localhost:3000` | Public address, used in email links |
| `CK_PORT` | `3000` | Port of the site |
| `CK_AUTH_ENABLED` | `false` | Require sign-in |
| `CK_PROJECTS_DIR` | `./Projects` | Where clips and results are stored |
| `CK_MAX_UPLOAD_MB` | `10240` | Largest upload |
| `CK_SCHEDULE_TIMEZONE` | `UTC` | Time zone of node schedules |

## Credits

The free credits of corridorkey.cloud are only defaults. You decide what your users get.

| Variable | Default | Description |
|---|---|---|
| `CK_STARTER_CREDITS` * | `7200` | GPU-seconds for a new account, once. `0` turns it off. |
| `CK_MONTHLY_CREDITS` * | `7200` | GPU-seconds per account each month. `0` turns it off. |
| `CK_CREDIT_RATIO` * | `2.0` | How much a user can spend for each second their node earns. `0` turns off all credit limits. |
| `CK_CREDIT_GRACE` * | `3600` | GPU-seconds an account can use before limits apply |
| `CK_CREDIT_SECONDS_PER_FRAME_INFERENCE` * | `1.5` | Price of one frame |

## Storage and retention

| Variable | Default | Description |
|---|---|---|
| `CK_QUOTA_PERSONAL_GB` * | `50` | Space per personal workspace |
| `CK_QUOTA_TEAM_GB` * | `200` | Space for all team organizations of one owner |
| `CK_ORG_DELETE_GRACE_DAYS` * | `7` | Days a deleted organization can be restored |

Set how long clips are kept on the site, under **Admin** > **Storage**. You can turn it off, delete only the results or the whole clip, and set the days per account type.

## Admin pages

A platform admin has **Admin** in the sidebar, with **Overview**, **Users**, **System**, **Storage** and **Audit log**. Account types are changed under **Users**.
