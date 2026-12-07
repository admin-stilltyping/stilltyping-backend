# stilltyping-backend: StillTyping API

Python (FastAPI) backend for **StillTyping**: when someone comments a keyword (like `link`)
on an Instagram reel, or sends that keyword as a DM, they automatically get a reply.
The React dashboard lives in [stilltyping-frontend](https://github.com/admin-stilltyping/stilltyping-frontend).

What this service does:

- **Sign in with Google**, then **connect Instagram**. Every Instagram account is recorded against the
  person who connected it; nobody else can connect it, and the free plan allows one per person.
  Accounts connected before Google sign-in existed are claimed by the first signed-in person to reconnect them.
- **Instagram connect** (OAuth). Long-lived tokens are encrypted in the database and refreshed automatically.
- **The free plan** ([app/plan.py](app/plan.py)): 50 active automations, 1,500 delivered replies a month
  (reset on the 1st, India time) with 500 grace replies before anything stops, a "Need more replies?"
  answer saved per person, and invite links worth +500 a month to both shops (up to +2,000) once the
  invited shop sends its first real reply, for as long as it stays connected.
- **Automations API**: create, update, pause and delete automations, plus a dry-run "what would this send"
  endpoint. Each automation listens on comments, on DMs, on both, on replies to your stories, or on
  mentions in other people's stories (all of which arrive on the `messages` webhook field).
- **Spam control**: each automation can answer a person once (`once_per_person`, on for new ones);
  per account, a cooldown before anyone is answered again, blocked words and blocked usernames
  (`PUT /api/account/safety`); and never more than 3 replies to one person an hour. What it holds
  back is logged as `skipped` with the reason, and doesn't count towards the monthly replies.
- **Spam filters** (`app/moderation.py`): automations with `action` "hide" or "delete" instead of
  "reply". A filter listens on comments, on one reel or all of them, and catches a comment by its
  keywords (matched like reply keywords) and by `catches`: links or phone numbers, tagging 3+ accounts,
  the same text from the same person within 24 hours (`recent_comments`, kept two days), or a username
  on the account's blocked list. Pinned-to-this-reel beats all-reels, then the oldest wins. Filters
  run before any reply automation, so a removed comment is never answered. Logged as `hidden` /
  `deleted` with the reason; `POST /api/activity/{id}/unhide` shows a hidden one again. Uses
  `instagram_manage_comments`, which the app already has. The first release's account-wide
  moderation settings are turned into one filter on startup. Instagram offers no API to block,
  restrict or report an account.
- **Likes can't trigger anything**: Instagram sends apps no event when someone likes a post.
- **Webhook** `/webhook`: verifies Meta's signature, then answers each matching comment **exactly once**
  using Instagram's Private Replies API (with an optional public reply), and each matching DM exactly once
  in the thread it arrived in. Our own outgoing DMs come back as echoes and are dropped, or the automation
  would answer itself in a loop.
- **Meta App Review callbacks**: data deletion and deauthorize.
- **Maintenance**: token refresh and cleanup of old rows (keeps the free database small).

```
Follower comments "link pls"  →  Instagram  →  POST /webhook (signed)
   → match automation → claim comment in DB (DM once) → POST /{ig-user-id}/messages → activity log

Follower DMs "how much?"       →  Instagram  →  POST /webhook (signed)
   → drop echoes → match a DM automation → claim message in DB → reply in the thread → activity log

Follower replies to a story     →  same as a DM, but story automations go first (then DM ones)
Follower mentions you in a story →  answered by a story-mention automation (no keywords to match)

Every comment first passes the spam filters (hide/delete), then every match passes spam
control (blocked, once per person, cooldown, hourly cap) before sending.
```

## Stack

FastAPI · SQLAlchemy 2 · PostgreSQL (Supabase free tier) via psycopg 3 · httpx · pytest

**Why Supabase Postgres:** it's free (500 MB, no card) and it's plain PostgreSQL, so there's no lock-in.
A unique key guarantees each comment is DMed once. Supabase pauses free projects after 7 days with no
activity; webhook traffic and an uptime ping on `/healthz`, which runs a database query, keep it awake.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env                 # fill in, see table below
python -m app                        # http://localhost:8000  (API docs: /api/docs)
```

Then run [stilltyping-frontend](https://github.com/admin-stilltyping/stilltyping-frontend) (`npm run dev`, port 5173)
and `ngrok http 5173`. Put the ngrok **https** URL in `BASE_URL` and open that URL in the browser.

| Variable | Value |
| --- | --- |
| `BASE_URL` | Public URL of the **frontend** (ngrok URL locally, Netlify URL in production) |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google Cloud → Credentials → OAuth client (Web). Redirect URI: `BASE_URL/auth/google/callback` |
| `SITE_URL` | The marketing site (e.g. `https://stilltyping.in`). Its /sign-in starts Google sign-in, people return there to connect Instagram, and it may ask who is signed in (CORS). Comma-separate extra origins |
| `IG_APP_ID`, `IG_APP_SECRET` | Meta app → App settings → Basic |
| `IG_CONFIG_ID` | Meta app → Instagram → API setup with Unified login → Configuration ID |
| `IG_USER_ID` | **Required today** — the Instagram account's id. See *Finding the account*, below |
| `IG_BUSINESS_ID` | Optional; only useful once `business_management` is granted |
| `WEBHOOK_VERIFY_TOKEN` | Any random string; enter the same in Meta's webhook settings |
| `SESSION_SECRET` | `python -c "import secrets; print(secrets.token_hex(32))"` |
| `TOKEN_ENCRYPTION_KEY` | `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` (keep it safe) |
| `DATABASE_URL` | Supabase → **Connect** → **Transaction pooler** URI (port 6543) + `?sslmode=require` |
| `FRONTEND_DIST` | Optional: path to a built stilltyping-frontend, to serve both from this one app |

## Finding the account

The login returns a token for a **system user**, not for the Instagram account, so
the account has to be discovered afterwards. On this app none of the usual routes
work, which a live login proved:

```
me/assigned_instagram_accounts       -> {'data': []}
me/accounts                          -> {'data': []}
me/businesses                        -> (#100) Missing Permission
{business}/owned_instagram_accounts  -> (#200) Requires business_management
{business}/client_instagram_accounts -> (#200) Requires business_management
{business}/instagram_accounts        -> (#200) Requires business_management
me  -> {'id': '...', 'name': 'StillTyping System User'}
```

Every business edge wants `business_management`, and the unified-login
configuration cannot request it: its permission list offers only the Instagram and
ads scopes. Granting it needs App Review, as a Tech Provider.

So the account id is configured outright, in `IG_USER_ID`. Meta Business Suite →
Settings → Instagram accounts; the business id is in that page's URL as
`business_id`.

**This makes the deployment single-account.** A second business signing in would
get its own system user, and the same dead ends. Serving other businesses means
App Review for `business_management` — at which point `IG_BUSINESS_ID` starts
working and `IG_USER_ID` can go.

## Deploy free on Render

1. Create a free Supabase project and copy its Transaction pooler URI.
2. On Render: **New → Blueprint →** this repo. [`render.yaml`](render.yaml) creates a free Docker web
   service. Fill in the env vars, with `BASE_URL` = your Netlify frontend URL.
3. Add a free [UptimeRobot](https://uptimerobot.com) monitor on `https://YOUR-BACKEND.onrender.com/healthz`
   every 5 minutes. This stops Render's free instance from sleeping, which would delay DMs.

## Meta app settings

| Setting | Value |
| --- | --- |
| OAuth redirect URI | `https://FRONTEND_URL/auth/instagram/callback` |
| Webhook callback URL | `https://BACKEND_URL/webhook` (subscribe to the **comments** and **messages** fields) |
| Webhook verify token | `WEBHOOK_VERIFY_TOKEN` |
| Privacy policy URL | `https://FRONTEND_URL/privacy` |
| Data deletion callback | `https://FRONTEND_URL/auth/instagram/data-deletion` |
| Deauthorize callback | `https://FRONTEND_URL/auth/instagram/deauthorize` |

Login uses **Facebook Login for Business** (Unified login): Meta stopped offering
"API setup with Instagram login" to apps created from late October 2026. The
dialog takes a `config_id` instead of a scope list, the token is a system-user
token that never expires, and all calls go to `graph.facebook.com`.

Permissions: `instagram_basic`, `instagram_manage_comments`,
`instagram_manage_messages`. Until **App Review** approves them, only accounts added as
Instagram Testers can log in. Users need a Business or Creator account.

## Tests

```bash
pytest                                                                                 # SQLite
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/reeldm_test pytest     # real Postgres
```

The tests cover login, the API, webhook-to-DM for comments, DMs, story replies and mentions,
de-duplication, echo loops, spam control (once per person, cooldown, blocked words and users, hourly cap), matching (including Tamil and Hindi keywords), encryption, signatures, the
column upgrade, maintenance jobs and static serving. CI runs both databases on every push.
`tests/e2e_server.py` runs the app with a fake Instagram for stilltyping-frontend's Playwright tests.

## Layout

```
app/
  main.py        app factory, /healthz, optional static frontend
  config.py      settings from env
  models.py      accounts, rules, processed_comments, processed_messages, activity
  instagram.py   Instagram Graph API client
  services.py    comment → DM, DM → DM, login, token refresh, cleanup
  matcher.py     keyword matching (pure; shared by comments and DMs)
  security.py    token encryption, webhook signatures, signed_request
  routes/        auth.py, api.py, webhook.py
tests/           pytest suite, fake Instagram, E2E server
```

## Custom flows (accounts run by code)

Most accounts answer with automations. An account can instead have a **custom flow**: every
comment and DM (including button taps and `ig.me?ref=` link opens) is handed to code — another
server, or a Python function in `custom_flows.HANDLERS`. Spam filters still run first. Accounts
are matched on the Instagram account id from the webhook, never the username.

How it works (`app/custom_flows.py`, `app/routes/relay.py`):

1. Meta → `/webhook` → the account has an enabled flow → the event is POSTed to the flow's URL
   in Meta's own JSON shape, plus `"ts"`, with headers `X-Stilltyping-Account: <ig id>` and
   `X-Stilltyping-Signature: sha256=<HMAC-SHA256 of the body with the flow secret>`. One retry
   on a network error or 5xx. Logged in Activity as **Custom flow** (or Failed).
2. The flow's server answers through `POST /api/relay/send`, signed the same way (with a fresh
   `ts`; requests more than 5 minutes off are refused): `message` (any Send API message: text,
   quick replies, image), `comment_reply`, or `username`. The Instagram token never leaves
   stilltyping.
3. The dashboard shows the flow as a card above the auto-replies, with Pause/Resume and an
   "Edit" link to where the flow is designed. Paused, the account's auto-replies answer again.

Set one up (from a shell with the production environment):

```
python -m app.custom_flows add <ig_user_id> --label "Jadhagam Pro" \
    --url https://<jadhagam api>/webhooks/stilltyping \
    --edit-url "https://<jadhagam admin>/#instagram" --username jadhagam.pro
# prints the secret once; give it to the receiving app
python -m app.custom_flows enable <ig_user_id>      # or: disable, rotate-secret, remove, list
```

Accounts with a flow are also subscribed to `messaging_postbacks` and `messaging_referral`
(maintenance does it within 6 hours; it also runs when the server starts).
The Meta app's Webhooks → Instagram product must have those two fields switched on as well.

### Switching @jadhagam.pro over

1. Deploy this backend and the dashboard. Sign in to stilltyping with the Google account that
   should own @jadhagam.pro and connect it (one Instagram account per sign-in).
2. `python -m app.custom_flows add …` as above — it starts **off**, so the account's (empty)
   automations stay in charge. Copy the secret.
3. Jadhagam admin → Instagram → Connection → *Through stilltyping*: stilltyping address and the
   secret. On Save, Jadhagam's own Meta app is unsubscribed from the account, so nothing is
   answered twice; posting still uses Jadhagam's own token.
4. `python -m app.custom_flows enable <ig_user_id>`. DM the account from a test profile: the
   reply should come, and stilltyping's Activity shows it as **Custom flow**.
5. To go back: Pause the card in stilltyping, clear the stilltyping address in Jadhagam admin and Save
   (Jadhagam's app subscribes to the account's webhooks again).
