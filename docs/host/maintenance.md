# Backup, updates and monitoring

## Backup

Back up three things:

1. The database. From the `deploy` folder:

    ```bash
    POSTGRES_PASSWORD=$(grep '^POSTGRES_PASSWORD=' .env | cut -d= -f2-) ./backup-db.sh
    ```

    The file goes to `deploy/backups/`. Backups older than 30 days are deleted.

2. The projects folder (`CK_PROJECTS_DIR`), which holds clips and results.
3. Your `.env` file. Keep it somewhere safe, because it holds your passwords and keys.

`restore-db.sh` restores a database backup. It replaces the application data, so read the script first.

## Updates

1. Read the [deployment guide](https://github.com/JamesNyeVRGuy/CorridorKey-Cloud/blob/main/deploy/DEPLOY.md) for breaking changes.
2. Make a backup.
3. To let running jobs finish, open **Admin** > **System** and enable **Maintenance mode**.
4. Run:

    ```bash
    git pull
    ./prod-up.sh
    ```

    Add `--with-tls` if you use it.
5. Disable maintenance mode and update your nodes.

## Monitoring

`./prod-up.sh --with-monitoring` adds Prometheus, Grafana and Loki. Before you use it:

- set `CK_METRICS_ENABLED=true` and `CK_API_INTERNAL_BIND=0.0.0.0` in `.env`
- set `GF_ADMIN_PASSWORD` in `.env`; it is required to start monitoring
- ports 3001, 9090 and 3100 bind to `127.0.0.1` by default

To open Grafana from another computer, run `ssh -L 3001:127.0.0.1:3001 user@server` and visit `http://127.0.0.1:3001`. On a trusted network you can instead set `MONITORING_BIND_ADDR` in `.env` to the server's address.

Grafana keeps its password in the `grafana-data` volume after its first start. To change it on an existing install, run `docker exec <grafana-container> grafana cli admin reset-admin-password <new-password>`.

See [monitoring setup](https://github.com/JamesNyeVRGuy/CorridorKey-Cloud/blob/main/deploy/DEPLOY.md#monitoring-setup).
