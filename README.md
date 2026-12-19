# nu-updater

Keeps the NU Planner's live course data in step with the Registrar.

`updater/update.py` downloads the Registrar's schedule PDF, reads it, checks it, and uploads it to the Cloudflare Worker when something changed. It runs on GitHub Actions (`.github/workflows/update.yml`), started by the Worker every 20 minutes from 08:00 to 18:00.

This repo is public so that Actions minutes are free. It holds no keys: they are in GitHub secrets and Worker secrets.
