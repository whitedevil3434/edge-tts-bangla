# void-pool-door-render

Owned Python door for the VOID pool, hosted on Render free tier
(no card, no Cloudflare, no Mac).

- `pool_host.py` — stdlib-only pool host. Start: `python3 pool_host.py --host 0.0.0.0 --port $PORT`
- `render.yaml` — Render Blueprint: one free web service, `POOL_HOST_LOCAL_MEMBER=door-local`
- `requirements.txt` — empty; the door has no dependencies.

Keep-alive: UptimeRobot free pings `GET /health` every 5 min so the
service never hits Render's 15-min idle sleep. Nodes heartbeat
`POST /pool/heartbeat` every 120 s (see `pool_node.py` in the main repo).
