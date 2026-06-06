# Video Downloader API

A small FastAPI service that wraps [yt-dlp](https://github.com/yt-dlp/yt-dlp) to
download videos from YouTube, TikTok, X/Twitter, Instagram, and ~1000 other sites.
Connect it to your website's frontend via the JSON endpoints below.

## Quick start (local)

```bash
pip install -r requirements.txt
uvicorn main:app --reload --port 8000   # or double-click run.bat on Windows
```

Open <http://localhost:8000> for the built-in test page. `ffmpeg` must be on
PATH (already installed on this machine).

## Endpoints

### `GET /health`
Liveness check. Returns the yt-dlp version. No auth.

### `POST /api/info`
Body: `{ "url": "https://..." }` → title, uploader, duration, thumbnail, and the
list of available formats. No download performed.

### `POST /api/download` — starts a background job
```json
{ "url": "https://...", "quality": "best", "audio_only": false, "format_id": null }
```
`quality`: `"best" | "1080" | "720" | "480" | "360" | "audio"`.
Returns immediately: `{ "job_id": "...", "status": "queued" }`. Downloads run in
the background so long videos never hit a request timeout.

### `GET /api/jobs/{job_id}` — poll progress
Returns `{ status, phase, progress, title, error, filename }` where `status` is
`queued | downloading | finished | error`.

### `GET /api/jobs/{job_id}/file` — download the result
Streams the finished file (once `status` is `finished`). The job and its temp
files are cleaned up automatically after the file is sent (and after 30 min
regardless, via `JOB_TTL_SECONDS`).

## Config (environment variables)

| Variable          | Default         | Purpose                                          |
| ----------------- | --------------- | ------------------------------------------------ |
| `ALLOWED_ORIGINS` | `*`             | Comma-separated website origins allowed by CORS. |
| `API_KEY`         | *(empty)*       | If set, callers must send `X-API-Key: <value>`.  |
| `COOKIES_FILE`    | *(empty)*       | Path to a cookies.txt for reliable YouTube, etc. |
| `DOWNLOAD_DIR`    | system temp dir | Where files are staged before streaming.         |

## Connecting your website

CORS is enabled. In production, set `ALLOWED_ORIGINS` to your real site and set an
`API_KEY`, then send it as a header:

```js
const API = "https://your-api-host.com";          // your deployed URL
const H = { "Content-Type": "application/json", "X-API-Key": "YOUR_KEY" };

// 1) start the job
const { job_id } = await (await fetch(API + "/api/download", {
  method: "POST", headers: H,
  body: JSON.stringify({ url, quality: "720" }),
})).json();

// 2) poll until finished
let job;
do {
  await new Promise(r => setTimeout(r, 1000));
  job = await (await fetch(`${API}/api/jobs/${job_id}`, { headers: H })).json();
  // job.progress is 0-100; update your UI here
} while (job.status === "queued" || job.status === "downloading");
if (job.status === "error") throw new Error(job.error);

// 3) download the file
const blob = await (await fetch(`${API}/api/jobs/${job_id}/file`, { headers: H })).blob();
```

See `static/index.html` for a complete working example with a progress bar.

---

## Deploying (always-on, no manual run)

### Option A — Render (easiest, free)

1. Push this folder to a GitHub repo.
2. On <https://render.com>: **New + → Blueprint** → pick the repo. It reads
   `render.yaml` and builds the `Dockerfile` automatically.
3. Copy the generated `API_KEY` from the dashboard, and set `ALLOWED_ORIGINS` to
   your site. You get a public `https://...onrender.com` URL.

> Free instances sleep after ~15 min idle (first request then takes ~40s).

### Option B — Free VPS (Oracle Cloud "Always Free") or any VPS

Always-on, dedicated IP (better for YouTube), with automatic HTTPS via Caddy.

1. Point a DNS **A record** (e.g. `api.yoursite.com`) at the server's public IP.
2. Open ports **80, 443** (and 8000 for testing) in the firewall.
3. On the server:
   ```bash
   # install Docker, then:
   git clone <your-repo> && cd "DOWNLOADER API"
   cp .env.example .env        # set API_DOMAIN, API_KEY, ALLOWED_ORIGINS
   docker compose up -d --build
   ```

Caddy fetches a free SSL cert for `API_DOMAIN` automatically. `restart: always`
makes the whole stack survive reboots. Your API is then live at
`https://api.yoursite.com`.

---

## Making YouTube work on a server (cookies)

Cloud/datacenter IPs often hit YouTube's "confirm you're not a bot" check. Fix it
for free with cookies from a logged-in browser:

1. Install a "Get cookies.txt" browser extension (Netscape format).
2. Log into YouTube, export cookies to `cookies.txt`.
3. Put `cookies.txt` next to the app and set `COOKIES_FILE=/app/cookies.txt`
   (Docker: uncomment the `volumes:` lines in `docker-compose.yml`).

Cookies expire periodically — re-export when YouTube starts failing again. The
paid alternative is a residential proxy (~$3/mo).

## Note on usage

Download only content you own or have the right to download, and respect each
platform's Terms of Service and applicable copyright law.
