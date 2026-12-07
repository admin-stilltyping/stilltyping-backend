"""Custom flows: an Instagram account whose conversations are run by code instead of
keyword automations.

Most accounts use automations (one keyword, one reply). A few of our own need real
conversations - ask a question, check the answer, ask the next one - and that logic
lives in another app. For those, a row here hands every comment and DM to a handler:

  "forward"  POSTs the event to another server, signed with the flow's secret, in the
             same shape Meta sends it. That server answers through POST /api/relay/send,
             so the Instagram token never leaves stilltyping.
  <name>     a Python function registered in HANDLERS, for small flows that need no
             other server.

Accounts are matched on the Instagram account id, never the username: the id is what
Meta puts in every webhook, and usernames can change.

Flows are set up by us, not by customers:
    python -m app.custom_flows add <ig_user_id> --url https://... --label "Jadhagam Pro"
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Callable
from datetime import timedelta

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import Account, Activity, CustomFlow, ProcessedComment, ProcessedMessage, utcnow

log = logging.getLogger("reeldm")

SIGNATURE_HEADER = "x-stilltyping-signature"
ACCOUNT_HEADER = "x-stilltyping-account"
# A custom flow also needs button taps and ig.me link opens, which automations never use.
# Covered by instagram_manage_messages; the Meta app's webhook must list them too.
FLOW_WEBHOOK_FIELDS = "comments,messages,messaging_postbacks,messaging_referral"
# A signed request older (or newer) than this is refused, so a captured one can't be replayed later
MAX_CLOCK_SKEW_SECONDS = 300
FORWARD_TIMEOUT_SECONDS = 10

# name -> fn(ctx, db, account, flow, envelope) -> (status, error). For flows run in-process.
Handler = Callable[..., tuple[str, str | None]]
HANDLERS: dict[str, Handler] = {}


def register(name: str):
    """Decorator: make a Python function available as a flow handler under this name."""

    def wrap(fn: Handler) -> Handler:
        HANDLERS[name] = fn
        return fn

    return wrap


# ---------- signing ----------


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify(secret: str, body: bytes, header: str | None, now: float | None = None) -> bool:
    """A valid signature over the exact body, and a "ts" inside it that is recent."""
    if not header or not hmac.compare_digest(sign(secret, body), header):
        return False
    try:
        ts = float(json.loads(body).get("ts"))
    except (ValueError, TypeError, AttributeError):
        return False
    return abs((now or time.time()) - ts) <= MAX_CLOCK_SKEW_SECONDS


def new_secret() -> str:
    return secrets.token_urlsafe(32)


# ---------- incoming events ----------


def active_flow(db: Session, ig_user_id: str) -> CustomFlow | None:
    flow = db.get(CustomFlow, ig_user_id)
    return flow if flow is not None and flow.enabled else None


def comment_envelope(ig_user_id: str, comment: dict) -> dict:
    """The comment as Meta delivered it, so the receiving app can parse it unchanged."""
    return {"object": "instagram", "entry": [{"id": ig_user_id, "time": int(time.time()),
                                               "changes": [{"field": "comments", "value": comment}]}]}


def message_envelope(ig_user_id: str, event: dict) -> dict:
    return {"object": "instagram", "entry": [{"id": ig_user_id, "time": int(time.time()), "messaging": [event]}]}


def message_key(event: dict) -> str | None:
    """A stable id for a DM-side event (message, button tap or DM-link open), to act once."""
    message = event.get("message") or {}
    if message.get("mid"):
        return str(message["mid"])
    postback = event.get("postback") or {}
    if postback.get("mid"):
        return str(postback["mid"])
    sender = str((event.get("sender") or {}).get("id") or "")
    if postback or event.get("referral"):
        return f"{'pb' if postback else 'ref'}:{sender}:{event.get('timestamp')}"
    return None  # read receipts, reactions, delivery reports: nothing to hand on


def message_text(event: dict) -> str:
    message = event.get("message") or {}
    if message.get("text"):
        return message["text"]
    if event.get("postback"):
        return f"Tapped: {event['postback'].get('title') or event['postback'].get('payload') or ''}".strip()
    if event.get("referral"):
        return "Opened your DM link"
    if message.get("attachments"):
        return "Sent an attachment"
    return ""


def claim(db: Session, model, key_field: str, key: str, ig_user_id: str) -> bool:
    """Meta can deliver an event twice; only the first claim goes on."""
    try:
        db.add(model(**{key_field: key, "ig_user_id": ig_user_id}))
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def forward(ctx, flow: CustomFlow, envelope: dict) -> tuple[str, str | None]:
    """POST the event to the flow's server. One retry for a network blip or a 5xx."""
    if not flow.url:
        return "failed", "This custom flow has no URL to forward to"
    secret = ctx.cipher.decrypt(flow.secret_encrypted)
    body = json.dumps({**envelope, "ts": int(time.time())}, separators=(",", ":")).encode()
    headers = {"content-type": "application/json", SIGNATURE_HEADER: sign(secret, body), ACCOUNT_HEADER: flow.ig_user_id}
    error = None
    for _attempt in range(2):
        try:
            res = ctx.http.post(flow.url, content=body, headers=headers, timeout=FORWARD_TIMEOUT_SECONDS)
        except httpx.HTTPError as exc:
            error = f"Could not reach {flow.label or 'the flow'}: {exc}"
            continue
        if res.status_code < 300:
            return "forwarded", None
        error = f"{flow.label or 'The flow'} answered HTTP {res.status_code}"
        if res.status_code < 500:
            break  # refused, not unavailable: trying again won't help
    return "failed", error


def run(ctx, db: Session, account: Account, flow: CustomFlow, envelope: dict) -> tuple[str, str | None]:
    if flow.handler == "forward":
        return forward(ctx, flow, envelope)
    handler = HANDLERS.get(flow.handler)
    if handler is None:
        return "failed", f"No handler named {flow.handler!r}"
    try:
        return handler(ctx, db, account, flow, envelope)
    except Exception as exc:  # noqa: BLE001 - one broken flow must not stop the webhook
        log.exception("Custom flow %s failed", flow.handler)
        return "failed", f"{type(exc).__name__}: {exc}"


def take_comment(ctx, db: Session, account: Account, flow: CustomFlow, comment: dict) -> None:
    comment_id = str(comment.get("id") or "")
    if not claim(db, ProcessedComment, "comment_id", comment_id, account.ig_user_id):
        return
    commenter = comment.get("from") or {}
    status, error = run(ctx, db, account, flow, comment_envelope(account.ig_user_id, comment))
    db.add(Activity(ig_user_id=account.ig_user_id, rule_name=flow.label, comment_id=comment_id,
                    media_id=(comment.get("media") or {}).get("id"), username=commenter.get("username"),
                    sender_id=str(commenter.get("id") or "") or None, comment_text=(comment.get("text") or "")[:2000],
                    source="comment", status=status, error=error))
    db.commit()


def take_message(ctx, db: Session, account: Account, flow: CustomFlow, event: dict, source: str) -> None:
    key = message_key(event)
    if key is None or not claim(db, ProcessedMessage, "message_id", key, account.ig_user_id):
        return
    status, error = run(ctx, db, account, flow, message_envelope(account.ig_user_id, event))
    sender_id = str((event.get("sender") or {}).get("id") or "")
    username = None
    try:  # after forwarding, so the lookup never slows the reply down
        username = ctx.ig.get_sender_username(ctx.cipher.decrypt(account.access_token_encrypted), sender_id)
    except ValueError:
        pass
    db.add(Activity(ig_user_id=account.ig_user_id, rule_name=flow.label, comment_id="", message_id=key[:255],
                    sender_id=sender_id or None, username=username, comment_text=message_text(event)[:2000],
                    source=source, status=status, error=error))
    db.commit()


# ---------- dashboard ----------


def summary(db: Session, flow: CustomFlow) -> dict:
    week_ago = utcnow() - timedelta(days=7)
    rows = db.execute(
        select(Activity.status, func.count())
        .where(Activity.ig_user_id == flow.ig_user_id, Activity.rule_id.is_(None),
               Activity.rule_name == flow.label, Activity.created_at >= week_ago,
               Activity.status.in_(("forwarded", "failed")))
        .group_by(Activity.status)
    ).all()
    counts = dict(rows)
    return {"label": flow.label, "edit_url": flow.edit_url, "enabled": flow.enabled,
            "handled_7d": counts.get("forwarded", 0), "failed_7d": counts.get("failed", 0),
            "sent_count": flow.sent_count or 0}


# ---------- setting flows up (our team only) ----------


def _cli(argv: list[str] | None = None) -> None:
    import argparse

    from dotenv import load_dotenv

    from .config import Settings
    from .database import create_tables, make_engine, make_session_factory
    from .security import TokenCipher

    p = argparse.ArgumentParser(prog="python -m app.custom_flows", description="Set up custom flows")
    sub = p.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add", help="Create or update a flow; prints a new secret when one is made")
    add.add_argument("ig_user_id")
    add.add_argument("--label", required=True)
    add.add_argument("--url", help="Where events are forwarded (handler 'forward')")
    add.add_argument("--handler", default="forward")
    add.add_argument("--edit-url", default=None, help="Where the dashboard's 'Edit flow' link goes")
    add.add_argument("--username", default=None, help="Only a reminder of whose account this is")
    add.add_argument("--enable", action="store_true", help="Switch it on now (default: off)")
    for name in ("enable", "disable", "remove", "rotate-secret"):
        sub.add_parser(name).add_argument("ig_user_id")
    sub.add_parser("list")
    args = p.parse_args(argv)

    load_dotenv()
    settings = Settings.from_env()
    engine = make_engine(settings.database_url)
    create_tables(engine)
    cipher = TokenCipher(settings.token_encryption_key)
    with make_session_factory(engine)() as db:
        if args.cmd == "list":
            for f in db.scalars(select(CustomFlow)).all():
                print(f"{f.ig_user_id}  {'on ' if f.enabled else 'off'}  {f.handler:8}  @{f.username or '?'}  {f.label}  {f.url or ''}")
            return
        flow = db.get(CustomFlow, args.ig_user_id)
        if args.cmd == "add":
            created = flow is None
            flow = flow or CustomFlow(ig_user_id=args.ig_user_id, secret_encrypted=cipher.encrypt(new_secret()))
            flow.label, flow.handler = args.label, args.handler
            flow.url = args.url or flow.url
            flow.edit_url = args.edit_url or flow.edit_url
            flow.username = (args.username or flow.username or "").lstrip("@") or None
            flow.enabled = flow.enabled or args.enable
            if flow.handler == "forward" and not flow.url:
                raise SystemExit("A forward flow needs --url")
            db.add(flow)
            db.commit()
            print(f"{'Created' if created else 'Updated'} {flow.label} for {flow.ig_user_id} ({'on' if flow.enabled else 'off'})")
            if created:
                print(f"Secret (shown once; give it to the receiving app): {cipher.decrypt(flow.secret_encrypted)}")
            return
        if flow is None:
            raise SystemExit(f"No custom flow for {args.ig_user_id}")
        if args.cmd in ("enable", "disable"):
            flow.enabled = args.cmd == "enable"
        elif args.cmd == "rotate-secret":
            secret = new_secret()
            flow.secret_encrypted = cipher.encrypt(secret)
            print(f"New secret (shown once): {secret}")
        elif args.cmd == "remove":
            db.delete(flow)
        db.commit()
        print("Done")


if __name__ == "__main__":
    _cli()
