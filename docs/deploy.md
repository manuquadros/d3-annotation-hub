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
staging_dir = "/var/lib/annotationhub/pdf_staging"
asset_dir = "/var/lib/annotationhub/pdf_assets"
EOF
```

`staging_dir` is where uploaded PDFs wait for the ingest worker to parse them,
so it must be writable by the service user and sized for the batches managers
upload. Relative paths resolve against the working directory; it defaults to
`pdf_staging` and is created on first upload.

`asset_dir` is where the figures cut out of those PDFs are kept, one
sub-directory per source file. It defaults to `pdf_assets`, is created as the
worker parses, and must be writable by the service user and readable by the
API process — the worker writes the images and the API serves them. Back it up
with the database: articles link their figures instead of embedding them, so a
restored database whose asset directory is missing renders articles without
their figures.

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
ExecStart=/usr/bin/node build
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
```

---

## 11. Enable and start the services

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ah-backend ah-frontend

# Verify both are running
sudo systemctl status ah-backend ah-frontend
```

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
```

---

## SvelteKit adapter

`svelte.config.js` uses `@sveltejs/adapter-node` explicitly, which produces a
Node.js server in `frontend/build/` that the systemd service runs directly.
