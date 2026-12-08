# Review dashboard

The existing adolescent AI chatbot review is available as the first project. New projects use their own SQLite files. Accounts, memberships, sessions and the activity log are stored in the main SQLite file. Uploaded PDFs are stored in the corresponding project database.

## First run

Use Python 3.9 or later.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python server.py create-admin --name "Review Admin" --email "admin@example.org"
python server.py
```

Open http://127.0.0.1:4174. The first command that starts or provisions the server initializes the SQLite schema in place. The bootstrap command prompts for a password and can also create a fresh installation when the main database is absent.

## Users and projects

1. Sign in as an administrator and open **Manage workspace**.
2. Create a project and enter its eligibility criteria, one per line.
3. Create a user with a temporary password of at least 12 characters. Provide the initial credentials to the user privately. At first sign-in, the user must choose a new password.
4. Open the user's entry to grant or revoke project access, disable the account, or set a temporary password. Administrators can access all projects.
5. Users can change their name, email, affiliation, and password in **Workspace and profile**. An email change requires the current password.

The administrator's **Activity log** records sign-ins, sign-outs, account and access changes, review navigation, article actions, uploads, downloads and API outcomes. Review history also identifies the reviewer on decisions saved after the upgrade.

## Articles and full text

From a project's **Overview**, administrators can import UTF-8 CSV files up to 5 MB and 10,000 rows. Include a `title` column. Supported optional columns are `authors,year,venue,doi,pmid,abstract,url,kind`. Imports append records and keep the original file and source rows. Repeating the exact same CSV is rejected. Prepare deduplicated CSVs for new projects.

Use **Primary survey** for titles and abstracts. Advance promising records to **Secondary survey** for retrieval and full-text eligibility. Open an article to attach PDFs up to 25 MB per file, view them in the browser, or download them. Uploading a PDF adds an attachment. Record the screening decision and retrieval status separately. The included full-text export bundles up to 100 MB of uncompressed full texts.

## Deploy to the VPS

GitHub Actions runs the dashboard smoke checks and builds the Docker image.
Successful runs on `main` deploy the verified Git commit to the `production`
environment.

The VPS needs Linux with systemd, Docker Engine, and Docker Compose v2. The
installer uses a root SSH session and runs the container with the numeric ID of
the unprivileged `review-manager` account. To deploy manually from a checkout
with the `vps` SSH alias and a verified host key, run:

```sh
bash deploy/check.sh
bash deploy/push.sh vps
```

For automated deployment, configure these settings in the GitHub `production`
environment:

| Setting | Value |
|---|---|
| Variable `VPS_HOST` | VPS hostname or IPv4 address |
| Variable `VPS_PORT` | SSH port, defaults to 22 |
| Secret `VPS_SSH_KEY` | Dedicated deployment private key authorized for root on this VPS |
| Secret `VPS_KNOWN_HOSTS` | Verified SSH host key entry for the configured host and port |

Point `review.fsunroo.ir` at the VPS, allow inbound TCP ports 80 and 443, and
load [deploy/Caddyfile](deploy/Caddyfile) into the host Caddy service. Caddy
terminates HTTPS and forwards requests to Waitress on `127.0.0.1:4174`. Docker
uses host networking to keep the application on loopback and preserve
Waitress's local reverse proxy configuration.

The installer mounts `/var/lib/review-manager` as the container's data directory
and seeds the committed SQLite snapshot only if the main database is absent.
When migrating the systemd service, it creates a stopped-service backup under
`/opt/review-manager/backups`. It restores the previous application release if
the replacement fails to become healthy. Back up the data directory separately
before upgrades. It holds accounts, reviews, project databases, and uploads.

To inspect the deployment or bootstrap an administrator on a new VPS, run:

```sh
cd /opt/review-manager/docker-current
docker compose --env-file production.env -p review-manager ps
docker compose --env-file production.env -p review-manager exec app \
  python server.py create-admin --name "Review Admin" --email "admin@example.org"
```

## Original review provenance

The December 6, 2026 import uses the four supplied files. It contains 2,915 source occurrences and 1,723 records available for screening after 1,192 duplicate occurrences were linked. The initial import contains zero eligibility decisions. The EBSCOhost export includes Library, Information Science & Technology Abstracts (LISTA) and Teacher Reference Center. The import scope is the supplied PubMed export of 563 records.

Matching uses normalized DOI and PMID, or normalized title with corroborating author and publication year or venue. Translated titles can support a match. Seven identifier or title exceptions were checked against the exported bibliographic metadata and recorded in the matching log. The reviewer directed six additional merges, including corrections, a publication version, a conference and journal pair, and same-title entries from 2023 and 2026. All six are documented in the matching log. No flagged pairs remain.

SQLite stores the searchable article payloads in `articles`, all original record fields and their article links in `source_records`, the four byte-for-byte export files compressed with zlib in `source_exports`, and the matching evidence in `dedup_matches` and `duplicate_candidates`. The `article_merges` table preserves each retired ID, both pre-merge article records, the original source-record mapping and the candidate evidence. The export table includes SHA-256 checksums. The importer can recreate the initial data before the six reviewer-directed merges in a new file with `python3 import_exports.py /path/to/exports --db /path/to/new.sqlite3`.
