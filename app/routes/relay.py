"""What a custom flow's server calls to answer on Instagram (see custom_flows.py).

The flow's server never holds the Instagram token: it signs each request with the
flow's secret and stilltyping sends on its behalf. Only a few message kinds pass:

    {"ts": <unix seconds>, "action": "message", "recipient": {"id": ...} | {"comment_id": ...},
     "message": {...Send API message: text, quick_replies, attachment...}}
    {"ts": ..., "action": "comment_reply", "comment_id": ..., "text": ...}
    {"ts": ..., "action": "username", "user_id": ...}

Headers: X-Stilltyping-Account: <ig_user_id>, X-Stilltyping-Signature: sha256=<hmac of body>.
"""

import json

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy import update

from .. import custom_flows
from ..deps import get_ctx
from ..instagram import InstagramError
from ..models import Account, CustomFlow
from ..services import AppContext, token_is_dead

router = APIRouter(prefix="/api/relay")

MAX_BODY_BYTES = 16 * 1024


def _error(status: int, detail: str, **extra) -> JSONResponse:
    return JSONResponse({"detail": detail, **extra}, status_code=status)


@router.post("/send")
async def send(request: Request, ctx: AppContext = Depends(get_ctx)):
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return _error(413, "Too large")
    return await run_in_threadpool(_send, ctx, body, request.headers.get(custom_flows.ACCOUNT_HEADER) or "",
                                   request.headers.get(custom_flows.SIGNATURE_HEADER))


def _send(ctx: AppContext, body: bytes, ig_user_id: str, signature: str | None):
    with ctx.sessions() as db:
        flow = custom_flows.active_flow(db, ig_user_id)
        # Same answer for "no such flow" and "bad signature": nothing to learn by probing
        if flow is None or not custom_flows.verify(ctx.cipher.decrypt(flow.secret_encrypted), body, signature):
            return _error(401, "Not allowed")
        req = json.loads(body)
        account = db.get(Account, ig_user_id)
        if account is None or account.token_invalid:
            return _error(409, "This Instagram account needs to be connected again in stilltyping")
        action = req.get("action")
        try:
            token = ctx.cipher.decrypt(account.access_token_encrypted)
            if action == "message":
                recipient, message = req.get("recipient"), req.get("message")
                if not isinstance(recipient, dict) or len(recipient) != 1 or not (
                    recipient.get("id") or recipient.get("comment_id")
                ):
                    return _error(422, 'recipient must be {"id": ...} or {"comment_id": ...}')
                if not isinstance(message, dict) or not message:
                    return _error(422, "message must be a Send API message object")
                result = ctx.ig.send_message(token, ig_user_id, {k: str(v) for k, v in recipient.items()}, message)
            elif action == "comment_reply":
                if not req.get("comment_id") or not req.get("text"):
                    return _error(422, "comment_id and text are required")
                result = ctx.ig.reply_to_comment(token, str(req["comment_id"]), str(req["text"])[:300])
            elif action == "username":
                return {"username": ctx.ig.get_sender_username(token, str(req.get("user_id") or ""))}
            else:
                return _error(422, "action must be message, comment_reply or username")
        except (InstagramError, ValueError) as exc:
            if token_is_dead(exc):
                account.token_invalid = True
                db.commit()
            body = exc.body if isinstance(exc, InstagramError) else {}
            return _error(502, f"Instagram refused it: {exc}", instagram=body)
        db.execute(update(CustomFlow).where(CustomFlow.ig_user_id == ig_user_id)
                   .values(sent_count=CustomFlow.sent_count + 1))
        db.commit()
        return result
