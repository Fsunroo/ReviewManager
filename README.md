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

GitHub Actions checks the Python and JavaScript files, verifies the seeded SQLite
database, and tests sign-in and access to the original review. Successful runs
on `main` deploy the verified Git commit to the `production` environment.

The VPS needs Linux with systemd, Python 3.9 or later with `venv` and
`hashlib.scrypt`, and `curl`. The installer uses a root SSH session to create
the systemd unit and its unprivileged service account. To deploy manually from a
checkout with the `vps` SSH alias and a verified host key, run:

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

Releases live under `/opt/review-manager/releases`. On the first deployment,
the installer seeds `/var/lib/review-manager/review.sqlite3` from the committed
review. Later releases reuse that database and its project files. If a release
fails its startup check, the installer restores the previous application
release. Back up the data directory separately.

The default listener is VPS loopback on port 4174. Open it through SSH with
`ssh -N -L 4174:127.0.0.1:4174 vps` and browse to
`http://127.0.0.1:4174`. Create the first administrator interactively on the VPS:

```sh
runuser -u review-manager -- env REVIEW_DB=/var/lib/review-manager/review.sqlite3 \
  /opt/review-manager/current/.venv/bin/python /opt/review-manager/current/server.py \
  create-admin --name "Review Admin" --email "admin@example.org"
```

For an HTTPS reverse proxy with the systemd deployment, set `REVIEW_ORIGIN`
in `/etc/review-manager.env` and restart `review-manager.service`.

## Deploy behind HTTPS

Keep the SQLite data directory on a persistent local disk. Run the application under a dedicated service account with access to that directory. Set `REVIEW_DB` to an absolute path for the main database and copy the supplied `review.sqlite3` there before first start to retain the original review. Additional databases are created under the sibling `projects/` directory.

For an HTTPS origin the launcher runs Waitress on the loopback interface. Point the site's reverse proxy at that listener. Example environment and Caddy configuration:

```sh
export REVIEW_DB=/var/lib/review-dashboard/review.sqlite3
export REVIEW_ORIGIN=https://reviews.example.org
export REVIEW_PORT=4174
python server.py
```

```caddyfile
reviews.example.org {
    reverse_proxy 127.0.0.1:4174
}
```

Set `REVIEW_ORIGIN` to the exact public HTTPS origin. Use a single application process with persistent storage and supervise it with the host's service manager. Keep the loopback listener private. Before an upgrade or migration, stop the service and back up the full data directory. With the service running, use SQLite's backup API for each database. Include any legacy `fulltexts/` folder shipped alongside the app in its backups.

## Original review provenance

The December 6, 2026 import uses the four supplied files. It contains 2,915 source occurrences and 1,723 records available for screening after 1,192 duplicate occurrences were linked. The initial import contains zero eligibility decisions. The EBSCOhost export includes Library, Information Science & Technology Abstracts (LISTA) and Teacher Reference Center. The import scope is the supplied PubMed export of 563 records.

Matching uses normalized DOI and PMID, or normalized title with corroborating author and publication year or venue. Translated titles can support a match. Seven identifier or title exceptions were checked against the exported bibliographic metadata and recorded in the matching log. The reviewer directed six additional merges, including corrections, a publication version, a conference and journal pair, and same-title entries from 2023 and 2026. All six are documented in the matching log. No flagged pairs remain.

SQLite stores the searchable article payloads in `articles`, all original record fields and their article links in `source_records`, the four byte-for-byte export files compressed with zlib in `source_exports`, and the matching evidence in `dedup_matches` and `duplicate_candidates`. The `article_merges` table preserves each retired ID, both pre-merge article records, the original source-record mapping and the candidate evidence. The export table includes SHA-256 checksums. The importer can recreate the initial data before the six reviewer-directed merges in a new file with `python3 import_exports.py /path/to/exports --db /path/to/new.sqlite3`.
