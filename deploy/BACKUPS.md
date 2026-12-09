# ReviewManager S3 recovery

The VPS timer runs every four hours in UTC. It takes SQLite snapshots of the main database and each registered project, checks them, and encrypts the archive before uploading. The latest manifest identifies an exact S3 object version and its checksum. Earlier versions and daily and monthly copies have their own retention rules.

## Provision a VPS

Install Python 3.11 or later with boto3, OpenSSL, and the normal ReviewManager deployment dependencies. Restore the following files from your protected recovery material into `/etc/review-manager/`, with directory mode `0700` and file mode `0600`.

- `s3-backup.ini` with an `[s3]` section and `endpoint`, `region`, `bucket`, `access_key`, and `secret_key` keys.
- `backup-certificate.pem` and `backup-private-key.pem` from the original backup setup. The original key is required to decrypt existing archives.

Run the normal deployment after provisioning these files. If the data directory is empty, the installer restores and validates the latest snapshot before starting the application. An existing database is used on normal deployments. A failed restore stops deployment. For an intentionally blank installation, leave the S3 configuration unprovisioned until the initial database has been created.

Install and activate the timer after deployment.

```sh
sudo install -D -m 0644 deploy/backup.py /opt/review-manager/backup/backup.py
sudo install -m 0644 deploy/review-manager-backup.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start review-manager-backup.service
sudo systemctl enable --now review-manager-backup.timer
```

The bucket needs versioning and access to read and write objects under `review-manager/`. On a new bucket, run `sudo python3 deploy/backup.py configure-retention` once with permissions to read and amend lifecycle rules. It configures seven days of noncurrent rolling versions, 30 days of daily backups, and 183 days of monthly backups.

## Test or recover

Run a trial restore into a temporary directory on a machine configured with the recovery files.

```sh
test_restore=$(mktemp -d)
sudo python3 deploy/backup.py restore --data "$test_restore"
```

To select a previous backup, add `--key review-manager/daily/YYYY-MM-DD.tar.gz.cms`, or specify the rolling key `review-manager/rolling/database.tar.gz.cms` and `--version VERSION_ID`. A restore requires an empty destination directory. The systemd journal records backup results under `review-manager-backup.service`.
