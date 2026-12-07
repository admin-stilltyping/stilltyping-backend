import secrets
import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None) -> datetime | None:
    """SQLite drops tzinfo; Postgres keeps it. Treat naive values as UTC."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


class Base(DeclarativeBase):
    pass


REFERRAL_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def new_referral_code() -> str:
    return "".join(secrets.choice(REFERRAL_ALPHABET) for _ in range(8))


class User(Base):
    """A person who signs in to stilltyping, with Google. Instagram accounts hang off it."""

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    email: Mapped[str] = mapped_column(String(320), unique=True)
    # Google's stable account id ("sub"). Emails can change; this never does.
    google_sub: Mapped[str | None] = mapped_column(String(255), unique=True)
    name: Mapped[str | None] = mapped_column(String(255))
    picture_url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Their invite link carries this. Short, and without look-alike characters.
    referral_code: Mapped[str] = mapped_column(String(16), unique=True, default=new_referral_code)
    # Who invited them, if anyone; set once, when the account is created.
    referred_by: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # When their shop sent its first real reply. Only then does the invite earn a bonus.
    referral_qualified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PlanInterest(Base):
    """An answer to "Need more replies?", asked once someone reaches their monthly limit.
    No price was shown; this is the list the first paid plan is built for."""

    __tablename__ = "plan_interest"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    replies_wanted: Mapped[str] = mapped_column(String(16))
    note: Mapped[str | None] = mapped_column(Text)
    replies_used: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# The free plan connects one Instagram account to each sign-in.
INSTAGRAM_ACCOUNTS_PER_USER = 1


class Account(Base):
    __tablename__ = "accounts"

    # Professional account ID; matches entry.id in webhooks
    ig_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # App-scoped ID from /me "id"; Meta's deauthorize / data-deletion callbacks may use it
    app_scoped_id: Mapped[str | None] = mapped_column(String(64), index=True)
    username: Mapped[str] = mapped_column(String(64))
    name: Mapped[str | None] = mapped_column(String(255))
    profile_picture_url: Mapped[str | None] = mapped_column(Text)
    account_type: Mapped[str | None] = mapped_column(String(32))
    access_token_encrypted: Mapped[str] = mapped_column(Text)
    token_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    webhook_subscribed: Mapped[bool] = mapped_column(Boolean, default=False)
    webhook_error: Mapped[str | None] = mapped_column(Text)
    # The webhook fields this account was last subscribed to. Blank for accounts that
    # connected before this was tracked, which is exactly what makes maintenance notice
    # them: anything not matching InstagramClient.WEBHOOK_FIELDS is subscribed again.
    subscribed_fields: Mapped[str] = mapped_column(String(255), default="", server_default="")
    # Set when Instagram rejects the stored token. Nothing here can repair that:
    # re-subscribing sends the same dead token and fails identically, so the dashboard
    # has to ask the person to log in again rather than offering to retry.
    token_invalid: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    # Who connected this Instagram account. Blank only for accounts connected before
    # Google sign-in existed; the first signed-in person to connect one again claims it,
    # automations and all.
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    # Spam control, for every automation on this account. After answering someone, wait
    # this long before any automation answers them again (0 = only the hourly limit).
    reply_cooldown_minutes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Never answer messages containing these words, or these @usernames.
    blocked_words: Mapped[list[str]] = mapped_column(JSON, default=list)
    blocked_users: Mapped[list[str]] = mapped_column(JSON, default=list)

    # The first release's account-wide comment moderation. Spam filters are automations
    # now (Rule.action); on startup these are turned into one filter and switched off.
    moderation_words: Mapped[list[str]] = mapped_column(JSON, default=list)
    moderation_action: Mapped[str] = mapped_column(String(8), default="hide", server_default="hide")
    hide_links: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    hide_mention_spam: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    hide_repeats: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    hide_blocked_users: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))


class Rule(Base):
    __tablename__ = "rules"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    ig_user_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.ig_user_id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(80))
    # None means "all reels and posts"
    media_id: Mapped[str | None] = mapped_column(String(64))
    media_label: Mapped[str | None] = mapped_column(String(160))
    media_thumbnail_url: Mapped[str | None] = mapped_column(Text)
    match_type: Mapped[str] = mapped_column(String(16), default="contains")
    # Which inbox this rule listens on: "comments", "dms", "both", "story_replies" or
    # "story_mentions". Rules made before DM automation existed have no value, so the
    # default keeps them comment-only.
    applies_to: Mapped[str] = mapped_column(String(16), default="comments", server_default="comments")
    keywords: Mapped[list[str]] = mapped_column(JSON, default=list)
    dm_message: Mapped[str] = mapped_column(Text)
    public_reply: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Answer each person once with this automation, however often they comment "link".
    # Rules from before this existed keep their old behaviour (off).
    once_per_person: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("false"))
    # "reply" answers with dm_message. "hide" or "delete" makes this a spam filter: it
    # removes the comments it catches (by keywords and by `catches`) instead of answering.
    action: Mapped[str] = mapped_column(String(8), default="reply", server_default="reply")
    # For a spam filter: "links", "mentions", "repeats", "blocked" (see moderation.py)
    catches: Mapped[list[str]] = mapped_column(JSON, default=list)
    # Replies sent, or for a spam filter, comments removed
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ProcessedComment(Base):
    """One row per comment we've acted on. The primary key makes "DM each comment once" atomic."""

    __tablename__ = "processed_comments"

    comment_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ig_user_id: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class RecentComment(Base):
    """Who said what lately, to spot the same comment posted again. Kept two days."""

    __tablename__ = "recent_comments"
    __table_args__ = (Index("ix_recent_comments_who", "ig_user_id", "commenter_id", "text_key"),)

    comment_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ig_user_id: Mapped[str] = mapped_column(String(64))
    commenter_id: Mapped[str] = mapped_column(String(64))
    text_key: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class ProcessedMessage(Base):
    """One row per DM we've answered. Same trick as ProcessedComment: the primary key
    makes "reply to each message once" atomic even when Meta redelivers the event."""

    __tablename__ = "processed_messages"

    message_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    ig_user_id: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class Activity(Base):
    __tablename__ = "activity"
    __table_args__ = (Index("ix_activity_account_created", "ig_user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ig_user_id: Mapped[str] = mapped_column(ForeignKey("accounts.ig_user_id", ondelete="CASCADE"))
    rule_id: Mapped[str | None] = mapped_column(String(36))
    rule_name: Mapped[str | None] = mapped_column(String(80))
    comment_id: Mapped[str] = mapped_column(String(64))
    media_id: Mapped[str | None] = mapped_column(String(64))
    username: Mapped[str | None] = mapped_column(String(64))
    comment_text: Mapped[str | None] = mapped_column(Text)
    # "comment", "dm", "story" (a reply to a story) or "mention" (a story mention). Only a
    # comment has a comment_id; the others keep the message id in message_id instead.
    source: Mapped[str] = mapped_column(String(8), default="comment", server_default="comment")
    message_id: Mapped[str | None] = mapped_column(String(255))
    sender_id: Mapped[str | None] = mapped_column(String(64))
    # "sent" | "failed" | "skipped" (spam control held it back; error says why), or for a
    # moderated comment "hidden" | "deleted" | "unhidden". Only "sent" counts towards the
    # monthly replies.
    status: Mapped[str] = mapped_column(String(16))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CustomFlow(Base):
    """An account whose comments and DMs are run by code instead of automations
    (see custom_flows.py). Set up by our team with `python -m app.custom_flows`."""

    __tablename__ = "custom_flows"

    # The Instagram account id from webhooks. Not a foreign key: a flow can be set up
    # before the account is connected, and outlives a reconnect.
    ig_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Only a reminder of whose account this is; usernames change, the id doesn't
    username: Mapped[str | None] = mapped_column(String(64))
    # Shown on the dashboard, e.g. "Jadhagam Pro"
    label: Mapped[str] = mapped_column(String(80))
    # "forward", or the name of a Python handler in custom_flows.HANDLERS
    handler: Mapped[str] = mapped_column(String(32), default="forward")
    url: Mapped[str | None] = mapped_column(Text)
    # Signs what we forward and what the flow's server sends back; encrypted like tokens
    secret_encrypted: Mapped[str] = mapped_column(Text)
    # Where "Edit flow" on the dashboard goes (the flow designer lives in the other app)
    edit_url: Mapped[str | None] = mapped_column(Text)
    # Off: the account's ordinary automations answer, as if there were no flow
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # Messages the flow sent through /api/relay/send
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
