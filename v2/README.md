# v2 — The Daily Desk

Live owner view at `/v2/`, behind the board login. `app.js` reads `/v2/api/stories` (built by `webapp/app.py` from
calendar, queue, log, packs and media). Approve and slot actions post to the same `/review` and `/schedule` as the
old board. The clickable mock-up with Runs, Rules and autopilot screens stays in `design/`; none of that has a backend.
Photographs are credited in `IMAGE-CREDITS.md`.
