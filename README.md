# SpreadDesk – paper-trading monitor and dashboard

## Run locally (Windows / VS Code)
1. Install Python 3.10 or newer.
2. In the project folder, run `python -m venv venv`.
3. Install dependencies with `venv\Scripts\python.exe -m pip install -r requirements.txt`.
4. Copy `.env.example` to `.env`; keep `PAPER_MODE=true`.
5. Start with `venv\Scripts\python.exe app.py`.
6. Open http://localhost:8000 and use **Start paper monitor**.

The app polls public order books from the configured exchanges, calculates estimated fills and fees, and records simulated trade estimates in `spreaddesk.sqlite3`. Settings and the recent activity survive restarts. Telegram alerts are optional. If exchange data is unavailable, the dashboard reports the error; it does not fabricate prices.

## Safety and scope
- This build is **paper-only**: it never submits exchange orders, even if `PAPER_MODE=false`. Keep `PAPER_MODE=true`.
- P&L is an estimate based on available order-book depth and configured fees, not realized profit. It excludes funding, latency, changing fees, margin, and other execution risks.
- The monitor starts stopped. Start and stop it from the dashboard.
- The size control is capped at 1 unit; daily paper trade count, minimum edge, cooldown, and a daily estimated-loss stop are configurable.
- Remote `/api/*` endpoints require HTTP Basic authentication when `CLIENT_ACCESS_PASSWORD` is set. Public binding (`HOST=0.0.0.0`) is refused unless a password is configured.
- Do not use this build for real funds. Live paired-order execution, partial-fill recovery, position reconciliation, and a proper deployment review are not implemented.
- Contact-form submissions are stored in `contacts.jsonl`; protect and handle this file as personal data.

## GitHub → Render worker + Vercel website
Vercel serves the static client site; Render runs the continuous paper monitor and API. Vercel serverless functions cannot keep this worker alive or persist its SQLite file. The included `render.yaml` provisions a paid always-on Render web service and persistent disk. Hosting charges may apply.

1. Publish this project to GitHub. `.gitignore` excludes `.env`, the virtual environment, and local database/contact data. Never commit tokens or passwords.
2. In Render, create a **Blueprint** from the repository. It reads `render.yaml`; choose the paid plan required for the persistent disk.
3. In the Render service's environment settings, set a strong, unique ASCII `CLIENT_ACCESS_PASSWORD`. Add `TELEGRAM_TOKEN` and `TELEGRAM_CHAT_ID` there if you want alerts. Keep `PAPER_MODE=true`.
4. Copy the Render service URL. If it differs from `https://arbitagebot-worker.onrender.com`, change the destination in `vercel.json` to your actual worker URL, then commit and push.
5. In Vercel, import the same GitHub repository. The included `vercel.json` builds `static/` into `dist/` and proxies `/api/*` to Render. GitHub pushes then trigger redeployments.
6. Give the client the Vercel URL and the worker password through separate channels. The dashboard prompts for the password when it first calls the API. Anyone with the password can control the paper monitor and change its settings.

The worker's `/api/health` endpoint is public for the host's health check; other API routes require the password. Test the HTTPS URL and verify the health check before sharing. The monitor starts stopped; start it from the dashboard. No VPS or hosted service is provisioned automatically by these files.

For a self-managed VPS instead, run the app under a dedicated unprivileged user with a process supervisor such as systemd (`Restart=on-failure`). A starting unit template is [deploy/spreaddesk.service.example](./deploy/spreaddesk.service.example); adjust its paths and environment before installing. This does not constitute a production security review.

Defaults monitor Hyperliquid and Binance public market data. Check each venue's symbol availability and terms for your region.
