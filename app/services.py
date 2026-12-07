import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from . import custom_flows
from .config import Settings
from .google import GoogleClient
from .instagram import InstagramClient, InstagramError, is_auth_error
from .matcher import clean_username, contains_blocked_word, find_matching_rule, render_message
from .moderation import Verdict, find_filter, is_filter, legacy_filter, repeat_key
from .plan import allowance, mark_referral_qualified
from .models import (
    INSTAGRAM_ACCOUNTS_PER_USER,
    Account,
    Activity,
    CustomFlow,
    ProcessedComment,
    ProcessedMessage,
    RecentComment,
    Rule,
    User,
    as_utc,
    utcnow,
)
from .security import TokenCipher

log = logging.getLogger("reeldm")

PROCESSED_COMMENT_TTL = timedelta(days=8)  # private replies are only allowed for 7 days
PROCESSED_MESSAGE_TTL = timedelta(days=2)
RECENT_COMMENT_TTL = timedelta(days=2)
REPEAT_WINDOW = timedelta(hours=24)  # a DM can only be answered inside a 24-hour window
# One person asking three things in a row shouldn't get three automatic DMs. This holds
# for every source (comments, DMs, stories), on top of each account's own cooldown.
REPLIES_PER_PERSON_PER_HOUR = 3
DM_REPLIES_PER_SENDER_PER_HOUR = REPLIES_PER_PERSON_PER_HOUR  # the old name, kept for imports
ACTIVITY_RETENTION = timedelta(days=90)
REFRESH_WHEN_EXPIRING_WITHIN = timedelta(days=10)


def token_is_dead(exc: Exception) -> bool:
    """Whether this failure means the stored token is beyond saving.

    Either Instagram rejected it, or it no longer decrypts — in both cases every later
    call fails the same way until the person logs in again.
    """
    return isinstance(exc, ValueError) or (isinstance(exc, InstagramError) and is_auth_error(exc))


@dataclass
class AppContext:
    settings: Settings
    sessions: sessionmaker[Session]
    ig: InstagramClient
    cipher: TokenCipher
    google: GoogleClient
    # Outgoing calls that aren't Instagram's or Google's (custom flows forwarding events)
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=custom_flows.FORWARD_TIMEOUT_SECONDS))


class ConnectRefused(Exception):
    """An Instagram login that worked, but may not be attached to this person."""


def mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:2]}{'•' * max(1, len(name) - 2)}@{domain}"


def sign_in_with_google(ctx: AppContext, profile: dict, referral_code: str | None = None) -> User:
    """Finds or creates the person behind a Google sign-in.

    Matched on Google's stable id first. An email match links a Google id to a row that
    has none yet; a row already tied to a different Google id is never taken over.
    """
    with ctx.sessions() as db:
        user = db.scalar(select(User).where(User.google_sub == profile["sub"]))
        if user is None:
            by_email = db.scalar(select(User).where(User.email == profile["email"]))
            if by_email is not None and by_email.google_sub not in (None, profile["sub"]):
                raise ConnectRefused("That email already belongs to a different Google account.")
            if by_email is None:
                user = User(email=profile["email"], created_at=utcnow())
                # Only someone brand new can arrive "invited"; never yourself.
                inviter = (
                    db.scalar(select(User).where(User.referral_code == referral_code.strip().upper()))
                    if referral_code
                    else None
                )
                user.referred_by = inviter.id if inviter else None
            else:
                user = by_email
            user.google_sub = profile["sub"]
        user.email = profile["email"]
        user.name = profile.get("name")
        user.picture_url = profile.get("picture")
        user.last_login_at = utcnow()
        db.add(user)
        db.commit()
        return user


def held_back(
    db: Session, account: Account, rule: Rule, sender_id: str, username: str | None, text: str
) -> str | None:
    """Spam control: why this person shouldn't get an automatic reply right now, or None.

    Checked after an automation matched, so the reason can be shown in the activity log.
    """
    if username and clean_username(username) in {clean_username(u) for u in account.blocked_users or []}:
        return f"@{clean_username(username)} is on your blocked list"
    word = contains_blocked_word(text, account.blocked_words or [])
    if word:
        return f"Contains a blocked word: {word}"
    if not sender_id:
        return None  # nothing to recognise them by again

    answered = (
        select(Activity.created_at)
        .where(
            Activity.ig_user_id == account.ig_user_id,
            Activity.sender_id == sender_id,
            Activity.status.in_(("sent", "failed")),
        )
        .order_by(Activity.created_at.desc())
    )
    if rule.once_per_person and db.scalar(
        select(func.count()).select_from(
            answered.where(Activity.rule_id == rule.id, Activity.status == "sent").subquery()
        )
    ):
        return "Already sent this automation to them once"
    last = as_utc(db.scalar(answered.limit(1)))
    cooldown = account.reply_cooldown_minutes or 0
    if cooldown and last and last > utcnow() - timedelta(minutes=cooldown):
        return f"Replied to them in the last {_minutes(cooldown)}"
    recent = db.scalar(
        select(func.count()).select_from(
            answered.where(Activity.created_at >= utcnow() - timedelta(hours=1)).subquery()
        )
    )
    if (recent or 0) >= REPLIES_PER_PERSON_PER_HOUR:
        return f"Already replied to them {REPLIES_PER_PERSON_PER_HOUR} times this hour"
    return None


def _minutes(value: int) -> str:
    if value % 1440 == 0:
        days = value // 1440
        return "day" if days == 1 else f"{days} days"
    if value % 60 == 0:
        hours = value // 60
        return "hour" if hours == 1 else f"{hours} hours"
    return f"{value} minutes"


def handle_comment(ctx: AppContext, ig_user_id: str, comment: dict) -> None:
    """Called for every "comments" webhook event. DMs the commenter if a rule matches."""
    comment_id = str(comment.get("id") or "")
    commenter = comment.get("from") or {}
    commenter_id = str(commenter.get("id") or "")
    media_id = (comment.get("media") or {}).get("id")
    text = comment.get("text") or ""
    if not comment_id:
        return
    # Ignore the creator's own comments, including the public "check your DMs" replies we post
    if commenter_id == ig_user_id:
        return

    with ctx.sessions() as db:
        account = db.get(Account, ig_user_id)
        if account is None:
            return
        rules = db.scalars(select(Rule).where(Rule.ig_user_id == ig_user_id)).all()
        # Spam filters first: a comment that gets hidden or deleted is never answered
        verdict = moderate(db, account, list(rules), comment_id, media_id, commenter_id, commenter.get("username"), text)
        if verdict:
            act_on_comment(ctx, db, account, comment_id, media_id, commenter, text, verdict)
            return
        flow = custom_flows.active_flow(db, ig_user_id)
        if flow is not None:
            # A custom flow answers this account instead of its automations
            custom_flows.take_comment(ctx, db, account, flow, comment)
            return
        rule = find_matching_rule(rules, media_id, text)
        if rule is None:
            return
        if allowance(db, account).stopped:
            # Past the monthly limit and its grace replies. Nothing is claimed, so
            # nothing is recorded as answered; the dashboard shows the meter as full.
            log.info("Monthly reply limit reached for %s", ig_user_id)
            return

        # Meta can deliver the same event more than once; the primary key makes sure we DM once
        try:
            db.add(ProcessedComment(comment_id=comment_id, ig_user_id=ig_user_id))
            db.commit()
        except IntegrityError:
            db.rollback()
            return

        username = commenter.get("username")
        activity = Activity(
            ig_user_id=ig_user_id,
            rule_id=rule.id,
            rule_name=rule.name,
            comment_id=comment_id,
            media_id=media_id,
            username=username,
            sender_id=commenter_id or None,
            comment_text=text[:2000],
        )
        reason = held_back(db, account, rule, commenter_id, username, text)
        if reason:
            activity.status = "skipped"
            activity.error = reason
            db.add(activity)
            db.commit()
            return
        try:
            token = ctx.cipher.decrypt(account.access_token_encrypted)
            ctx.ig.send_private_reply(token, ig_user_id, comment_id, render_message(rule.dm_message, username))
            activity.status = "sent"
            db.execute(update(Rule).where(Rule.id == rule.id).values(sent_count=Rule.sent_count + 1))
            mark_referral_qualified(db, account)
            if rule.public_reply:
                try:
                    ctx.ig.reply_to_comment(token, comment_id, render_message(rule.public_reply, username))
                except InstagramError as exc:
                    activity.error = f"DM sent, but the public reply failed: {exc}"
        except (InstagramError, ValueError) as exc:
            log.warning("DM for comment %s failed: %s", comment_id, exc)
            activity.status = "failed"
            activity.error = str(exc)
            account.token_invalid = token_is_dead(exc)
        db.add(activity)
        db.commit()


def moderate(
    db: Session,
    account: Account,
    rules: list[Rule],
    comment_id: str,
    media_id: str | None,
    commenter_id: str,
    username: str | None,
    text: str,
) -> Verdict | None:
    """The spam filter that hides or deletes this comment, if any. Also remembers the
    comment when a filter looks for repeats."""
    filters = [r for r in rules if r.enabled and is_filter(r)]
    if not filters:
        return None
    is_repeat = False
    # A redelivered comment was already judged; it isn't a repeat of the ones after it
    wants_repeats = any("repeats" in (r.catches or []) for r in filters)
    if wants_repeats and commenter_id and db.get(RecentComment, comment_id) is None:
        key = repeat_key(text)
        is_repeat = bool(
            db.scalar(
                select(func.count())
                .select_from(RecentComment)
                .where(
                    RecentComment.ig_user_id == account.ig_user_id,
                    RecentComment.commenter_id == commenter_id,
                    RecentComment.text_key == key,
                    RecentComment.comment_id != comment_id,
                    RecentComment.created_at >= utcnow() - REPEAT_WINDOW,
                )
            )
        )
        try:
            db.add(RecentComment(comment_id=comment_id, ig_user_id=account.ig_user_id, commenter_id=commenter_id, text_key=key))
            db.commit()
        except IntegrityError:
            db.rollback()  # delivered twice at the same moment
    return find_filter(filters, media_id, text, username, is_repeat, account.blocked_users or [])


def act_on_comment(
    ctx: AppContext,
    db: Session,
    account: Account,
    comment_id: str,
    media_id: str | None,
    commenter: dict,
    text: str,
    verdict: Verdict,
) -> None:
    """Hide or delete a comment, once, and log it."""
    try:
        db.add(ProcessedComment(comment_id=comment_id, ig_user_id=account.ig_user_id))
        db.commit()
    except IntegrityError:
        db.rollback()
        return  # Meta delivered it twice; it was handled the first time
    activity = Activity(
        ig_user_id=account.ig_user_id,
        comment_id=comment_id,
        media_id=media_id,
        username=commenter.get("username"),
        sender_id=str(commenter.get("id") or "") or None,
        comment_text=text[:2000],
        error=verdict.reason,
        rule_id=verdict.rule.id if verdict.rule else None,
        rule_name=verdict.rule.name if verdict.rule else None,
    )
    try:
        token = ctx.cipher.decrypt(account.access_token_encrypted)
        if verdict.action == "delete":
            ctx.ig.delete_comment(token, comment_id)
            activity.status = "deleted"
        else:
            ctx.ig.hide_comment(token, comment_id)
            activity.status = "hidden"
        if verdict.rule is not None:
            verdict.rule.sent_count = (verdict.rule.sent_count or 0) + 1
    except (InstagramError, ValueError) as exc:
        log.warning("Could not %s comment %s: %s", verdict.action, comment_id, exc)
        activity.status = "failed"
        activity.error = f"Could not {verdict.action} this comment ({verdict.reason}): {exc}"
        account.token_invalid = token_is_dead(exc)
    db.add(activity)
    db.commit()


def move_account_moderation_to_filters(ctx: AppContext) -> int:
    """The first release kept comment moderation per account; now it's a spam filter
    automation. Turns any such settings into one filter on all reels, once."""
    moved = 0
    with ctx.sessions() as db:
        for account in db.scalars(select(Account)).all():
            spec = legacy_filter(account)
            if spec is None:
                continue
            db.add(
                Rule(
                    ig_user_id=account.ig_user_id,
                    name=spec["name"],
                    action=spec["action"],
                    keywords=spec["keywords"],
                    catches=spec["catches"],
                    match_type="contains",
                    applies_to="comments",
                    dm_message="",
                    enabled=True,
                    once_per_person=False,
                )
            )
            account.moderation_words = []
            account.hide_links = account.hide_mention_spam = account.hide_repeats = account.hide_blocked_users = False
            moved += 1
        db.commit()
    return moved


def unhide_comment(ctx: AppContext, ig_user_id: str, activity_id: int) -> Activity | None:
    """Undo a hide from the activity log. Returns the updated entry, or None if not found."""
    with ctx.sessions() as db:
        entry = db.get(Activity, activity_id)
        if entry is None or entry.ig_user_id != ig_user_id or entry.status != "hidden":
            return None
        account = db.get(Account, ig_user_id)
        ctx.ig.hide_comment(ctx.cipher.decrypt(account.access_token_encrypted), entry.comment_id, hide=False)
        entry.status = "unhidden"
        db.commit()
        db.refresh(entry)
        return entry


def message_source(message: dict) -> str:
    """"story" for a reply to one of your stories, "mention" when someone mentions you in
    their story, otherwise "dm". All three arrive as "messages" webhook events."""
    if (message.get("reply_to") or {}).get("story"):
        return "story"
    for attachment in message.get("attachments") or []:
        if isinstance(attachment, dict) and attachment.get("type") == "story_mention":
            return "mention"
    return "dm"


MENTION_TEXT = "Mentioned you in their story"


def handle_message(ctx: AppContext, ig_user_id: str, event: dict) -> None:
    """Called for every "messages" webhook event: DMs, story replies and story mentions.
    Replies if an automation listening there matches."""
    message = event.get("message") or {}
    message_id = str(message.get("mid") or "")
    sender_id = str((event.get("sender") or {}).get("id") or "")
    text = message.get("text") or ""

    # Meta echoes our own outgoing DMs back to this webhook. Answering one would have the
    # automation reply to itself, match again, and loop until the rate limit stops it, so
    # echoes are dropped before any other work happens.
    if message.get("is_echo") or sender_id == ig_user_id:
        return

    with ctx.sessions() as db:
        flow = custom_flows.active_flow(db, ig_user_id)
        account = db.get(Account, ig_user_id) if flow is not None else None
        if flow is not None and account is not None:
            # Before the text-only checks below: a flow also needs button taps (postbacks),
            # DM-link opens (referrals) and photos, which automations ignore.
            custom_flows.take_message(ctx, db, account, flow, event, message_source(message))
            return
    if not message_id or not sender_id:
        return  # read receipts, delivery reports and reactions carry no message
    source = message_source(message)
    if source != "mention" and not text:
        return  # stickers and photos have no text to match a keyword on

    with ctx.sessions() as db:
        account = db.get(Account, ig_user_id)
        if account is None:
            return
        rules = db.scalars(select(Rule).where(Rule.ig_user_id == ig_user_id)).all()
        rule = find_matching_rule(rules, None, text, source=source)
        if rule is None and source == "story":
            # A story reply lands in the DM inbox, so DM automations answer it when no
            # story automation does (as they did before story automations existed).
            rule = find_matching_rule(rules, None, text, source="dm")
        if rule is None:
            return
        if allowance(db, account).stopped:
            # Past the monthly limit and its grace replies. Nothing is claimed, so
            # nothing is recorded as answered; the dashboard shows the meter as full.
            log.info("Monthly reply limit reached for %s", ig_user_id)
            return

        # Meta can deliver the same event more than once; the primary key makes sure we reply once
        try:
            db.add(ProcessedMessage(message_id=message_id, ig_user_id=ig_user_id))
            db.commit()
        except IntegrityError:
            db.rollback()
            return

        activity = Activity(
            ig_user_id=ig_user_id,
            rule_id=rule.id,
            rule_name=rule.name,
            source=source,
            comment_id="",  # there is no comment; the message id is kept separately
            message_id=message_id,
            sender_id=sender_id,
            comment_text=(text or MENTION_TEXT)[:2000],
        )
        try:
            token = ctx.cipher.decrypt(account.access_token_encrypted)
            # The webhook only carries the sender's ID, so {username} needs a lookup
            username = ctx.ig.get_sender_username(token, sender_id)
            activity.username = username
            reason = held_back(db, account, rule, sender_id, username, text)
            if reason:
                activity.status = "skipped"
                activity.error = reason
            else:
                ctx.ig.send_direct_message(token, ig_user_id, sender_id, render_message(rule.dm_message, username))
                activity.status = "sent"
                db.execute(update(Rule).where(Rule.id == rule.id).values(sent_count=Rule.sent_count + 1))
                mark_referral_qualified(db, account)
        except (InstagramError, ValueError) as exc:
            log.warning("DM reply to %s failed: %s", sender_id, exc)
            activity.status = "failed"
            activity.error = str(exc)
            account.token_invalid = token_is_dead(exc)
        db.add(activity)
        db.commit()


def check_can_connect(db: Session, user_id: str, ig_user_id: str, username: str) -> None:
    """Refuses an Instagram account that belongs to someone else, or one over the plan."""
    existing = db.get(Account, ig_user_id)
    if existing is not None and existing.user_id not in (None, user_id):
        owner = db.get(User, existing.user_id)
        who = f" ({mask_email(owner.email)})" if owner else ""
        raise ConnectRefused(
            f"@{username} is already connected to another stilltyping sign-in{who}. "
            "Sign in with that Google account instead."
        )
    others = db.scalars(
        select(Account).where(Account.user_id == user_id, Account.ig_user_id != ig_user_id)
    ).all()
    if len(others) >= INSTAGRAM_ACCOUNTS_PER_USER:
        names = ", ".join(f"@{a.username}" for a in others)
        raise ConnectRefused(
            f"The free plan connects one Instagram account, and {names} is already connected. "
            "Disconnect it first to switch."
        )


def connect_account(ctx: AppContext, code: str, user_id: str) -> Account:
    """Finishes Instagram login: code -> long-lived token -> profile -> webhook subscription,
    and attaches the account to the signed-in person."""
    short = ctx.ig.exchange_code(code)
    long = ctx.ig.get_long_lived_token(short["access_token"])
    token = long["access_token"]
    profile = ctx.ig.get_profile(token)
    ig_user_id = str(profile.get("user_id") or profile["id"])
    # The account is discovered by probing several Graph edges, so record which identity
    # came back. Never log the token itself.
    log.info("Instagram login resolved @%s (%s)", profile.get("username"), ig_user_id)

    # Before anything is stored or subscribed: is this person allowed this account?
    with ctx.sessions() as db:
        check_can_connect(db, user_id, ig_user_id, profile.get("username") or ig_user_id)

    webhook_error = None
    with ctx.sessions() as db:
        fields = webhook_fields(ctx, db, ig_user_id)
    try:
        subscribe(ctx, token, ig_user_id, fields)
    except InstagramError as exc:
        log.warning("Webhook subscription failed for %s: %s", profile.get("username"), exc)
        webhook_error = str(exc)

    with ctx.sessions() as db:
        account = db.get(Account, ig_user_id) or Account(ig_user_id=ig_user_id, connected_at=utcnow())
        app_scoped = str(profile.get("id") or "") or None
        account.app_scoped_id = app_scoped if app_scoped != ig_user_id else None
        account.username = profile.get("username") or ""
        account.name = profile.get("name")
        account.profile_picture_url = profile.get("profile_picture_url")
        account.account_type = profile.get("account_type")
        account.access_token_encrypted = ctx.cipher.encrypt(token)
        expires_in = int(long.get("expires_in") or 0)
        # expires_in 0 means a system-user token, which never expires
        account.token_expires_at = utcnow() + timedelta(seconds=expires_in or 100 * 365 * 24 * 3600)
        account.webhook_subscribed = webhook_error is None
        account.webhook_error = webhook_error
        account.subscribed_fields = fields if webhook_error is None else ""
        account.token_invalid = False  # this token is brand new, whatever the old one did
        account.user_id = user_id
        db.add(account)
        db.commit()
        return account


def webhook_fields(ctx: AppContext, db: Session, ig_user_id: str) -> str:
    """What this account should be subscribed to: more for an account with a custom flow."""
    return custom_flows.FLOW_WEBHOOK_FIELDS if db.get(CustomFlow, ig_user_id) else ctx.ig.WEBHOOK_FIELDS


def subscribe(ctx: AppContext, token: str, ig_user_id: str, fields: str) -> None:
    if fields == ctx.ig.WEBHOOK_FIELDS:
        ctx.ig.subscribe_to_webhooks(token, ig_user_id)
    else:
        ctx.ig.subscribe_to_webhooks(token, ig_user_id, fields=fields)


def resubscribe_webhooks(ctx: AppContext, ig_user_id: str) -> Account:
    with ctx.sessions() as db:
        account = db.get(Account, ig_user_id)
        fields = webhook_fields(ctx, db, ig_user_id)
        try:
            subscribe(ctx, ctx.cipher.decrypt(account.access_token_encrypted), ig_user_id, fields)
            account.webhook_subscribed, account.webhook_error = True, None
            account.subscribed_fields = fields
            account.token_invalid = False
        except (InstagramError, ValueError) as exc:
            account.webhook_subscribed, account.webhook_error = False, str(exc)
            account.token_invalid = token_is_dead(exc)
        db.commit()
        return account


def resubscribe_outdated_accounts(ctx: AppContext) -> int:
    """Subscribe accounts whose webhook fields are behind the current list.

    Subscribing only happens at login, so adding a field reaches the accounts that log in
    afterwards and nobody else. The stragglers look healthy on the dashboard — they are
    subscribed, just to the old list — and have no control that would fix it, so this
    closes the gap for them without anyone having to do anything.
    """
    updated = 0
    with ctx.sessions() as db:
        # Per account: one with a custom flow (added or removed since) wants a different list
        flows = set(db.scalars(select(CustomFlow.ig_user_id)))
        stale = [
            a for a in db.scalars(select(Account)).all()
            if (a.subscribed_fields or "")
            != (custom_flows.FLOW_WEBHOOK_FIELDS if a.ig_user_id in flows else ctx.ig.WEBHOOK_FIELDS)
        ]
        for account in stale:
            fields = custom_flows.FLOW_WEBHOOK_FIELDS if account.ig_user_id in flows else ctx.ig.WEBHOOK_FIELDS
            try:
                subscribe(ctx, ctx.cipher.decrypt(account.access_token_encrypted), account.ig_user_id, fields)
            except (InstagramError, ValueError) as exc:
                # Leave the stored value behind, so the next run tries this account again
                log.warning("Could not update webhook fields for @%s: %s", account.username, exc)
                account.token_invalid = token_is_dead(exc)
                continue
            account.subscribed_fields = fields
            updated += 1
        db.commit()
    return updated


def delete_account_data(ctx: AppContext, user_id: str) -> bool:
    """Removes everything stored for an account (logout + delete, or Meta data-deletion request)."""
    with ctx.sessions() as db:
        accounts = db.scalars(
            select(Account).where(or_(Account.ig_user_id == user_id, Account.app_scoped_id == user_id))
        ).all()
        for account in accounts:
            db.execute(delete(ProcessedComment).where(ProcessedComment.ig_user_id == account.ig_user_id))
            db.execute(delete(ProcessedMessage).where(ProcessedMessage.ig_user_id == account.ig_user_id))
            db.execute(delete(RecentComment).where(RecentComment.ig_user_id == account.ig_user_id))
            db.execute(delete(Activity).where(Activity.ig_user_id == account.ig_user_id))
            db.execute(delete(Rule).where(Rule.ig_user_id == account.ig_user_id))
            db.delete(account)
        db.commit()
        return bool(accounts)


def delete_user_data(ctx: AppContext, user_id: str) -> None:
    """Removes a person entirely: every Instagram account they connected, then them."""
    with ctx.sessions() as db:
        ig_ids = list(db.scalars(select(Account.ig_user_id).where(Account.user_id == user_id)))
    for ig_user_id in ig_ids:
        delete_account_data(ctx, ig_user_id)
    with ctx.sessions() as db:
        db.execute(delete(User).where(User.id == user_id))
        db.commit()


def account_stats(db: Session, ig_user_id: str) -> dict:
    week_ago = utcnow() - timedelta(days=7)
    total = db.scalar(select(func.coalesce(func.sum(Rule.sent_count), 0)).where(Rule.ig_user_id == ig_user_id))
    rows = db.execute(
        select(Activity.status, func.count())
        .where(Activity.ig_user_id == ig_user_id, Activity.created_at >= week_ago)
        .group_by(Activity.status)
    ).all()
    by_status = {status: count for status, count in rows}
    return {
        "total_sent": int(total or 0),
        "sent_7d": by_status.get("sent", 0),
        "failed_7d": by_status.get("failed", 0),
        "moderated_7d": by_status.get("hidden", 0) + by_status.get("deleted", 0),
    }


def refresh_expiring_tokens(ctx: AppContext, now: datetime | None = None) -> int:
    """Long-lived tokens last 60 days; refresh any that expire within 10 days."""
    now = now or utcnow()
    refreshed = 0
    with ctx.sessions() as db:
        accounts = db.scalars(
            select(Account).where(Account.token_expires_at < now + REFRESH_WHEN_EXPIRING_WITHIN)
        ).all()
        for account in accounts:
            if as_utc(account.token_expires_at) <= now:
                continue  # already expired; the user has to log in again
            try:
                fresh = ctx.ig.refresh_token(ctx.cipher.decrypt(account.access_token_encrypted))
            except (InstagramError, ValueError) as exc:
                log.warning("Token refresh failed for @%s: %s", account.username, exc)
                account.token_invalid = token_is_dead(exc)
                continue
            account.access_token_encrypted = ctx.cipher.encrypt(fresh["access_token"])
            expires_in = int(fresh.get("expires_in") or 0)
            # expires_in 0 means a system-user token, which never expires
            account.token_expires_at = now + timedelta(seconds=expires_in or 100 * 365 * 24 * 3600)
            refreshed += 1
        db.commit()
    return refreshed


def cleanup_old_rows(ctx: AppContext, now: datetime | None = None) -> None:
    """Keeps the free-tier database small."""
    now = now or datetime.now(timezone.utc)
    with ctx.sessions() as db:
        db.execute(delete(ProcessedComment).where(ProcessedComment.created_at < now - PROCESSED_COMMENT_TTL))
        db.execute(delete(ProcessedMessage).where(ProcessedMessage.created_at < now - PROCESSED_MESSAGE_TTL))
        db.execute(delete(RecentComment).where(RecentComment.created_at < now - RECENT_COMMENT_TTL))
        db.execute(delete(Activity).where(Activity.created_at < now - ACTIVITY_RETENTION))
        db.commit()
