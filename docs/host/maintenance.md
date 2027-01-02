# Backup, updates and monitoring

## Backup

Back up three things:

1. The database. From the `deploy` folder:

    ```bash
    ./backup-db.sh
    ```

    The file goes to `deploy/backups/`. Backups older than 30 days are deleted.

2. The projects folder (`CK_PROJECTS_DIR`), which holds clips and results.
3. Your `.env` file. Keep it somewhere safe, because it holds your passwords and keys.

The scripts read the database password from `.env`. `backup.sh` writes the same backup format in `/var/backups/corridorkey` unless you set `CK_BACKUP_DIR`, and keeps 7 days.

To restore a backup from `backup-db.sh` or `backup.sh`, stop the API first:

```bash
docker stop deploy-corridorkey-api-1
./restore-db.sh backups/ck_backup_20260318_030000.sql.gz
docker start deploy-corridorkey-api-1
```

It replaces the application data and all user accounts, and asks before it does. If it fails, the database stays as it was. On a new server, start the whole stack once before you restore. Older full backups written by an earlier `backup.sh` are refused without changing anything: make a new backup, or restore the old file by hand into an empty database as the error message shows.

## Updates

1. Read the [deployment guide](https://github.com/JamesNyeVRGuy/CorridorKey-Cloud/blob/main/deploy/DEPLOY.md) for breaking changes.
2. Make a backup.
3. To let running jobs finish, open **Admin** > **System** and enable **Maintenance mode**.
4. Run:

    ```bash
    git pull
    ./prod-up.sh
    ```

    Add `--with-tls` or `--no-gpu` if you use them.
5. Disable maintenance mode and update your nodes.

## Monitoring

`./prod-up.sh --with-monitoring` adds Prometheus, Grafana and Loki. Before you use it:

- set `CK_METRICS_ENABLED=true` and `CK_API_INTERNAL_BIND=0.0.0.0` in `.env`
- change the Grafana password, which is `admin` by default, with `GF_ADMIN_PASSWORD`
- keep ports 3001, 9090 and 3100 closed to the outside

See [monitoring setup](https://github.com/JamesNyeVRGuy/CorridorKey-Cloud/blob/main/deploy/DEPLOY.md#monitoring-setup).
