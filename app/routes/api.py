from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..deps import current_account, current_user, get_ctx, get_db, user_account
from ..instagram import InstagramError
from ..matcher import clean_username, parse_keywords, preview
from ..moderation import filter_name
from .. import custom_flows
from ..models import Account, Activity, CustomFlow, PlanInterest, Rule, User, as_utc, utcnow
from ..plan import ACTIVE_AUTOMATIONS, active_automations, replies_this_month, usage
from ..security import analytics_id
from ..services import (
    AppContext,
    account_stats,
    delete_account_data,
    delete_user_data,
    resubscribe_webhooks,
    unhide_comment,
)

router = APIRouter(prefix="/api")


# ---------- Schemas ----------


ANY_NAME = {
    "comments": "Any comment",
    "dms": "Any DM",
    "both": "Any comment or DM",
    "story_replies": "Any story reply",
    "story_mentions": "Story mentions",
}


class RuleIn(BaseModel):
    name: str = Field("", max_length=80)
    media_id: str | None = Field(None, max_length=64)
    media_label: str | None = Field(None, max_length=160)
    media_thumbnail_url: str | None = Field(None, max_length=2000)
    match_type: Literal["contains", "exact", "any"] = "contains"
    applies_to: Literal["comments", "dms", "both", "story_replies", "story_mentions"] = "comments"
    keywords: list[str] | str = []
    dm_message: str = Field("", max_length=1000)
    public_reply: str | None = Field(None, max_length=300)
    enabled: bool = True
    once_per_person: bool = True
    # "reply", or "hide"/"delete" for a spam filter, which catches comments by its keywords
    # and by `catches` (see moderation.py) and needs no DM
    action: Literal["reply", "hide", "delete"] = "reply"
    catches: list[Literal["links", "mentions", "repeats", "blocked"]] = []

    @field_validator("keywords", mode="after")
    @classmethod
    def _keywords(cls, value):
        return parse_keywords(value)

    @field_validator("name", "dm_message", "public_reply", "media_id", mode="after")
    @classmethod
    def _strip(cls, value):
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _check(self):
        if self.action != "reply":
            return self._check_filter()
        self.catches = []
        if self.applies_to == "story_mentions":
            # A mention carries no words to match: every mention is answered
            self.match_type = "any"
            self.keywords = []
        if self.match_type != "any" and not self.keywords:
            raise ValueError("Add at least one keyword")
        if not self.dm_message:
            raise ValueError("The DM message can't be empty")
        self.media_id = self.media_id or None
        # A DM arrives in the inbox, not under a reel, so a rule that answers DMs and is
        # also pinned to one reel could never fire on them. Say so instead of half-working.
        if self.applies_to != "comments" and self.media_id:
            raise ValueError("Only an automation on comments can be limited to one reel")
        if self.applies_to not in ("comments", "both") and self.public_reply:
            raise ValueError("Only comments can get a public reply")
        self.public_reply = self.public_reply or None
        self.name = self.name or (", ".join(self.keywords) if self.keywords else ANY_NAME[self.applies_to])[:80]
        return self

    def _check_filter(self):
        """A spam filter: comments only, caught by words or by what's in them, no DM."""
        self.applies_to = "comments"
        self.match_type = "contains"
        self.catches = list(dict.fromkeys(self.catches))
        if not self.keywords and not self.catches:
            raise ValueError("Add a word, or pick something to catch")
        self.dm_message = ""
        self.public_reply = None
        self.once_per_person = False
        self.media_id = self.media_id or None
        self.name = self.name or filter_name(self.action, self.keywords, self.catches)
        return self


class RuleOut(BaseModel):
    id: str
    name: str
    media_id: str | None
    media_label: str | None
    media_thumbnail_url: str | None
    match_type: str
    applies_to: str
    keywords: list[str]
    dm_message: str
    public_reply: str | None
    enabled: bool
    once_per_person: bool
    action: str = "reply"
    catches: list[str] = []
    sent_count: int
    created_at: datetime

    model_config = {"from_attributes": True}


COOLDOWNS = (0, 10, 60, 1440, 10080)


class SafetyIn(BaseModel):
    """Reply limits for the whole account. (Spam comments are handled by spam filter
    automations.)"""

    reply_cooldown_minutes: int = 0
    blocked_words: list[str] | str = []
    blocked_users: list[str] | str = []

    @field_validator("reply_cooldown_minutes")
    @classmethod
    def _cooldown(cls, value):
        if value not in COOLDOWNS:
            raise ValueError(f"Pick one of {', '.join(map(str, COOLDOWNS))} minutes")
        return value

    @field_validator("blocked_words", mode="after")
    @classmethod
    def _words(cls, value):
        words = parse_keywords(value)
        if len(words) > 200:
            raise ValueError("Up to 200 words")
        return words

    @field_validator("blocked_users", mode="after")
    @classmethod
    def _users(cls, value):
        items = value.replace(chr(10), ",").split(",") if isinstance(value, str) else value
        seen: dict[str, None] = {}
        for item in items:
            name = clean_username(item)
            if name:
                if len(name) > 30 or not all(c.isalnum() or c in "._" for c in name):
                    raise ValueError(f"@{name} isn't an Instagram username")
                seen.setdefault(name, None)
        if len(seen) > 200:
            raise ValueError("Up to 200 blocked usernames")
        return list(seen)


def _safety(account: Account) -> dict:
    return {
        "reply_cooldown_minutes": account.reply_cooldown_minutes or 0,
        "blocked_words": list(account.blocked_words or []),
        "blocked_users": list(account.blocked_users or []),
    }


class EnabledIn(BaseModel):
    enabled: bool


class PlanInterestIn(BaseModel):
    replies_wanted: Literal["3000", "5000", "10000", "more"]
    note: str | None = Field(None, max_length=500)


class TestCommentIn(BaseModel):
    text: str = Field(..., max_length=2200)
    media_id: str | None = None
    username: str | None = Field("your_follower", max_length=64)
    source: Literal["comment", "dm", "story", "mention"] = "comment"

    @model_validator(mode="after")
    def _no_media_on_dms(self):
        if self.source != "comment":
            self.media_id = None
        return self


class ActivityOut(BaseModel):
    id: int
    rule_id: str | None
    rule_name: str | None
    comment_id: str
    message_id: str | None
    sender_id: str | None
    source: str
    media_id: str | None
    username: str | None
    comment_text: str | None
    status: str
    error: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------- Account ----------


def _me(db: Session, account: Account, secret: str = "", base_url: str = "") -> dict:
    return {
        "ig_user_id": account.ig_user_id,
        # Product analytics identifies people by this, never by the Instagram id
        "analytics_id": analytics_id(secret, account.ig_user_id),
        "username": account.username,
        "name": account.name,
        "profile_picture_url": account.profile_picture_url,
        "token_expires_at": as_utc(account.token_expires_at),
        "webhook_subscribed": account.webhook_subscribed,
        "webhook_error": account.webhook_error,
        "token_invalid": account.token_invalid,
        "stats": account_stats(db, account.ig_user_id),
        "plan": usage(db, account, base_url),
        "safety": _safety(account),
        # Set up by our team for accounts run by code (custom_flows.py); null for everyone else
        "custom_flow": _custom_flow(db, account),
    }


def _custom_flow(db: Session, account: Account) -> dict | None:
    flow = db.get(CustomFlow, account.ig_user_id)
    return custom_flows.summary(db, flow) if flow else None


def _user(user: User, secret: str = "") -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "picture_url": user.picture_url,
        # The same one-way hash _me uses, over the user id instead of the Instagram one.
        # Analytics identifies a person from the moment they sign in, which is before any
        # Instagram account exists, and keeps identifying them by this afterwards.
        "analytics_id": analytics_id(secret, user.id),
    }


@router.get("/session")
def session(db: Session = Depends(get_db), user: User = Depends(current_user), ctx: AppContext = Depends(get_ctx)):
    """Who is signed in, and their Instagram account once it is connected (else null)."""
    account = user_account(db, user)
    return {
        "user": _user(user, ctx.settings.session_secret),
        "account": _me(db, account, ctx.settings.session_secret, ctx.settings.base_url) if account else None,
    }


@router.get("/me")
def me(
    db: Session = Depends(get_db),
    account: Account = Depends(current_account),
    ctx: AppContext = Depends(get_ctx),
):
    return _me(db, account, ctx.settings.session_secret, ctx.settings.base_url)


@router.post("/account/resubscribe")
def resubscribe(
    db: Session = Depends(get_db),
    account: Account = Depends(current_account),
    ctx: AppContext = Depends(get_ctx),
):
    resubscribe_webhooks(ctx, account.ig_user_id)
    db.refresh(account)
    return _me(db, account, ctx.settings.session_secret, ctx.settings.base_url)


@router.put("/account/safety")
def update_safety(
    body: SafetyIn,
    db: Session = Depends(get_db),
    account: Account = Depends(current_account),
    ctx: AppContext = Depends(get_ctx),
):
    """Spam control for every automation: a cooldown per person, blocked words and users."""
    # Only what was sent: saving the reply settings leaves moderation as it was, and back
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(account, field, value)
    db.commit()
    return _me(db, account, ctx.settings.session_secret, ctx.settings.base_url)


@router.delete("/account", status_code=204)
def delete_account(request: Request, user: User = Depends(current_user), ctx: AppContext = Depends(get_ctx)):
    """Deletes the person: their sign-in, every Instagram account they connected, all of it."""
    delete_user_data(ctx, user.id)
    request.session.clear()
    return Response(status_code=204)


@router.delete("/instagram", status_code=204)
def disconnect_instagram(account: Account = Depends(current_account), ctx: AppContext = Depends(get_ctx)):
    """Disconnects Instagram and deletes its automations and log. The sign-in stays."""
    delete_account_data(ctx, account.ig_user_id)
    return Response(status_code=204)


class CustomFlowIn(BaseModel):
    enabled: bool


@router.patch("/custom-flow")
def update_custom_flow(body: CustomFlowIn, db: Session = Depends(get_db), account: Account = Depends(current_account)):
    """Switch the account's custom flow on or off. Off, its automations answer instead.
    Only switching: the flow itself is set up by our team (python -m app.custom_flows)."""
    flow = db.get(CustomFlow, account.ig_user_id)
    if flow is None:
        raise HTTPException(status_code=404, detail="This account has no custom flow")
    flow.enabled = body.enabled
    db.commit()
    return custom_flows.summary(db, flow)


@router.post("/plan/interest", status_code=204)
def plan_interest(
    body: PlanInterestIn,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
    account: Account = Depends(current_account),
):
    """The answer to "Need more replies?". One per person; a second answer replaces it."""
    row = db.get(PlanInterest, user.id) or PlanInterest(user_id=user.id)
    row.replies_wanted = body.replies_wanted
    row.note = (body.note or "").strip() or None
    row.replies_used = replies_this_month(db, account.ig_user_id)
    row.created_at = utcnow()
    db.add(row)
    db.commit()
    return Response(status_code=204)


@router.get("/media")
def media(account: Account = Depends(current_account), ctx: AppContext = Depends(get_ctx)):
    try:
        return ctx.ig.list_media(ctx.cipher.decrypt(account.access_token_encrypted), account.ig_user_id)
    except (InstagramError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"Could not load your reels: {exc}") from exc


# ---------- Rules ----------


def _rules(db: Session, ig_user_id: str) -> list[Rule]:
    return list(db.scalars(select(Rule).where(Rule.ig_user_id == ig_user_id).order_by(Rule.created_at)))


def _get_rule(db: Session, account: Account, rule_id: str) -> Rule:
    rule = db.get(Rule, rule_id)
    if rule is None or rule.ig_user_id != account.ig_user_id:
        raise HTTPException(status_code=404, detail="Automation not found")
    return rule


def _check_room(db: Session, account: Account) -> None:
    if active_automations(db, account.ig_user_id) >= ACTIVE_AUTOMATIONS:
        raise HTTPException(
            status_code=409,
            detail="You've switched on a lot of automations. To run more, email support@stilltyping.in and we'll raise it for you.",
        )


@router.get("/rules", response_model=list[RuleOut])
def list_rules(db: Session = Depends(get_db), account: Account = Depends(current_account)):
    return _rules(db, account.ig_user_id)


@router.post("/rules", response_model=RuleOut, status_code=201)
def create_rule(body: RuleIn, db: Session = Depends(get_db), account: Account = Depends(current_account)):
    if body.enabled:
        _check_room(db, account)
    rule = Rule(ig_user_id=account.ig_user_id, **body.model_dump())
    db.add(rule)
    db.commit()
    return rule


@router.put("/rules/{rule_id}", response_model=RuleOut)
def update_rule(
    rule_id: str, body: RuleIn, db: Session = Depends(get_db), account: Account = Depends(current_account)
):
    rule = _get_rule(db, account, rule_id)
    if body.enabled and not rule.enabled:
        _check_room(db, account)
    for key, value in body.model_dump().items():
        setattr(rule, key, value)
    db.commit()
    return rule


@router.patch("/rules/{rule_id}", response_model=RuleOut)
def toggle_rule(
    rule_id: str, body: EnabledIn, db: Session = Depends(get_db), account: Account = Depends(current_account)
):
    rule = _get_rule(db, account, rule_id)
    if body.enabled and not rule.enabled:
        _check_room(db, account)
    rule.enabled = body.enabled
    db.commit()
    return rule


@router.delete("/rules/{rule_id}", status_code=204)
def delete_rule(rule_id: str, db: Session = Depends(get_db), account: Account = Depends(current_account)):
    db.delete(_get_rule(db, account, rule_id))
    db.commit()
    return Response(status_code=204)


@router.post("/rules/test")
def test_comment(body: TestCommentIn, db: Session = Depends(get_db), account: Account = Depends(current_account)):
    """Dry run: which automation would answer this, and with what DM. Sends nothing."""
    result = preview(
        _rules(db, account.ig_user_id), body.media_id, body.text, body.username, body.source
    )
    return {
        "matched": result.rule is not None,
        "rule": RuleOut.model_validate(result.rule) if result.rule else None,
        "dm": result.dm,
        "public_reply": result.public_reply,
    }


# ---------- Activity ----------


@router.post("/activity/{activity_id}/unhide", response_model=ActivityOut)
def unhide(activity_id: int, account: Account = Depends(current_account), ctx: AppContext = Depends(get_ctx)):
    """Show a comment that moderation hid, again."""
    try:
        entry = unhide_comment(ctx, account.ig_user_id, activity_id)
    except InstagramError as exc:
        raise HTTPException(status_code=502, detail=f"Instagram didn't unhide it: {exc}") from exc
    if entry is None:
        raise HTTPException(status_code=404, detail="No hidden comment with that id")
    return entry


@router.get("/activity", response_model=list[ActivityOut])
def activity(limit: int = 50, db: Session = Depends(get_db), account: Account = Depends(current_account)):
    limit = max(1, min(limit, 200))
    return list(
        db.scalars(
            select(Activity)
            .where(Activity.ig_user_id == account.ig_user_id)
            .order_by(Activity.created_at.desc(), Activity.id.desc())
            .limit(limit)
        )
    )
