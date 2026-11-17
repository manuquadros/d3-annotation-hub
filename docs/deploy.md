# Deployment — systemd on a Linux VM

Two systemd services (backend + frontend) behind nginx. nginx handles TLS via
Certbot. Everything runs under a dedicated `annotationhub` user.

Tested on **Rocky Linux 9.7**. Estimated time: 1–2 hours on a fresh VM.
A 2 vCPU / 2 GB RAM machine is sufficient.

---

## 1. Install system dependencies

Rocky Linux 9 ships Python 3.9 as the default `python3`. Python 3.13 is
available in AppStream and satisfies the `>=3.13` requirement in `pyproject.toml`.

```bash
# EPEL is needed for certbot
sudo dnf install -y epel-release

sudo dnf install -y \
    python3.13 python3.13-devel \
    nginx certbot python3-certbot-nginx \
    git curl

# Node.js 22 via NodeSource
curl -fsSL https://rpm.nodesource.com/setup_22.x | sudo bash -
sudo dnf install -y nodejs

# pnpm
sudo npm install -g pnpm

# pdm — install as the annotationhub user so the shebang points into
# /opt/annotationhub, which that user owns and can always access.
sudo -u annotationhub curl -sSL https://pdm-project.org/install-pdm.py | sudo -u annotationhub python3.13 -

# Make pdm available on PATH for interactive sessions as annotationhub.
# The deployment commands below use the full path, so this is for convenience only.
sudo -u annotationhub bash -c 'echo "export PATH=/opt/annotationhub/.local/bin:\$PATH" >> ~/.bash_profile'
```

---

## 2. Open firewall ports

Rocky Linux uses firewalld by default.

```bash
sudo firewall-cmd --permanent --add-service=http
sudo firewall-cmd --permanent --add-service=https
sudo firewall-cmd --reload
```

---

## 3. Create a dedicated user

```bash
sudo useradd -r -m -d /opt/annotationhub -s /bin/bash annotationhub
sudo chmod 711 /opt/annotationhub
sudo -u annotationhub mkdir -p /opt/annotationhub/.ssh
```

---

## 4. Set up SSH keys

Two keys are needed. Both are passphrase-free — the `IdentityFile` directive in
`~/.ssh/config` selects the right key automatically. ssh-agent is not needed.

`d3textdb` is vendored into the repo as a git subtree, and `apiadapters`,
`xmlparser` and `manuscribe` are installed from public GitHub repositories over
HTTPS, so none of the four needs a key. Only the annotation-hub repo itself
needs a deploy key.

**a) annotation-hub repo key** — used for the initial clone and every subsequent
`git pull`. Add its public key to the GitHub repo as a deploy key
(read-only is enough): Settings → Deploy keys.

```bash
sudo -u annotationhub ssh-keygen -t ed25519 \
    -f /opt/annotationhub/.ssh/github_annhub \
    -C "annotationhub@$(hostname)" -N ""

# Print the public key — paste it into GitHub → annotation-hub → Settings → Deploy keys
sudo cat /opt/annotationhub/.ssh/github_annhub.pub
```

```bash
sudo -u annotationhub tee /opt/annotationhub/.ssh/config <<'EOF'
# Port 22 is typically blocked on institute networks.
# GitHub accepts SSH connections on port 443 via ssh.github.com.
Host github.com
    HostName ssh.github.com
    Port 443
    IdentityFile /opt/annotationhub/.ssh/github_annhub
    StrictHostKeyChecking no
EOF
sudo chmod 600 /opt/annotationhub/.ssh/config
```

**b) d3annotation key** — the Ed25519 key used by the backend for JWT signing.
Copy your existing private key to the VM, or generate a new pair and update the
public key in the repo.

```bash
# Copy from your local machine
scp ~/.ssh/d3annotation user@yourvm:/tmp/d3annotation
sudo mv /tmp/d3annotation /opt/annotationhub/.ssh/d3annotation
sudo chown annotationhub: /opt/annotationhub/.ssh/d3annotation
sudo chmod 600 /opt/annotationhub/.ssh/d3annotation

# If generating a new pair instead:
# sudo -u annotationhub ssh-keygen -t ed25519 \
#     -f /opt/annotationhub/.ssh/d3annotation -N ""
# Then replace src/ahbackend/config/d3annotation.pub in the repo with the
# new public key and redeploy.
```

---

## 5. Clone the repository

```bash
sudo -u annotationhub git clone git@github.com:<org>/annotation-hub.git /opt/annotationhub/app
```

`d3textdb` is a git subtree and is included in the clone — no separate
checkout is needed. The repo layout after cloning:

```
/opt/annotationhub/app/
  backend/        ← WorkingDirectory for the backend service
  d3textdb/       ← git subtree; local path dependency for the backend
  frontend/
```

---

## 6. Install backend dependencies

Tell pdm to use Python 3.13, then install. `gunicorn` is the production process
manager for the backend — add it if it isn't already in `pyproject.toml`.

```bash
sudo -i -u annotationhub pdm use --project /opt/annotationhub/app/backend python3.13
sudo -i -u annotationhub pdm install --prod --project /opt/annotationhub/app/backend

# Add gunicorn if not already a dependency
sudo -i -u annotationhub pdm add --project /opt/annotationhub/app/backend gunicorn
```

All dependencies are resolved locally — no network access to GitHub is required
during `pdm install`.

`--prod` is not optional. `beartype` is a development dependency, and both
`manuscribe` and `ahbackend` turn on a runtime type-checking import hook the
moment they can import it — every call in the PDF parser's hot path then gets
checked. A `--prod` install leaves it out; confirm that rather than assume it:

```bash
sudo -i -u annotationhub /opt/annotationhub/app/backend/.venv/bin/python -c \
    'import importlib.util as u; print("beartype IS installed — reinstall with --prod"
     if u.find_spec("beartype") else "beartype absent, as it should be")' \
    || echo "CHECK COULD NOT RUN — sudo or that interpreter path failed; NOT a pass"
```

The interpreter, not the exit code, reports which of the two real outcomes
holds, so a failure of `sudo` itself or a wrong venv path cannot masquerade as
absence. Stderr is deliberately not suppressed: the `COULD NOT RUN` line prints
only when the check could not run at all, and the error above it says why.

---

## 7. Configure the backend

```bash
sudo -u annotationhub tee /opt/annotationhub/app/backend/config.toml <<'EOF'
[authentication]
access_token_expire_minutes = 60
algorithm = "EdDSA"
D3HUB_PKPATH = "/opt/annotationhub/.ssh/d3annotation"
cookie_secure = true

[pdf_import]
vllm_url = "http://gpu-host:8000/v1"
staging_dir = "/var/lib/annotationhub/pdf_staging"
asset_dir = "/var/lib/annotationhub/pdf_assets"
EOF
```

### `vllm_url` — the OCR server

`vllm_url` is the OpenAI-compatible endpoint root of the vLLM server that reads
the PDFs, `/v1` suffix included. It has **no default**: the PDF ingest worker
(step 10) refuses to start without it and says so —

```
The PDF ingest worker has no OCR server: set vllm_url in the [pdf_import]
table of config.toml.
```

Only the worker reads it, so a backend with no `vllm_url` still starts, still
accepts uploads, and queues them for a worker that will never run.

Point it at the machine serving the OCR weights. Do not point it at this VM's
own port 8000 — that is the backend, which answers the model probe with a 404,
and the worker then exits naming a URL that looks right:

```
vLLM server at http://127.0.0.1:8000/v1 is unreachable or unhealthy
```

### The two directories

`staging_dir` is where uploaded PDFs wait for the ingest worker to parse them,
so it must be writable by the service user and sized for the batches managers
upload. `asset_dir` is where the figures cut out of those PDFs are kept, one
sub-directory per source file; it must be writable by the worker and readable
by the API, which serves the images. Both paths are read from this one file, so
the worker and the API always agree on them.

Set both to absolute paths outside the checkout, as above. A relative path — and
both *default* to one, `pdf_staging` and `pdf_assets` — resolves against the
backend directory, which puts every uploaded PDF and every figure inside
`/opt/annotationhub/app`, where re-cloning or removing the directory to
reinstall destroys them along with the database.

Create them before the first upload. The API creates `staging_dir` on first
upload and the worker creates `asset_dir` as it parses, but neither can create a
directory under `/var/lib`, which the service user cannot write; the first
upload would fail with a permission error instead:

```bash
sudo mkdir -p /var/lib/annotationhub/pdf_staging /var/lib/annotationhub/pdf_assets
sudo chown -R annotationhub: /var/lib/annotationhub
```

Back `asset_dir` up with the database. Articles link their figures instead of
embedding them, so a restored database whose asset directory is missing renders
articles without their figures.

### Keeping the two directories from growing

Removing an imported article from the last project that has it deletes its
staged PDF and its figure crops. That is the only thing in the application that
prunes either directory, and it is a manager's action, not a scheduled one, so
neither directory shrinks on its own.

Put a retention sweep on `staging_dir`. A staged PDF is read only while its
document is waiting for the worker or being parsed; nothing opens it afterwards,
and uploading the same file again writes the bytes back under the same name, so
retrying an import does not depend on the old copy. Sweeping files older than
the longest a document ever waits in the queue is therefore safe — run this
from a daily cron job or systemd timer, with the age raised above the longest
backlog the deployment sees:

```bash
find /var/lib/annotationhub/pdf_staging -type f -mtime +14 -delete
```

It takes abandoned part-files from interrupted uploads along with the parsed
ones. Sweeping a file a queued document still needs is recoverable rather than
fatal: that document's import fails, and the reason the manager reads on the
**Parsing queue** tells them to upload it again.

**Do not sweep `asset_dir` by age.** A figure crop is cited by its article's
stored text for as long as the article exists, so any crop is older than any
threshold worth setting and still being served; deleting one leaves the article
rendering without its figures. Crops do collect there with no article to hold
them — from a parse that failed part-way, and from a removal interrupted between
the database commit and the file deletion — but no article cites those, and
nothing sweeps them.

Watch the free space on whichever filesystem holds the two directories.

---

## 8. Create the database

The repository carries no database file — `.gitignore` excludes `*.db`, so a
fresh clone has none. The backend resolves it at import time, hardcoded to the
package directory:

```python
db_path = Path(__file__).parent / "database.db"
```

Starting the service without that file does not fail: SQLModel creates the
schema on connect, and you get a working application with no users and no
articles, which nobody can log in to. Create it first.

`init_db.py` ships with `d3textdb`. It writes a new database at the path you
give it and creates one superuser, prompting for the password twice:

```bash
sudo -i -u annotationhub pdm run --project /opt/annotationhub/app/backend \
    python /opt/annotationhub/app/d3textdb/scripts/init_db.py \
    /opt/annotationhub/app/backend/src/ahbackend/db/database.db \
    --admin-email you@example.com
```

Run it through the backend environment, as above: `d3textdb` is a path
dependency of the backend, so that environment already has the script's
imports. The `d3textdb/` directory is a separate project with its own lockfile
and is not installed on the server.

The output path must be exactly that one — the hardcoded path above is the
only place the backend looks.

That superuser can then create projects and further users through the Admin
panel. To carry over an existing corpus instead, pass a TinyDB JSON file as a
second positional argument and `init_db.py` imports its references.

**The database lives inside the installed package.** `git pull` leaves it
alone, because it is ignored rather than tracked — but re-cloning into
`/opt/annotationhub/app`, or removing the directory to reinstall, deletes all
annotation data with it. Take a copy before any such step:

```bash
sudo -u annotationhub cp \
    /opt/annotationhub/app/backend/src/ahbackend/db/database.db \
    /opt/annotationhub/database-$(date +%F).db
```

Stop the backend before taking that copy. The database runs in WAL mode, so a
running service keeps committed data in a `database.db-wal` file beside it;
SQLite folds that file back into the database when the last connection closes,
which `systemctl stop ah-backend` brings about.

**Keep the database on local disk.** WAL coordinates the worker processes
through shared memory and is not reliable on NFS or other network storage, so
moving the package directory onto a network mount would break concurrent
access.

---

## 9. Build the frontend

`VITE_API_URL` is baked into the build. On the same VM the backend is on
`127.0.0.1:8000`, which is where the SvelteKit server will reach it.

```bash
cd /opt/annotationhub/app/frontend
sudo -u annotationhub pnpm install --frozen-lockfile
sudo -u annotationhub VITE_API_URL=http://127.0.0.1:8000 pnpm build
```

---

## 10. Create systemd service files

**Backend:**

gunicorn manages two uvicorn workers. `ExecReload` sends SIGHUP, which triggers
a graceful reload: new workers start with updated code while old workers finish
any in-flight requests before exiting. This means an active save will complete
normally even if a reload is triggered mid-request.

```bash
sudo tee /etc/systemd/system/ah-backend.service <<'EOF'
[Unit]
Description=Annotation Hub — Backend
After=network.target

[Service]
Type=simple
User=annotationhub
WorkingDirectory=/opt/annotationhub/app/backend
ExecStart=/opt/annotationhub/app/backend/.venv/bin/gunicorn \
    -k uvicorn.workers.UvicornWorker \
    --workers 2 \
    --bind 127.0.0.1:8000 \
    --graceful-timeout 30 \
    ahbackend.api.api:app
ExecReload=/bin/kill -HUP $MAINPID
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
```

**Frontend:**

`BODY_SIZE_LIMIT` is the largest request body the SvelteKit server accepts. It
defaults to 512 KB, which is smaller than most PDFs, so without it a manager's
import is rejected before any of the import code runs. nginx has a limit of its
own in front of it (step 13, default 1 MB) and **both must allow the upload**:
the lower of the two wins, and either produces the same failure — an opaque
`413` carrying a gateway page or a bare status line, with nothing in the backend
log to explain it. The Import PDFs page turns that 413 into "ask an
administrator to raise the upload size limit", and this setting and the nginx
one are what it means.

The limit applies to the whole batch, not to one file: 64 MB holds roughly
fifteen of the 0.5–4 MB PDFs a manager uploads at a time. Two things bound how
far to raise it. The frontend forwards the batch to the backend as it arrives
rather than reading it in first, so an upload costs the frontend process a
little over the batch's own size rather than several times it — still memory
one import can claim on a 2 GB VM, so raise this with concurrent imports in
mind. And the backend enforces caps of its own on one file and on one batch
(`MAX_PDF_BYTES` and `MAX_PDF_BATCH_BYTES` in `ahbackend.api.api`), which no
edge setting can lift — past those the upload is refused with a per-file reason
instead of a 413.

```bash
sudo tee /etc/systemd/system/ah-frontend.service <<'EOF'
[Unit]
Description=Annotation Hub — Frontend
After=network.target ah-backend.service

[Service]
Type=simple
User=annotationhub
WorkingDirectory=/opt/annotationhub/app/frontend
Environment=PORT=3000
Environment=HOST=127.0.0.1
Environment=ORIGIN=https://yourdomain.com
# Uploaded PDF batches. Must be matched by client_max_body_size in step 13.
Environment=BODY_SIZE_LIMIT=64M
ExecStart=/usr/bin/node build
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
```

**PDF ingest worker:**

The worker drains the queue of uploaded PDFs, parsing one document at a time
against the vLLM server and putting each finished article into the annotation
queue. It is a service of its own because the backend runs two gunicorn
workers: the same task inside the API would start twice, and the two copies
would contend for one GPU.

`WorkingDirectory` must be the backend directory. `config.toml` is opened
relative to the working directory as the code is imported, so a worker started
anywhere else dies at once on a missing `config.toml`.

The worker probes the vLLM server before it takes any work and exits if the
probe fails, so **the restart is the retry** — nothing else waits for the OCR
server to come back. `Restart=always` with a delay is what gets parsing going
again after the GPU host is restarted or rebooted, and the same line covers the
case where `vllm_url` is missing entirely: the worker will exit every 30 s with
the message naming the setting until someone fixes it.

```bash
sudo tee /etc/systemd/system/ah-pdf-worker.service <<'EOF'
[Unit]
Description=Annotation Hub — PDF ingest worker
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=annotationhub
# config.toml is opened relative to the working directory at import time.
WorkingDirectory=/opt/annotationhub/app/backend
# These two can only be set here. The PDF parser reads them from the
# environment while it builds its HTTP client, and the concurrency also sizes
# that client's connection pool, so nothing set later can change either one.
# MANUSCRIBE_OCR_CONCURRENCY is how many pages of one document go to the OCR
# server at once; MANUSCRIBE_OCR_HEALTH_TIMEOUT is how many seconds the
# start-up probe waits for that server before giving up and letting systemd
# retry.
Environment=MANUSCRIBE_OCR_CONCURRENCY=4
Environment=MANUSCRIBE_OCR_HEALTH_TIMEOUT=10
ExecStart=/opt/annotationhub/app/backend/.venv/bin/python -m ahbackend.pdf_worker
# The worker exits when the OCR server is unreachable at start-up, so the
# restart is the retry. The delay keeps a long outage from becoming a spin.
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF
```

Both values are pinned here on purpose rather than left to the parser's own
defaults, so that updating the parser cannot quietly change how hard this VM is
driven.

**Neither has been measured on this hardware.** Rendering runs on the VM, not
on the GPU host: every page is rasterized locally before it is sent, and the
concurrency decides how many page images exist at once, so it is the VM's 2 GB
that constrains it. Before trusting the value above, import one figure-heavy
paper and watch the worker's peak memory:

```bash
grep VmHWM /proc/$(systemctl show -p MainPID --value ah-pdf-worker)/status
```

If it comes near the VM's memory, lower the concurrency and restart the worker.
No work is lost; pages just overlap less and one document takes longer.

---

## 11. Enable and start the services

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ah-backend ah-frontend ah-pdf-worker

# Verify all three are running
sudo systemctl status ah-backend ah-frontend ah-pdf-worker
```

`ah-pdf-worker` restarting every 30 seconds means it cannot reach the OCR
server. `journalctl -u ah-pdf-worker -n 20` prints the reason: either the
`vllm_url` setting is missing or the server at that URL did not answer the
probe.

---

## 12. Install the TLS certificate

Your certificate is provided as a `.pem` file. nginx needs the certificate and
private key as separate files. If your `.pem` contains both (you'll see both a
`CERTIFICATE` and a `PRIVATE KEY` block), split them:

```bash
# Extract the certificate (all CERTIFICATE blocks, including any chain)
sudo openssl x509 -in /path/to/your.pem -out /etc/pki/tls/certs/annotation-hub.crt

# Extract the private key
sudo openssl pkey -in /path/to/your.pem -out /etc/pki/tls/private/annotation-hub.key
sudo chmod 600 /etc/pki/tls/private/annotation-hub.key
```

If the certificate and key are already in separate files, copy them directly:

```bash
sudo cp /path/to/cert.pem /etc/pki/tls/certs/annotation-hub.crt
sudo cp /path/to/key.pem  /etc/pki/tls/private/annotation-hub.key
sudo chmod 600 /etc/pki/tls/private/annotation-hub.key
```

---

## 13. Configure nginx

Rocky Linux nginx uses `/etc/nginx/conf.d/` — there is no `sites-available` by default.

```bash
sudo tee /etc/nginx/conf.d/annotation-hub.conf <<'EOF'
# Redirect HTTP to HTTPS
server {
    listen 80;
    server_name yourdomain.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    server_name yourdomain.com;

    ssl_certificate     /etc/pki/tls/certs/annotation-hub.crt;
    ssl_certificate_key /etc/pki/tls/private/annotation-hub.key;

    # Uploaded PDF batches. nginx defaults to 1 MB, which rejects most PDFs
    # with a 413 that nothing logs. Keep this equal to BODY_SIZE_LIMIT on
    # ah-frontend (step 10) — raising only one of the two changes nothing.
    client_max_body_size 64M;

    # All traffic goes to the SvelteKit frontend.
    # SvelteKit proxy routes forward API calls to the backend internally.
    location / {
        proxy_pass http://127.0.0.1:3000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
EOF

sudo nginx -t && sudo systemctl enable --now nginx
```

---

## 14. Allow nginx to proxy (SELinux)

SELinux is enforcing on Rocky Linux by default and will block nginx from
connecting to local ports. This one boolean fixes it:

```bash
sudo setsebool -P httpd_can_network_connect 1
```

---

## Updating

The backend and frontend are restarted differently to minimise disruption.

**Backend — graceful reload (no dropped requests):**
`systemctl reload` sends SIGHUP to the gunicorn master. Old workers finish any
in-flight requests before exiting; new workers with updated code start
immediately. Users saving annotations mid-request are not affected.

**Frontend — hard restart (~1–2 s downtime):**
The SvelteKit node process must be fully restarted. The autosave logic retries
on 502/503 errors, so a save that coincides with this window will retry and
succeed once the process is back up.

**PDF worker — restart whenever you need to.** A worker returns every document
still claimed when it starts to the queue, so a document whose parse was
interrupted is taken up again at once rather than sitting claimed. Restarting
mid-parse costs that document the work done so far and nothing else; there is
no need to wait for the queue to go idle.

A document claimed again and again without any parse ever finishing is marked
failed rather than retried forever, so a file that kills the worker cannot hold
the queue behind it. It appears as failed with that reason on the project's
Import PDFs page, and uploading it again retries it.

The staged PDFs and figure crops live outside the checkout (step 7), so `git
pull`, a rebuild and a reinstall all leave them alone.

There is no migration step to run. The backend brings the database up to the
current schema each time it opens it — see
[Schema change](backend/db.md#schema-change).

```bash
cd /opt/annotationhub/app
sudo -u annotationhub git pull

# If backend dependencies changed:
sudo -i -u annotationhub pdm install --prod --project /opt/annotationhub/app/backend

# Rebuild frontend:
cd ../frontend && sudo -u annotationhub pnpm install --frozen-lockfile
sudo -u annotationhub VITE_API_URL=http://127.0.0.1:8000 pnpm build

# Reload backend gracefully; hard-restart frontend
sudo systemctl reload ah-backend
sudo systemctl restart ah-frontend

# Worker: only if backend code or dependencies changed.
sudo systemctl restart ah-pdf-worker
```

---

## SvelteKit adapter

`svelte.config.js` uses `@sveltejs/adapter-node` explicitly, which produces a
Node.js server in `frontend/build/` that the systemd service runs directly.
