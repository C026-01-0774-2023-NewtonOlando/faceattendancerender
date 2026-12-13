# Deploy to Render (free) — step by step

Your code is now Render-ready. What was changed for you:

| Problem before | Fix |
|---|---|
| DB hardcoded to XAMPP `localhost` root/no-password (`config.py`, `database/db.py`) | Credentials now come from environment variables (`DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`, or one `DATABASE_URL`). Locally with nothing set it still uses XAMPP exactly as before. On Render it connects to TiDB Cloud over TLS (auto-enabled on port 4000). Driver is PyMySQL (pure Python, installs cleanly on Render) with a wrapper so all your existing `cursor(dictionary=True)` code works unchanged; falls back to mysql-connector if PyMySQL is missing. |
| InsightFace `buffalo_l` loaded at import, before the port opens | Recognizer is now **lazy** — loaded on the first recognition request, failures return `503 recognizer_unavailable` instead of crashing the site. On Render it defaults to lighter `buffalo_s` + det-size 320. |
| `ultralytics` + `pandas` in requirements (unused, pulls in ~800 MB torch) | Removed. `opencv-python` → `opencv-python-headless`, versions pinned, `gunicorn` + `PyMySQL` added. |
| Port hardcoded 5000, `debug=True`, hardcoded secret/admin password | Uses `$PORT` (Render default 10000), `SECRET_KEY` / `ADMIN_USERNAME` / `ADMIN_PASSWORD` env vars, debug only via `FLASK_DEBUG`. |
| Background absent-marking thread polling DB every 60 s | Off by default on Render (`ENABLE_BACKGROUND_THREAD`), on locally. |
| `get_student()` imported in app.py but never defined | Added to `database/student_queries.py`. |
| Paths based on `os.getcwd()` | Based on the app folder (`BASE_DIR`), so Render's working directory doesn't matter. |

> Important reality check (verified against Render/TiDB docs, Dec 2026):
> Render **free** = 0.1 CPU / **512 MB RAM**, spins down after 15 min idle
> (~1 min to wake), filesystem is **ephemeral**. Your XAMPP MySQL on your
> laptop can **never** be reached from Render — the data must live in a
> cloud MySQL. TiDB Cloud Starter (MySQL-compatible, no card) is the free
> match for your XAMPP dump. Face recognition with buffalo_s *usually*
> fits in 512 MB with 1 worker, but it is tight: first camera use downloads
> the model and is slow; if it OOMs, the dashboards still work and only
> recognition returns 503 (set `DISABLE_FACE_RECOGNITION=1`, or upgrade the
> service to 1 CPU / 2 GB for reliable face recognition).

---

## Phase 1 — Cloud database (TiDB Cloud, free)

1. Go to <https://tidbcloud.com> → sign up free → **Create Resource** →
   **Starter**, Compatibility Mode **MySQL Compatible**, spending limit
   left unset/free. Wait ~30 s for the cluster.
2. Open the cluster → **Connect** (top right) → Endpoint **Public** →
   **Generate/Create password** and save it. Note: Host
   (`gatewayXX.region.prod.aws.tidbcloud.com`), Port `4000`,
   Username (`<prefix>.root`), Password, Database.
3. Left sidebar → **SQL Editor**. Create/select your database:
   ```sql
   CREATE DATABASE IF NOT EXISTS face_attendance_system;
   USE face_attendance_system;
   ```
4. Import your XAMPP export: open the `.sql` file from Downloads in
   VS Code/Notepad, **delete/comment out** the `CREATE DATABASE ...;`
   and `USE ...;` lines (and any `DEFINER=...` clauses), then paste the
   `CREATE TABLE` + `INSERT` statements into the SQL Editor in chunks
   (one table at a time if large) and Run. Do **not** use the
   "Import data" CSV box — that's for CSV/cloud-storage files, not `.sql`.
5. Verify:
   ```sql
   SHOW TABLES;
   SELECT COUNT(*) FROM students;
   ```

## Phase 2 — Push this code to GitHub

From the project folder (PowerShell):

```powershell
git add config.py database/db.py database/student_queries.py app.py recognition/encoder.py recognition/recognizer.py requirements.txt .python-version render.yaml .env.example .gitignore DEPLOY_RENDER.md
git status            # check nothing secret / stray is staged
git commit -m "Prepare for Render deployment: env-based TiDB/MySQL config, lazy recognizer, slim requirements"
git push origin main  # use your branch name if different
```

## Phase 3 — Create the Render service

Option A (Blueprint, easiest): Render dashboard → **New** → **Blueprint** →
connect this repo → it reads `render.yaml` → fill the `sync: false`
variables when prompted.

Option B (manual): **New → Web Service** → connect repo, then:

| Setting | Value |
|---|---|
| Runtime | Python 3 |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 2 --timeout 120` |
| Instance type (compute plan) | **Free** |
| Health Check Path | `/healthz` |

Option B Environment tab — add exactly:

| Key | Value |
|---|---|
| `PYTHON_VERSION` | `3.11.9` |
| `DB_HOST` | TiDB host from Phase 1 |
| `DB_PORT` | `4000` |
| `DB_USER` | TiDB username (`<prefix>.root`) |
| `DB_PASSWORD` | TiDB password |
| `DB_NAME` | `face_attendance_system` |
| `SECRET_KEY` | any long random string |
| `ADMIN_USERNAME` | `admin` (or your choice) |
| `ADMIN_PASSWORD` | your admin password |
| `FACE_MODEL` | `buffalo_s` |
| `FACE_DET_SIZE` | `320` |

Click **Create Web Service** / **Deploy**. First build takes several
minutes (InsightFace/OpenCV download).

## Phase 4 — Test

1. Open `https://<your-service>.onrender.com/healthz` →
   expect `{"status":"ok","database":"connected",...}`.
   `"database":"unavailable"` = wrong DB env vars/TLS — re-check Phase 1 values.
2. Open `/` → Student Portal / Admin Login (`admin` + your `ADMIN_PASSWORD`).
3. Try the camera pages. First recognition call downloads the buffalo_s
   model — slow once, then cached for that instance's lifetime.

## How new data works after deploy

- **Added on the live Render site** (new student/subject/attendance):
  written straight to TiDB. Visible immediately, survives redeploys.
  Nothing to re-upload.
- **Added locally in XAMPP**: NOT synced. Export only the new rows'
  `INSERT` statements (no `DROP`/`CREATE TABLE`) and run them in the
  TiDB SQL Editor — or just add them via the live site.
- **Schema changes**: run `ALTER TABLE`/`CREATE TABLE` in TiDB SQL Editor.
- **Limits to know**: uploads after deploy (exam PDFs, registered-student
  images) live on ephemeral disk and vanish on spin-down/redeploy;
  PDFs/embeddings already committed in git ship with each deploy.
  Registering a student on the live site saves images but does not
  create a face embedding — generate `.npy` embeddings locally
  (`recognition/`) and commit them for that student to be recognizable.
- **Sleep**: after 15 idle minutes the site sleeps; next visit takes
  ~1 minute to wake (750 free hours/month). This is normal, not an error.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Build fails on `insightface`/`onnxruntime` | Use Python `3.11.9` (already pinned) — newer Pythons lack wheels. |
| `Port scan timeout` | Start command must bind `0.0.0.0:$PORT` exactly as above, 1 worker. |
| `/healthz` database unavailable | Re-copy TiDB host/user/password from Connect dialog; port must be `4000`; password must have been created in TiDB. |
| Site loads, camera returns 503 `recognizer_unavailable` | Model OOM/timeout on 512 MB. Retry once (model caches), or set `DISABLE_FACE_RECOGNITION=1`, or upgrade compute plan to 1 CPU/2 GB. |
| Login fails | `ADMIN_USERNAME`/`ADMIN_PASSWORD` env vars on Render override the old hardcoded `admin/admin123`. |
| Data you add locally doesn't appear online | Expected — local XAMPP and TiDB are separate databases (see above). |

Local development is unchanged: with no env vars set, `python app.py`
still uses XAMPP MySQL and the full buffalo_l model.
For a same-day classroom demo keeping XAMPP, use Cloudflare Tunnel
(`cloudflared tunnel --url http://localhost:5000`) instead — live only
while your PC + Flask + XAMPP stay on.
