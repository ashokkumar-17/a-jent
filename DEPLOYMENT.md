# Production deployment

A-Jent is not safe to run as a multi-user production service with the development
JSON fallback. Production startup deliberately fails unless MongoDB is reachable
and a shared rate-limit backend is configured.

## Required environment

- `ENV=production` (or `FLASK_ENV=production`)
- `SECRET_KEY`: long, random, private session-signing secret
- `MONGODB_URI`: MongoDB connection string with a least-privilege application user
- `RATELIMIT_STORAGE_URI`: Redis URL, for example `redis://:PASSWORD@redis-host:6379/0`
- `CASHFREE_APP_ID` and `CASHFREE_SECRET_KEY`
- `CASHFREE_ENV=test` until sandbox end-to-end checks pass; use `prod` only after approval
- `SUBSCRIPTION_REQUIRED=true`
- `ALLOW_SIMULATED_PAYMENTS=false`
- `SESSION_COOKIE_SECURE=true`
- `ADMIN_EMAILS`: comma-separated administrator email allowlist for global application logs
- `NUM_PROXIES`: set only to the actual trusted reverse-proxy hop count

Never commit secrets or paste them into issue/PR comments. Configure them in the hosting
provider's secret manager.

## Start

Install `requirements.txt` and run the included Procfile command, or:

```sh
gunicorn --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120 wsgi:app
```

The current manual-search in-flight guard is process-local and searches run in
background threads, not a durable queue. Keep this deployment to one application
instance and one Gunicorn worker. Do not scale horizontally or add workers until a
shared distributed lock and durable task queue (for example Redis + Celery/RQ) are
implemented and tested. A process restart can interrupt an in-flight search.

Terminate TLS at a trusted reverse proxy/load balancer. Restrict MongoDB and Redis
network access to the application. Persist user resume uploads on a private durable
volume or move them to private object storage before using ephemeral/multi-instance
compute. Configure backups, retention, restore drills, log redaction, monitoring and
alerts before accepting real users.

## Launch checklist

- Run the complete CI suite on the exact release commit.
- Verify registration, login, password reset/recovery policy, logout and CSRF in a browser.
- Test two separate accounts through resume upload, job search, resume switch and deletion.
- Verify MongoDB outage causes startup/operations to fail closed, not switch to JSON.
- Verify Cashfree sandbox create-order, successful payment, failed payment, duplicate webhook,
  stale webhook, mismatched customer, mismatched amount and refund/chargeback handling.
- Verify webhook delivery through the public HTTPS URL.
- Verify subscription expiry is enforced by both manual and scheduled search.
- Review privacy notice, data deletion, retention and user consent for scraping/automation.
- Keep automatic applications disabled until human confirmation and platform-specific legal
  and terms-of-service review are complete.

This document is a deployment checklist, not a claim that production deployment or
Cashfree sandbox verification has been performed.
