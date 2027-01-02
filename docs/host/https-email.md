# HTTPS and email

## HTTPS with the built-in proxy

1. Point your domain at the server and open ports 80 and 443.
2. In `.env`, set `CK_DOMAIN=keying.example.com` and `SITE_URL=https://keying.example.com`.
3. Start with:

    ```bash
    ./prod-up.sh --with-tls
    ```

Caddy gets a certificate from Let's Encrypt by itself.

## Your own reverse proxy

Set `CK_BIND_ADDR=127.0.0.1` and add the address of your proxy to `CK_EDGE_TRUSTED_PROXIES`. The [deployment guide](https://github.com/JamesNyeVRGuy/CorridorKey-Cloud/blob/main/deploy/DEPLOY.md#outer-reverse-proxies-in-front-of-caddy) explains how to find it. A CDN with an upload size limit needs a [separate host for files](https://github.com/JamesNyeVRGuy/CorridorKey-Cloud/blob/main/deploy/DEPLOY.md#split-host-file-transfers-cloudflare-bypass).

## Ports

Only the site should be reachable from outside: ports 80 and 443, or port 3000 without HTTPS. Supabase ports 54321 to 54324 bind to `127.0.0.1` by default. `create-admin.sh` reaches GoTrue at `127.0.0.1:54324` on the server. To use Studio from another computer, open an SSH tunnel, for example `ssh -L 54323:127.0.0.1:54323 user@server`, then visit `http://127.0.0.1:54323`. Set `SUPABASE_BIND_ADDR` in `.env` only when these ports should be reachable on a trusted network.

## Email

The server sends confirmation, password reset and alert emails through your SMTP server.

| Variable | Description |
|---|---|
| `SMTP_HOST`, `SMTP_PORT` | Mail server. The port is 587 by default. |
| `SMTP_USER`, `SMTP_PASS` | Login, if the server needs one |
| `SMTP_ADMIN_EMAIL` | Sender address |
| `SMTP_SENDER_NAME` | Sender name |
| `CK_REQUIRE_EMAIL_CONFIRMATION` | `true` by default in production |

With confirmation on, the API does not start without `SMTP_HOST` and `SMTP_ADMIN_EMAIL`. On a private server without mail, set `CK_REQUIRE_EMAIL_CONFIRMATION=false`.
