import json
import time

import httpx
import pytest
import respx

from app import custom_flows
from app.models import Activity, CustomFlow
from conftest import GRAPH, IG_USER_ID, make_rule
from test_webhook import payload, post_event

FLOW_URL = "https://flow.test/webhooks/stilltyping"
SECRET = "flow-secret"


@pytest.fixture
def flow_server(ctx):
    """The custom flow's own server: records what stilltyping forwards to it."""
    router = respx.MockRouter(assert_all_called=False, assert_all_mocked=True)
    route = router.post(FLOW_URL).respond(json={"ok": True})
    ctx.http = httpx.Client(transport=httpx.MockTransport(router.handler))
    return route


def add_flow(ctx, enabled=True, **fields):
    with ctx.sessions() as db:
        db.add(CustomFlow(ig_user_id=IG_USER_ID, label="Jadhagam Pro", url=FLOW_URL, enabled=enabled,
                          secret_encrypted=ctx.cipher.encrypt(SECRET), edit_url="https://admin.test/#instagram",
                          **fields))
        db.commit()


def activity(ctx):
    with ctx.sessions() as db:
        return db.query(Activity).order_by(Activity.id).all()


def dm_event(text="hi", mid="mid-1", sender="555", **message):
    msg = {"mid": mid, **({"text": text} if text else {}), **message}
    return {"object": "instagram", "entry": [{"id": IG_USER_ID, "time": 1, "messaging": [
        {"sender": {"id": sender}, "recipient": {"id": IG_USER_ID}, "timestamp": 1, "message": msg}]}]}


def postback_event(sender="555", payload="START", title="Get started"):
    return {"object": "instagram", "entry": [{"id": IG_USER_ID, "time": 1, "messaging": [
        {"sender": {"id": sender}, "recipient": {"id": IG_USER_ID}, "timestamp": 7,
         "postback": {"mid": "pb-1", "title": title, "payload": payload}}]}]}


def forwarded(route) -> list[dict]:
    out = []
    for call in route.calls:
        req = call.request
        assert req.headers[custom_flows.ACCOUNT_HEADER] == IG_USER_ID
        assert custom_flows.verify(SECRET, req.content, req.headers[custom_flows.SIGNATURE_HEADER])
        out.append(json.loads(req.content))
    return out


@pytest.fixture
def username_route(ig_mock):
    return ig_mock.get(f"{GRAPH}/555").respond(json={"username": "fan"})


# ---------- incoming events ----------


def test_comment_goes_to_the_flow_not_the_automations(logged_in, ig_mock, ctx, flow_server):
    make_rule(logged_in)  # would DM "link" comments, if the flow didn't take them
    dm = ig_mock.post(f"{GRAPH}/{IG_USER_ID}/messages").respond(json={"message_id": "m1"})
    add_flow(ctx)

    assert post_event(logged_in, payload()).status_code == 200

    assert not dm.called
    [body] = forwarded(flow_server)
    # Meta's own shape, so the flow's server parses it as if Meta had sent it
    change = body["entry"][0]["changes"][0]
    assert (body["object"], body["entry"][0]["id"], change["field"]) == ("instagram", IG_USER_ID, "comments")
    assert change["value"]["id"] == "c1" and change["value"]["text"] == "LINK please"
    [entry] = activity(ctx)
    assert (entry.status, entry.rule_name, entry.source, entry.username) == ("forwarded", "Jadhagam Pro", "comment", "fan")


def test_switched_off_flow_leaves_automations_answering(logged_in, ig_mock, ctx, flow_server):
    make_rule(logged_in)
    dm = ig_mock.post(f"{GRAPH}/{IG_USER_ID}/messages").respond(json={"message_id": "m1"})
    add_flow(ctx, enabled=False)

    post_event(logged_in, payload())

    assert dm.called and not flow_server.called
    assert activity(ctx)[0].status == "sent"


def test_other_accounts_are_untouched(logged_in, ctx, flow_server):
    add_flow(ctx)
    post_event(logged_in, payload(account="17841400000000999"))
    assert not flow_server.called


def test_dm_button_tap_and_photo_reach_the_flow(logged_in, ctx, flow_server, username_route):
    add_flow(ctx)

    post_event(logged_in, dm_event("Tamil"))
    post_event(logged_in, postback_event())  # automations ignore these: no text
    post_event(logged_in, dm_event(None, mid="mid-photo", attachments=[{"type": "image", "payload": {"url": "u"}}]))

    bodies = forwarded(flow_server)
    assert [b["entry"][0]["messaging"][0].get("postback", {}).get("payload") for b in bodies] == [None, "START", None]
    log = activity(ctx)
    assert [(a.status, a.comment_text, a.username) for a in log] == [
        ("forwarded", "Tamil", "fan"), ("forwarded", "Tapped: Get started", "fan"), ("forwarded", "Sent an attachment", "fan")]


def test_echoes_receipts_and_redeliveries_are_not_forwarded(logged_in, ctx, flow_server, username_route):
    add_flow(ctx)

    post_event(logged_in, dm_event("hi"))
    post_event(logged_in, dm_event("hi"))  # Meta delivered it again
    post_event(logged_in, dm_event("our reply", mid="mid-echo", is_echo=True))
    read = {"object": "instagram", "entry": [{"id": IG_USER_ID, "messaging": [
        {"sender": {"id": "555"}, "recipient": {"id": IG_USER_ID}, "read": {"mid": "mid-1"}}]}]}
    post_event(logged_in, read)

    assert flow_server.call_count == 1


def test_spam_filters_still_run_first(logged_in, ig_mock, ctx, flow_server):
    make_rule(logged_in, action="hide", keywords="scam", dm_message="")
    hide = ig_mock.post(f"{GRAPH}/c1").respond(json={"success": True})
    add_flow(ctx)

    post_event(logged_in, payload(text="total scam"))

    assert hide.called and not flow_server.called
    assert activity(ctx)[0].status == "hidden"


def test_flow_server_down_is_retried_once_then_logged(logged_in, ctx, flow_server):
    flow_server.respond(503)
    add_flow(ctx)

    post_event(logged_in, payload())

    assert flow_server.call_count == 2
    [entry] = activity(ctx)
    assert entry.status == "failed" and "HTTP 503" in entry.error


def test_flow_server_refusal_is_not_retried(logged_in, ctx, flow_server):
    flow_server.respond(401)
    add_flow(ctx)
    post_event(logged_in, payload())
    assert flow_server.call_count == 1


# ---------- relay: the flow answering through stilltyping ----------


def relay(client, data: dict, secret=SECRET, account=IG_USER_ID, ts=None):
    body = json.dumps({"ts": ts if ts is not None else int(time.time()), **data}).encode()
    return client.post("/api/relay/send", content=body, headers={
        "content-type": "application/json", custom_flows.ACCOUNT_HEADER: account,
        custom_flows.SIGNATURE_HEADER: custom_flows.sign(secret, body)})


def test_relay_sends_rich_messages_with_the_accounts_token(logged_in, ig_mock, ctx):
    add_flow(ctx)
    send = ig_mock.post(f"{GRAPH}/{IG_USER_ID}/messages").respond(json={"recipient_id": "555", "message_id": "m9"})
    message = {"text": "Choose", "quick_replies": [{"content_type": "text", "title": "தமிழ்", "payload": "LANG_TA"}]}

    res = relay(logged_in, {"action": "message", "recipient": {"id": "555"}, "message": message})

    assert res.status_code == 200 and res.json()["message_id"] == "m9"
    req = send.calls.last.request
    assert req.headers["authorization"] == "Bearer long-token"
    assert json.loads(req.content) == {"recipient": {"id": "555"}, "message": message}
    assert logged_in.get("/api/me").json()["custom_flow"]["sent_count"] == 1


def test_relay_private_reply_and_comment_reply_and_username(logged_in, ig_mock, ctx, username_route):
    add_flow(ctx)
    send = ig_mock.post(f"{GRAPH}/{IG_USER_ID}/messages").respond(json={"message_id": "m1"})
    reply = ig_mock.post(f"{GRAPH}/c1/replies").respond(json={"id": "r1"})

    assert relay(logged_in, {"action": "message", "recipient": {"comment_id": "c1"},
                             "message": {"text": "Sent you a DM"}}).status_code == 200
    assert json.loads(send.calls.last.request.content)["recipient"] == {"comment_id": "c1"}
    assert relay(logged_in, {"action": "comment_reply", "comment_id": "c1", "text": "Check your DMs"}).status_code == 200
    assert reply.called
    assert relay(logged_in, {"action": "username", "user_id": "555"}).json() == {"username": "fan"}


def test_relay_refuses_bad_signatures_old_requests_and_switched_off_flows(logged_in, ctx):
    add_flow(ctx)
    msg = {"action": "message", "recipient": {"id": "555"}, "message": {"text": "x"}}
    assert relay(logged_in, msg, secret="guess").status_code == 401
    assert relay(logged_in, msg, ts=int(time.time()) - 3600).status_code == 401  # a replayed old request
    assert relay(logged_in, msg, account="17841400000000999").status_code == 401
    logged_in.patch("/api/custom-flow", json={"enabled": False})
    assert relay(logged_in, msg).status_code == 401


def test_relay_checks_what_it_sends(logged_in, ctx):
    add_flow(ctx)
    assert relay(logged_in, {"action": "message", "recipient": {"id": "1", "comment_id": "2"},
                             "message": {"text": "x"}}).status_code == 422
    assert relay(logged_in, {"action": "message", "recipient": {"id": "1"}, "message": {}}).status_code == 422
    assert relay(logged_in, {"action": "delete_everything"}).status_code == 422


def test_relay_reports_instagram_errors_and_dead_tokens(logged_in, ig_mock, ctx):
    add_flow(ctx)
    ig_mock.post(f"{GRAPH}/{IG_USER_ID}/messages").respond(
        400, json={"error": {"message": "Session expired", "code": 190}})

    res = relay(logged_in, {"action": "message", "recipient": {"id": "555"}, "message": {"text": "x"}})

    assert res.status_code == 502 and res.json()["instagram"]["error"]["code"] == 190
    assert logged_in.get("/api/me").json()["token_invalid"] is True


# ---------- dashboard ----------


def test_dashboard_shows_and_switches_the_flow(logged_in, ctx, flow_server):
    assert logged_in.get("/api/me").json()["custom_flow"] is None
    assert logged_in.patch("/api/custom-flow", json={"enabled": True}).status_code == 404

    add_flow(ctx)
    post_event(logged_in, payload())
    card = logged_in.get("/api/me").json()["custom_flow"]
    assert card == {"label": "Jadhagam Pro", "edit_url": "https://admin.test/#instagram", "enabled": True,
                    "handled_7d": 1, "failed_7d": 0, "sent_count": 0}

    assert logged_in.patch("/api/custom-flow", json={"enabled": False}).json()["enabled"] is False


def test_python_handlers_run_in_process(logged_in, ctx, monkeypatch):
    seen = []
    monkeypatch.setitem(custom_flows.HANDLERS, "echo", lambda ctx, db, account, flow, env: seen.append(env) or ("forwarded", None))
    add_flow(ctx, handler="echo")

    post_event(logged_in, payload())

    assert seen[0]["entry"][0]["changes"][0]["value"]["id"] == "c1"
    assert activity(ctx)[0].status == "forwarded"


def test_cli_sets_up_a_flow(settings, monkeypatch, capsys):
    for key, value in {"BASE_URL": settings.base_url, "IG_APP_ID": "a", "IG_APP_SECRET": "s", "WEBHOOK_VERIFY_TOKEN": "v",
                       "SESSION_SECRET": "x", "TOKEN_ENCRYPTION_KEY": settings.token_encryption_key,
                       "DATABASE_URL": settings.database_url}.items():
        monkeypatch.setenv(key, value)

    custom_flows._cli(["add", IG_USER_ID, "--label", "Jadhagam Pro", "--url", FLOW_URL, "--username", "@jadhagam.pro"])
    out = capsys.readouterr().out
    assert "Created Jadhagam Pro" in out and "(off)" in out and "Secret (shown once" in out

    custom_flows._cli(["enable", IG_USER_ID])
    custom_flows._cli(["list"])
    assert f"{IG_USER_ID}  on " in capsys.readouterr().out
    with pytest.raises(SystemExit):
        custom_flows._cli(["add", "123", "--label", "No URL"])


def test_flow_accounts_are_subscribed_to_button_taps_and_link_opens(logged_in, ig_mock, ctx):
    from app.services import resubscribe_outdated_accounts
    sub = ig_mock.post(f"{GRAPH}/{IG_USER_ID}/subscribed_apps").respond(json={"success": True})
    add_flow(ctx)

    # Maintenance notices the account wants more fields now, and subscribes it once
    assert resubscribe_outdated_accounts(ctx) == 1
    assert sub.calls.last.request.url.params["subscribed_fields"] == custom_flows.FLOW_WEBHOOK_FIELDS
    assert resubscribe_outdated_accounts(ctx) == 0

    # Without the flow, back to the ordinary list
    with ctx.sessions() as db:
        db.delete(db.get(CustomFlow, IG_USER_ID))
        db.commit()
    assert resubscribe_outdated_accounts(ctx) == 1
    assert sub.calls.last.request.url.params["subscribed_fields"] == "comments,messages"
