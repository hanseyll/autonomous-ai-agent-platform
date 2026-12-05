# Deployment

Two ways to run the platform outside a laptop:

- **Docker Compose** (`docker-compose.yml`): PostgreSQL, Redis, a one-shot `migrate` job,
  the API and nginx serving the console. This is the local stack; see the README.
- **One web service** (`render.yaml`): the same Docker image runs migrations, the API and
  the console in one process, with PostgreSQL from a hosted provider. This page describes
  that setup on Render's free plan with a Neon database.

## What the single service runs

The `Dockerfile` builds the React console in a Node stage and copies it to `/app/static`
(`STATIC_DIR`). FastAPI serves it after every API route: files that exist are served as
they are, any other path gets `index.html` with the same Content-Security-Policy as the
nginx config, and paths under `/api/` keep a JSON 404. Vite's hashed assets are cached for a
year; everything else is `no-store`.

`scripts/start-web.sh` runs `alembic upgrade head` and then starts uvicorn on `$PORT`.
With `SEED_DEMO_DATA=true` the API seeds the demo data at startup, or, if it is already
there, rewrites the demo orders' dates relative to today, so the delayed set is right on
the day the service starts. Tickets are never touched by the seed.

Redis is not needed for one instance: with `REDIS_URL` empty the API uses its in-process
coordinator (locks, rate limit, run queue). Do not scale beyond one instance without Redis.

## Production guards

With `APP_ENV=production` the API refuses to start when:

- `API_KEYS` is empty;
- any key starts with `local-demo-` (the keys in `docker-compose.yml`, which are public);
- any key is shorter than 32 characters;
- `LLM_PROVIDER=openai` and `OPENAI_API_KEY` is not set.

`EXPOSE_METRICS=false` removes the unauthenticated Prometheus endpoint. `/api/v1/health`
and the OpenAPI docs stay public; every other API route needs a key.

## Step by step (Render + Neon)

1. **Database.** Create a free project on [Neon](https://neon.tech) in `aws-us-east-1` (or
   change `region` in `render.yaml` to match). Copy the *direct* connection string (the host
   without `-pooler`). It looks like
   `postgresql://user:password@ep-xxxx.us-east-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require`;
   the API converts it for asyncpg (`sslmode` becomes `ssl`, `channel_binding` is dropped).
2. **Keys.** Generate a key on your own machine and keep it in your password manager:

   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

   `API_KEYS` is then `you:operator+approver:<that key>`. Add more entries separated by
   commas, for example a read-only `guest:viewer:<another key>` to share with someone who
   should only look. With a single operator+approver key you approve your own actions
   (`ALLOW_SELF_APPROVAL=true`, the default); set it to `false` and give approver keys to
   someone else to require a second person.
3. **Service.** In Render, *New → Blueprint*, connect the GitHub repository and pick
   `render.yaml`. Render asks for the values marked `sync: false`: paste the Neon URL into
   `DATABASE_URL` and the `API_KEYS` line. The first build takes a few minutes.
4. **Check.** Open `https://<service>.onrender.com/api/v1/health`: it should report
   `"database": "ok"` and `"llm_provider": "mock"`. Then open the root URL, paste your key
   in the console and run the delayed-orders example.

## Using OpenAI

The Blueprint uses the mock model, which costs nothing. To use OpenAI, set
`LLM_PROVIDER=openai` and `OPENAI_API_KEY` in the Render dashboard, and set a monthly
budget on the OpenAI project that key belongs to first. A run with `gpt-4.1-mini` cost
about $0.006 in testing, so the risk is a leaked API key being used in a loop: the API's
rate limit (`RATE_LIMIT_PER_MINUTE`, 30 new runs per key per minute) slows that down but
does not cap spend. Only people holding an operator key can start runs.

## Free plan limits

- The service sleeps after 15 minutes without traffic; the next request waits for it to
  start, which can take a minute or more (migrations and seed included).
- A run that was in progress when the service went to sleep is marked `FAILED`
  (`process_restarted`) at the next start. Runs waiting for approval are kept and resume
  normally, because their state is in the database.
- Neon's free plan suspends the database when idle; the first query after that is slower.
- `autoDeploy: true` redeploys on every push to `main`.
