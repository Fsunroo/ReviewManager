"""Back up and restore ReviewManager's SQLite data using S3."""

import argparse
from configparser import ConfigParser
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tarfile
from tempfile import TemporaryDirectory


CONFIG = Path("/etc/review-manager/s3-backup.ini")
MAIN = "review.sqlite3"
PREFIX = "review-manager/"
ROLLING = PREFIX + "rolling/database.tar.gz.cms"
LATEST = PREFIX + "rolling/latest.json"
PROJECT = re.compile(r"[0-9a-f]{32}")


def connect_readonly(path):
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30))


def project_files(main):
    with connect_readonly(main) as db:
        files = [MAIN]
        for project_id, in db.execute("SELECT id FROM projects WHERE id != 'original' ORDER BY id"):
            if not PROJECT.fullmatch(project_id):
                raise ValueError(f"Unexpected project ID in {MAIN}")
            files.append(f"projects/{project_id}.sqlite3")
        return files


def check_database(path):
    with connect_readonly(path) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError(f"SQLite integrity check failed for {path.name}")


def snapshot(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with connect_readonly(source) as origin, closing(sqlite3.connect(target)) as copy:
        origin.backup(copy, pages=128)
        copy.execute("PRAGMA journal_mode=DELETE")
    check_database(target)


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def encrypt(src, dest, certificate):
    subprocess.run([
        "openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-stream",
        "-outform", "DER", "-in", str(src), "-out", str(dest), str(certificate),
    ], check=True)


def decrypt(src, dest, certificate, private_key):
    subprocess.run([
        "openssl", "cms", "-decrypt", "-binary", "-inform", "DER",
        "-in", str(src), "-out", str(dest), "-recip", str(certificate),
        "-inkey", str(private_key),
    ], check=True)


def config_s3(config_path):
    import boto3
    from botocore.config import Config

    config = ConfigParser(interpolation=None)
    with config_path.open() as file:
        config.read_file(file)
    options = config["s3"]
    client = boto3.client(
        "s3", endpoint_url=options["endpoint"], region_name=options["region"],
        aws_access_key_id=options["access_key"], aws_secret_access_key=options["secret_key"],
        config=Config(s3={"addressing_style": "path"}, connect_timeout=10, read_timeout=90,
                      retries={"mode": "standard", "total_max_attempts": 4}),
    )
    return client, options["bucket"]


def keep_copy(client, bucket, key, archive, checksum):
    from botocore.exceptions import ClientError

    try:
        client.head_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if error.response["Error"]["Code"] not in ("404", "NotFound", "NoSuchKey"):
            raise
        client.upload_file(str(archive), bucket, key, ExtraArgs={"Metadata": {"sha256": checksum}})


def configure_retention(client, bucket):
    from botocore.exceptions import ClientError

    if client.get_bucket_versioning(Bucket=bucket).get("Status") != "Enabled":
        raise ValueError("S3 bucket versioning must be enabled for rolling backups")
    try:
        existing = client.get_bucket_lifecycle_configuration(Bucket=bucket)["Rules"]
    except ClientError as error:
        if error.response["Error"]["Code"] != "NoSuchLifecycleConfiguration":
            raise
        existing = []
    rules = [
        {"ID": "review-manager-rolling", "Status": "Enabled",
         "Filter": {"Prefix": PREFIX + "rolling/"},
         "NoncurrentVersionExpiration": {"NoncurrentDays": 7}},
        {"ID": "review-manager-daily", "Status": "Enabled",
         "Filter": {"Prefix": PREFIX + "daily/"}, "Expiration": {"Days": 30},
         "NoncurrentVersionExpiration": {"NoncurrentDays": 1}},
        {"ID": "review-manager-monthly", "Status": "Enabled",
         "Filter": {"Prefix": PREFIX + "monthly/"}, "Expiration": {"Days": 183},
         "NoncurrentVersionExpiration": {"NoncurrentDays": 1}},
    ]
    managed_ids = {rule["ID"] for rule in rules}
    client.put_bucket_lifecycle_configuration(
        Bucket=bucket, LifecycleConfiguration={
            "Rules": [rule for rule in existing if rule.get("ID") not in managed_ids] + rules,
        },
    )
    confirmed = client.get_bucket_lifecycle_configuration(Bucket=bucket)["Rules"]
    if not managed_ids.issubset({rule["ID"] for rule in confirmed}):
        raise ValueError("S3 did not confirm the ReviewManager lifecycle rules")
    print("Configured rolling, daily, and monthly backup retention")


def backup(client, bucket, data, certificate):
    now = datetime.now(timezone.utc)
    with TemporaryDirectory(prefix="review-manager-backup-") as work:
        work = Path(work)
        snapshot(data / MAIN, work / MAIN)
        files = project_files(work / MAIN)
        for name in files[1:]:
            snapshot(data / name, work / name)
        archive = work / "database.tar.gz"
        with tarfile.open(archive, "w:gz", compresslevel=3) as bundle:
            for name in files:
                bundle.add(work / name, arcname=name)
        encrypted = work / "database.tar.gz.cms"
        encrypt(archive, encrypted, certificate)
        checksum = digest(encrypted)
        metadata = {"sha256": checksum, "created-at": now.isoformat()}
        client.upload_file(str(encrypted), bucket, ROLLING, ExtraArgs={"Metadata": metadata})
        uploaded = client.head_object(Bucket=bucket, Key=ROLLING)
        version = uploaded.get("VersionId")
        if not version or version == "null" or uploaded["Metadata"].get("sha256") != checksum:
            raise ValueError("S3 did not confirm the uploaded backup version")
        keep_copy(client, bucket, now.strftime(PREFIX + "daily/%Y-%m-%d.tar.gz.cms"), encrypted, checksum)
        keep_copy(client, bucket, now.strftime(PREFIX + "monthly/%Y-%m.tar.gz.cms"), encrypted, checksum)
        manifest = {"version": version, "sha256": checksum, "created_at": now.isoformat()}
        client.put_object(Bucket=bucket, Key=LATEST, Body=json.dumps(manifest).encode(),
                          ContentType="application/json")
        print(f"Published encrypted backup of {len(files)} database(s) at {now.isoformat()}")


def extract(archive, target):
    with tarfile.open(archive, "r:gz") as bundle:
        names = set()
        for member in bundle:
            name = member.name
            project = re.fullmatch(r"projects/[0-9a-f]{32}\.sqlite3", name)
            if not member.isfile() or name in names or (name != MAIN and not project):
                raise ValueError("Unexpected entry in backup archive")
            names.add(name)
            dest = target / name
            dest.parent.mkdir(mode=0o700, exist_ok=True)
            with bundle.extractfile(member) as source, dest.open("xb") as file:
                shutil.copyfileobj(source, file)
        if MAIN not in names or names != set(project_files(target / MAIN)):
            raise ValueError("Backup is missing the main database or has an inconsistent project list")
    for name in names:
        check_database(target / name)


def restore(client, bucket, data, certificate, private_key, key=None, version=None):
    if data.is_symlink() or (data.exists() and any(data.iterdir())):
        raise ValueError("Restore requires an empty data directory")
    if key is None:
        with closing(client.get_object(Bucket=bucket, Key=LATEST)["Body"]) as body:
            manifest = json.loads(body.read(8192))
        key, version, checksum = ROLLING, manifest["version"], manifest["sha256"]
    else:
        options = {"VersionId": version} if version else {}
        checksum = client.head_object(Bucket=bucket, Key=key, **options)["Metadata"]["sha256"]
    options = {"VersionId": version} if version else {}
    with TemporaryDirectory(prefix=".review-manager-restore-", dir=data.parent) as work:
        work = Path(work)
        encrypted = work / "database.tar.gz.cms"
        client.download_file(bucket, key, str(encrypted), ExtraArgs=options)
        if digest(encrypted) != checksum:
            raise ValueError("Downloaded backup failed its SHA-256 check")
        archive = work / "database.tar.gz"
        decrypt(encrypted, archive, certificate, private_key)
        staged = work / "data"
        staged.mkdir(mode=0o750)
        extract(archive, staged)
        if data.exists():
            owner = data.stat()
            for path in [*staged.rglob("*"), staged]:
                os.chown(path, owner.st_uid, owner.st_gid)
        os.replace(staged, data)
        print(f"Restored and verified {key} into {data}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("backup", "restore", "configure-retention"))
    parser.add_argument("--data", type=Path, default=Path("/var/lib/review-manager"))
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--key", help="Restore a particular daily, monthly, or rolling object")
    parser.add_argument("--version", help="Restore a particular S3 version of --key")
    args = parser.parse_args()
    if args.key and (args.action != "restore" or not args.key.startswith(PREFIX)):
        parser.error("--key requires restore and a ReviewManager backup key")
    if args.version and not args.key:
        parser.error("--version requires --key")
    os.umask(0o077)
    client, bucket = config_s3(args.config)
    certificate = args.config.with_name("backup-certificate.pem")
    if args.action == "backup":
        backup(client, bucket, args.data.absolute(), certificate)
    elif args.action == "restore":
        restore(client, bucket, args.data.absolute(), certificate,
                args.config.with_name("backup-private-key.pem"), args.key, args.version)
    else:
        configure_retention(client, bucket)


if __name__ == "__main__":
    main()
