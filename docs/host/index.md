# Host your own

You can run the whole platform on your own server, for a studio or a home network. Your clips then stay on your own machines.

These pages are short. The [deployment guide](https://github.com/JamesNyeVRGuy/CorridorKey-Cloud/blob/main/deploy/DEPLOY.md) has the details.

## What runs

- the web site and the API server
- a Postgres database and a sign-in service, from Supabase
- Redis, which holds the job queue
- Caddy, which serves the pages and can set up HTTPS
- GPUs: on the server, on nodes, or both

## Requirements

- A Linux server with Docker and Compose.
- An NVIDIA GPU with the NVIDIA Container Toolkit. The server asks for one by default. Without a GPU on the server, start it with `./prod-up.sh --no-gpu` (this adds `docker-compose.no-gpu.yml`) and [add nodes](nodes.md).
- Disk space for clips, results and model files.
- For a public server: a domain name and an SMTP server (a server that sends email).

## License

The license does not let you sell CorridorKey or offer it as a paid service. Read [About](../about.md#license) before you host it for others.

## Pages

1. [Quick start](quick-start.md)
2. [Settings](settings.md)
3. [HTTPS and email](https-email.md)
4. [Adding nodes](nodes.md)
5. [Backup, updates and monitoring](maintenance.md)
