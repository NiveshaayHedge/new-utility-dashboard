# Deploying on EasyPanel (or any Docker host)

This project is a single-container Flask app. The `Dockerfile` at the root
builds the image; the container runs gunicorn on port 5001 by default (or
whatever `$PORT` EasyPanel injects).

## One-time database setup

The app expects a Postgres DB called `niveshaay_dash` with its schemas
(`universal`, `shareholder`, `reimbursement`, ...). `migrate_db.py` does this
idempotently — run it **once** before the first deploy:

```bash
docker run --rm \
  --env-file .env \
  $(docker build -q .) \
  python migrate_db.py
```

(or shell into the running container and `python migrate_db.py`).

It will:
- create `niveshaay_dash` on the same RDS host if missing,
- create the schemas + tables (`IF NOT EXISTS`),
- copy data from the legacy `data_dashboards` DB into the new schemas
  (idempotent — safe to re-run).

If you're starting fresh (no legacy DB), the data-copy steps are no-ops and
the result is empty tables.

## Environment variables

All required vars are listed in `.env`. EasyPanel lets you set them in the
panel UI — recommended for secrets. Required:

| Var | Example |
|---|---|
| `DB_NAME` | `niveshaay_dash` |
| `DB_USER` | `dbmasteruser` |
| `DB_PASS` | (RDS password) |
| `DB_HOST` | `…rds.amazonaws.com` |
| `DB_PORT` | `5432` |
| `MAIL_SERVER`, `MAIL_PORT`, `MAIL_USE_TLS` | Outlook/O365 SMTP |
| `MAIL_USERNAME`, `MAIL_PASSWORD`, `MAIL_DEFAULT_SENDER` | Mailbox creds |
| `S3_ENDPOINT_URL`, `S3_BUCKET_NAME` | S3 endpoint + default bucket |
| `S3_BUCKET_Reimbursement` | Reimbursement bills + claim PDFs bucket |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | S3 credentials |
| `FLASK_SECRET_KEY` | Session signing key — REQUIRED, use a long random string |
| `FMP_API_KEY` | US Companies module (Financial Modeling Prep) |
| `FMP_TIER` | Optional, e.g. `premium` (rate-limit sizing) |
| `DELIVERY_DB_HOST`, `DELIVERY_DB_USER`, `DELIVERY_DB_PASS` | Delivery Dash databases (separate server) |
| `DELIVERY_DB_NAME` | e.g. `data_stocks` (delivery data + stock master) |
| `DELIVERY_DB_NAME2` | e.g. `data_stocks_movement` (result-movement tables) |
| `DELIVERY_DB_PORT` | `5432` |
| `DELIVERY_SCHEDULER_ENABLED` | Optional, default `true` — Mon-Fri 19:00 IST auto data update |
| `OTP_VALID_SECS`, `MAX_OTP_ATTEMPTS` | Optional, defaults 600/5 |

## EasyPanel steps

1. New project → "App from Dockerfile".
2. Upload the zip (or point at a git repo).
3. Set the env vars listed above.
4. Set the exposed port to **5001** (or leave EasyPanel's `$PORT`, the app honours it).
5. Deploy. First boot will start gunicorn; check logs.
6. Run the one-time migration: `python migrate_db.py` from the panel's shell.

## Notes

- `gunicorn --workers 1 --threads 8` keeps the in-process background
  scheduler (delivery data update) running in a single process. Don't crank
  `--workers` unless you move the scheduler out of the web process.
- `static/uploads/` is created at startup; mount a volume there if you want
  shareholding file uploads to persist across container rebuilds.
- Con Call and the IPO dashboard / DRHP agent now live in their own
  repository (`new_utility_ipo`).
