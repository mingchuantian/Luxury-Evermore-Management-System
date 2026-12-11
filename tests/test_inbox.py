import hashlib
import hmac
import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import mongomock
from flask import Flask

from luxury_app import inbox
from luxury_app.auth import require_login
from luxury_app.routes.inbox import register as register_inbox
from luxury_app.security import init_csrf

ACCOUNT = "17841400000000001"     # our Instagram business account
CUSTOMER = "998877665544"         # a customer's Instagram-scoped id
SECRET = "test-app-secret"
NOW = datetime(2026, 12, 11, 10, 0, 0)


def ms(dt):
    return int((dt - datetime(1970, 1, 1)).total_seconds() * 1000)


def ig_body(*messaging):
    return {"object": "instagram", "entry": [{"id": ACCOUNT, "time": ms(NOW), "messaging": list(messaging)}]}


def incoming(mid, text=None, at=NOW, **message):
    msg = {"mid": mid, **message}
    if text is not None:
        msg["text"] = text
    return {"sender": {"id": CUSTOMER}, "recipient": {"id": ACCOUNT}, "timestamp": ms(at), "message": msg}


def echo(mid, text, at=NOW, **message):
    return {"sender": {"id": ACCOUNT}, "recipient": {"id": CUSTOMER}, "timestamp": ms(at),
            "message": {"mid": mid, "text": text, "is_echo": True, **message}}


def sign(raw: bytes, secret=SECRET):
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        db = mongomock.MongoClient().db
        self.colls = inbox.Collections.from_db(db)
        inbox.ensure_indexes(self.colls)

    def feed(self, body, now=NOW):
        event_id = inbox.record_event(self.colls, provider="meta", channel=inbox.channel_of(body),
                                      kind="webhook", body=body, now=now)
        return inbox.process_event(self.colls, self.colls.events.find_one({"_id": event_id}), now=now)

    def msg(self, mid):
        return self.colls.messages.find_one({"_id": inbox.message_key("instagram", ACCOUNT, mid)})

    def conv(self):
        return self.colls.conversations.find_one({"_id": inbox.conversation_key("instagram", ACCOUNT, CUSTOMER)})


class ParsingTests(Base):
    def test_incoming_text_creates_message_and_conversation(self):
        result = self.feed(ig_body(incoming("m1", "Is the Kelly 25 still available?")))
        self.assertEqual(result["status"], "ok")
        doc = self.msg("m1")
        self.assertEqual(doc["_id"], f"ig:{ACCOUNT}:m1")
        self.assertEqual((doc["direction"], doc["origin"], doc["source"], doc["type"]),
                         ("in", "customer", "webhook", "text"))
        self.assertEqual(doc["text"], "Is the Kelly 25 still available?")
        self.assertEqual(doc["sent_at"], NOW)
        self.assertEqual(doc["v"], 1)
        self.assertEqual(doc["raw"]["mid"], "m1")
        conv = self.conv()
        self.assertEqual(conv["customer"]["id"], CUSTOMER)
        self.assertEqual(conv["counts"], {"in": 1})
        self.assertEqual(conv["last_inbound_at"], NOW)
        self.assertEqual(conv["last_message"]["text"], "Is the Kelly 25 still available?")
        event = self.colls.events.find_one({})
        self.assertEqual(event["parse"]["status"], "ok")
        self.assertEqual(event["body"]["entry"][0]["messaging"][0]["message"]["mid"], "m1")

    def test_echo_is_outgoing_from_the_app(self):
        self.feed(ig_body(incoming("m1", "hi")))
        self.feed(ig_body(echo("m2", "Yes it is!", at=NOW + timedelta(minutes=1))))
        doc = self.msg("m2")
        self.assertEqual((doc["direction"], doc["origin"], doc["recipient_id"]), ("out", "business_app", CUSTOMER))
        conv = self.conv()
        self.assertEqual(conv["counts"], {"in": 1, "out": 1})
        self.assertEqual(conv["last_message"]["direction"], "out")
        self.assertEqual(conv["last_outbound_at"], NOW + timedelta(minutes=1))

    def test_echo_sent_by_this_app_is_system(self):
        with patch.dict("os.environ", {"META_APP_ID": "555"}):
            self.feed(ig_body(echo("m3", "auto", app_id=555)))
        self.assertEqual(self.msg("m3")["origin"], "system")

    def test_same_event_twice_does_not_duplicate(self):
        body = ig_body(incoming("m1", "hello"))
        self.feed(body)
        self.feed(body)
        self.assertEqual(self.colls.messages.count_documents({}), 1)
        self.assertEqual(self.colls.events.count_documents({}), 2)
        self.assertEqual(self.conv()["counts"], {"in": 1})
        self.assertEqual(len(self.msg("m1")["event_ids"]), 2)

    def test_late_older_message_does_not_replace_preview(self):
        self.feed(ig_body(incoming("new", "newer", at=NOW)))
        self.feed(ig_body(incoming("old", "older", at=NOW - timedelta(hours=1))))
        conv = self.conv()
        self.assertEqual(conv["last_message"]["text"], "newer")
        self.assertEqual(conv["last_message_at"], NOW)
        self.assertEqual(conv["first_message_at"], NOW - timedelta(hours=1))

    def test_attachments_sticker_and_story_reply(self):
        self.feed(ig_body(
            incoming("img", attachments=[{"type": "image", "payload": {"url": "https://cdn/x.jpg"}}]),
            incoming("stk", attachments=[{"type": "image", "payload": {"url": "https://cdn/s.png", "sticker_id": 369}}]),
            incoming("story", "love this", reply_to={"story": {"url": "https://cdn/story", "id": "st1"}}),
            incoming("reel", attachments=[{"type": "ig_reel", "payload": {"url": "https://cdn/r", "title": "Reel",
                                                                           "reel_video_id": "77"}}]),
            incoming("odd", attachments=[{"type": "brand_new_kind", "payload": {}}]),
            incoming("uns", is_unsupported=True),
        ))
        self.assertEqual(self.msg("img")["type"], "image")
        self.assertEqual(self.msg("img")["attachments"][0]["url"], "https://cdn/x.jpg")
        self.assertEqual(self.msg("stk")["type"], "sticker")
        self.assertEqual(self.msg("stk")["attachments"][0]["sticker_id"], "369")
        story = self.msg("story")
        self.assertEqual((story["type"], story["text"]), ("story_reply", "love this"))
        self.assertEqual(story["reply_to"]["story"]["id"], "st1")
        self.assertEqual(self.msg("reel")["type"], "reel")
        self.assertEqual(self.msg("reel")["attachments"][0]["reel_video_id"], "77")
        self.assertEqual(self.msg("odd")["attachments"][0]["type"], "other")
        self.assertEqual(self.msg("odd")["attachments"][0]["provider_type"], "brand_new_kind")
        self.assertEqual(self.msg("uns")["type"], "unsupported")
        self.assertEqual(self.conv()["counts"], {"in": 6})

    def test_reaction_read_edit_delete(self):
        self.feed(ig_body(incoming("m1", "hello"), echo("m2", "Hi! How can we help?")))
        react = {"sender": {"id": CUSTOMER}, "recipient": {"id": ACCOUNT}, "timestamp": ms(NOW),
                 "reaction": {"mid": "m2", "action": "react", "reaction": "love", "emoji": "❤"}}
        self.feed(ig_body(react))
        self.feed(ig_body(react))                       # same reaction again: still one
        self.assertEqual(len(self.msg("m2")["reactions"]), 1)
        self.assertEqual(self.msg("m2")["reactions"][0]["by"], "customer")
        unreact = dict(react, reaction={"mid": "m2", "action": "unreact"})
        self.feed(ig_body(unreact))
        self.assertEqual(self.msg("m2")["reactions"], [])

        read = {"sender": {"id": CUSTOMER}, "recipient": {"id": ACCOUNT}, "timestamp": ms(NOW + timedelta(minutes=2)),
                "read": {"mid": "m2"}}
        self.feed(ig_body(read))
        self.assertEqual(self.msg("m2")["status"]["read_at"], NOW + timedelta(minutes=2))
        self.assertEqual(self.conv()["customer_read_at"], NOW + timedelta(minutes=2))

        edit = {"sender": {"id": CUSTOMER}, "recipient": {"id": ACCOUNT}, "timestamp": ms(NOW),
                "message_edit": {"mid": "m1", "text": "hello!!", "num_edit": 1}}
        self.feed(ig_body(edit))
        self.assertEqual(self.msg("m1")["text"], "hello!!")
        self.assertEqual(self.msg("m1")["edits"][0]["num_edit"], 1)

        self.feed(ig_body(incoming("m1", is_deleted=True)))
        self.assertTrue(self.msg("m1")["deleted"])
        self.assertEqual(self.msg("m1")["text"], "hello!!")   # content kept for the record

    def test_postback_referral_and_unknown_are_kept(self):
        result = self.feed(ig_body(
            {"sender": {"id": CUSTOMER}, "recipient": {"id": ACCOUNT}, "timestamp": ms(NOW),
             "postback": {"mid": "pb1", "title": "Book a viewing", "payload": "BOOK"}},
            {"sender": {"id": CUSTOMER}, "recipient": {"id": ACCOUNT}, "timestamp": ms(NOW),
             "referral": {"ref": "ad-123", "source": "ADS", "type": "OPEN_THREAD"}},
            {"sender": {"id": CUSTOMER}, "recipient": {"id": ACCOUNT}, "timestamp": ms(NOW), "something_new": {}},
        ))
        self.assertEqual(self.msg("pb1")["type"], "postback")
        self.assertEqual(self.msg("pb1")["postback"]["payload"], "BOOK")
        self.assertEqual(self.conv()["last_referral"]["ref"], "ad-123")
        self.assertIn("messaging.something_new", result["unhandled"])
        self.assertEqual(self.colls.events.find_one({})["parse"]["unhandled"], ["messaging.something_new"])

    def test_standby_deliveries_are_read_like_messages(self):
        body = {"object": "instagram", "entry": [{"id": ACCOUNT, "time": ms(NOW),
                                                  "standby": [incoming("sb1", "while the AI agent has the chat")]}]}
        self.assertEqual(self.feed(body)["status"], "ok")
        self.assertEqual(self.msg("sb1")["text"], "while the AI agent has the chat")
        self.assertEqual(self.conv()["counts"], {"in": 1})

    def test_old_parser_version_events_are_reparsed(self):
        body = {"object": "instagram", "entry": [{"id": ACCOUNT, "standby": [incoming("sb2", "hi")]}]}
        event_id = inbox.record_event(self.colls, provider="meta", channel="instagram", kind="webhook", body=body, now=NOW)
        self.colls.events.update_one({"_id": event_id}, {"$set": {"parse": {"status": "ok", "parser_version": 1}}})
        self.assertEqual(inbox.reprocess_events(self.colls, now=NOW)["events"], 1)
        self.assertEqual(self.msg("sb2")["text"], "hi")

    def test_other_objects_are_stored_but_ignored(self):
        result = self.feed({"object": "whatsapp_business_account", "entry": []})
        self.assertEqual(result["status"], "ignored")
        self.assertEqual(self.colls.events.count_documents({"channel": "whatsapp"}), 1)

    def test_parse_error_is_recorded_and_can_be_reprocessed(self):
        body = ig_body(incoming("m1", "hello"))
        with patch.object(inbox, "upsert_message", side_effect=RuntimeError("boom")):
            result = self.feed(body)
        self.assertEqual(result["status"], "error")
        self.assertIn("boom", self.colls.events.find_one({})["parse"]["error"])
        self.assertIsNone(self.msg("m1"))
        counts = inbox.reprocess_events(self.colls, now=NOW)
        self.assertEqual((counts["events"], counts["ok"]), (1, 1))
        self.assertEqual(self.msg("m1")["text"], "hello")
        self.assertEqual(inbox.reprocess_events(self.colls)["events"], 0)   # nothing left


class CompatibilityTests(Base):
    def test_normalize_minimal_v1_documents(self):
        message = inbox.normalize_message({"_id": "ig:1:x", "text": "hi"})
        self.assertEqual((message["v"], message["type"], message["attachments"], message["origin"], message["ann"]),
                         (1, "text", [], "unknown", {}))
        conv = inbox.normalize_conversation({"_id": "ig:1:2", "customer": {"id": "2"}})
        self.assertEqual(conv["counts"], {"in": 0, "out": 0})
        self.assertEqual(conv["customer"]["username"], None)
        self.assertEqual(inbox.display_name(conv), "2")
        self.assertIsNone(inbox.normalize_message(None))

    def test_unknown_future_fields_survive_and_are_untouched(self):
        self.feed(ig_body(incoming("m1", "hello")))
        key = inbox.message_key("instagram", ACCOUNT, "m1")
        self.colls.messages.update_one({"_id": key}, {"$set": {"ann.intent": {"v": 1, "value": "price"},
                                                               "future_field": [1, 2]}})
        self.feed(ig_body(incoming("m1", "hello again")))
        doc = self.msg("m1")
        self.assertEqual(doc["ann"]["intent"]["value"], "price")
        self.assertEqual(doc["future_field"], [1, 2])
        self.assertEqual(doc["text"], "hello again")


class FakeResponse:
    def __init__(self, data=None, status=200, content=b"", headers=None):
        self._data = data
        self.status_code = status
        self._content = content
        self.headers = headers or {}

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data

    def iter_content(self, size):
        for i in range(0, len(self._content), size):
            yield self._content[i:i + size]


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def _answer(self, method, url, params):
        self.calls.append((method, url, dict(params or {})))
        for (want_method, fragment), answer in self.routes.items():
            if want_method == method and fragment in url:
                return answer(params) if callable(answer) else answer
        return FakeResponse({"error": {"message": f"unexpected {method} {url}", "code": 100}}, 400)

    def get(self, url, params=None, timeout=None, stream=False):
        return self._answer("GET", url, params)

    def post(self, url, data=None, timeout=None):
        return self._answer("POST", url, data)


def cfg(**extra):
    env = {"META_SYSTEM_TOKEN": "sys", "META_PAGE_ID": "PAGE1", "META_APP_SECRET": SECRET,
           "META_WEBHOOK_VERIFY_TOKEN": "verify-me", "META_APP_ID": "555"}
    env.update(extra)
    return inbox.Config(env)


class GraphTests(Base):
    def setUp(self):
        super().setUp()
        inbox._page_token_cache.clear()

    def test_backfill_imports_and_webhook_upgrades(self):
        listing = FakeResponse({"data": [{"id": "conv1"}], "paging": {}})
        detail = FakeResponse({
            "id": "conv1",
            "participants": {"data": [{"id": ACCOUNT, "username": "luxuryevermore"},
                                      {"id": CUSTOMER, "username": "ms_tan"}]},
            "messages": {"data": [
                {"id": "b2", "created_time": "2026-12-10T09:00:00+0000", "from": {"id": ACCOUNT},
                 "message": "It's SGD 18,800"},
                {"id": "b1", "created_time": "2026-12-10T08:30:00+0000", "from": {"id": CUSTOMER},
                 "message": "", "attachments": {"data": [{"image_data": {"url": "https://cdn/p.jpg"},
                                                          "mime_type": "image/jpeg"}]}},
            ]}})
        session = FakeSession({
            ("GET", "/PAGE1/conversations"): listing,
            ("GET", "/conv1"): detail,
            ("GET", "/PAGE1"): FakeResponse({"access_token": "page-token",
                                             "instagram_business_account": {"id": ACCOUNT}}),
        })
        step = inbox.backfill_step(self.colls, cfg(), session=session, now=NOW)
        self.assertEqual(step, {"conversations": 1, "messages": 2, "next": ""})
        out, photo = self.msg("b2"), self.msg("b1")
        self.assertEqual((out["direction"], out["origin"], out["source"]), ("out", "unknown", "backfill"))
        self.assertEqual(out["sent_at"], datetime(2026, 12, 10, 9, 0))
        self.assertEqual((photo["type"], photo["text"]), ("image", None))
        self.assertEqual(self.conv()["customer"]["username"], "ms_tan")
        self.assertEqual(self.colls.events.find_one({"kind": "backfill"})["account_id"], ACCOUNT)

        # importing again changes nothing
        inbox.backfill_step(self.colls, cfg(), session=session, now=NOW)
        self.assertEqual(self.colls.messages.count_documents({}), 2)
        self.assertEqual(self.conv()["counts"], {"in": 1, "out": 1})

        # the webhook copy of the same message is richer and knows who sent it
        self.feed(ig_body(echo("b2", "It's SGD 18,800", at=datetime(2026, 12, 10, 9, 0))))
        self.assertEqual(self.msg("b2")["origin"], "business_app")
        self.assertEqual(self.msg("b2")["source"], "backfill")        # first seen stays

    def test_profile_refresh(self):
        self.feed(ig_body(incoming("m1", "hi")))
        session = FakeSession({
            ("GET", f"/{CUSTOMER}"): FakeResponse({"name": "Tan Mei", "username": "ms_tan", "follower_count": 120,
                                                   "is_user_follow_business": True, "id": CUSTOMER}),
            ("GET", "/PAGE1"): FakeResponse({"access_token": "page-token"}),
        })
        key = inbox.conversation_key("instagram", ACCOUNT, CUSTOMER)
        self.assertTrue(inbox.refresh_profile(self.colls, cfg(), key, session=session, now=NOW))
        customer = self.conv()["customer"]
        self.assertEqual((customer["username"], customer["name"], customer["follower_count"]), ("ms_tan", "Tan Mei", 120))
        self.assertEqual(customer["id"], CUSTOMER)
        self.assertFalse(inbox.refresh_profile(self.colls, cfg(), key, session=session, now=NOW + timedelta(days=1)))

    def test_check_connection_explains_messages_toggle(self):
        session = FakeSession({
            ("GET", "/PAGE1/conversations"): FakeResponse(
                {"error": {"message": "(#3) Access to messages is not allowed for this account", "code": 3}}, 400),
            ("GET", "/PAGE1/subscribed_apps"): FakeResponse({"data": [{"id": "555", "subscribed_fields": ["messages"]}]}),
            ("GET", "/PAGE1"): lambda params: FakeResponse(
                {"access_token": "page-token"} if params.get("fields") == "access_token" else
                {"name": "Luxury Evermore", "instagram_business_account": {"id": ACCOUNT, "username": "luxuryevermore"}}),
        })
        steps = inbox.check_connection(cfg(), session=session)
        by_name = {s["name"]: s for s in steps}
        self.assertTrue(by_name["服务器配置"]["ok"])
        self.assertTrue(by_name["主页与 Instagram 关联"]["ok"])
        self.assertIn("@luxuryevermore", by_name["主页与 Instagram 关联"]["detail"])
        self.assertFalse(by_name["读取 Instagram 私信"]["ok"])
        self.assertIn("允许访问消息", by_name["读取 Instagram 私信"]["detail"])
        self.assertTrue(by_name["主页消息推送订阅"]["ok"])

    def test_slow_meta_gives_a_clear_message(self):
        import requests as real_requests

        class Slow:
            def get(self, url, params=None, timeout=None, stream=False):
                self.timeout = timeout
                raise real_requests.Timeout("read timed out")

        slow = Slow()
        with self.assertRaises(inbox.GraphError) as caught:
            inbox.graph(cfg(), "GET", "PAGE1/conversations", "tok", session=slow, timeout=inbox.GRAPH_SLOW_TIMEOUT)
        self.assertIn("没有回应", str(caught.exception))
        self.assertEqual(slow.timeout, inbox.GRAPH_SLOW_TIMEOUT)

    def test_subscribe_falls_back_to_messages(self):
        posts = []

        def subscribe(params):
            posts.append(params["subscribed_fields"])
            if "," in params["subscribed_fields"]:
                return FakeResponse({"error": {"message": "bad field", "code": 100}}, 400)
            return FakeResponse({"success": True})

        session = FakeSession({("POST", "/PAGE1/subscribed_apps"): subscribe,
                               ("GET", "/PAGE1"): FakeResponse({"access_token": "page-token"})})
        self.assertEqual(inbox.subscribe_page(cfg(), session=session), "messages")
        self.assertEqual(len(posts), 2)

    def test_store_media_copies_once(self):
        self.feed(ig_body(incoming("img", attachments=[{"type": "image", "payload": {"url": "https://cdn/x.jpg"}}])))

        class Store:
            def __init__(self):
                self.saved = {}

            def put_bytes(self, key, data):
                self.saved[key] = data

        store = Store()
        session = FakeSession({("GET", "cdn/x.jpg"): FakeResponse(content=b"\xff\xd8jpeg",
                                                                 headers={"Content-Type": "image/jpeg"})})
        key = inbox.message_key("instagram", ACCOUNT, "img")
        self.assertEqual(inbox.store_media(self.colls, store, key, session=session, now=NOW), 1)
        storage = self.msg("img")["attachments"][0]["storage"]
        self.assertTrue(storage["key"].endswith(".jpg"))
        self.assertIn("_inbox/202612/", storage["key"])
        self.assertEqual(store.saved[storage["key"]], b"\xff\xd8jpeg")
        self.assertEqual(inbox.store_media(self.colls, store, key, session=session, now=NOW), 0)


class WebhookRouteTests(Base):
    def setUp(self):
        super().setUp()
        self.users = mongomock.MongoClient().db.users
        app = Flask(__name__, template_folder="../templates")
        app.secret_key = "x" * 40
        app.add_url_rule("/login", "login", lambda: "login")
        init_csrf(app)
        register_inbox(app, self.colls, config_factory=lambda: cfg())
        require_login(app, self.users)
        self.client = app.test_client()
        self.followed = patch.object(inbox, "follow_up").start()
        self.addCleanup(patch.stopall)

    def test_handshake(self):
        ok = self.client.get("/meta/webhook?hub.mode=subscribe&hub.verify_token=verify-me&hub.challenge=12345")
        self.assertEqual((ok.status_code, ok.get_data(as_text=True)), (200, "12345"))
        bad = self.client.get("/meta/webhook?hub.mode=subscribe&hub.verify_token=nope&hub.challenge=1")
        self.assertEqual(bad.status_code, 403)

    def test_signed_post_is_stored_without_login_or_csrf(self):
        raw = json.dumps(ig_body(incoming("m1", "hello"))).encode()
        response = self.client.post("/meta/webhook", data=raw, content_type="application/json",
                                    headers={"X-Hub-Signature-256": sign(raw)})
        self.assertEqual((response.status_code, response.get_data(as_text=True)), (200, "EVENT_RECEIVED"))
        self.assertEqual(self.msg("m1")["text"], "hello")
        event = self.colls.events.find_one({})
        self.assertTrue(event["signature_ok"])
        self.assertNotIn("X-Hub-Signature-256", event["headers"])
        self.followed.assert_called_once()

    def test_bad_signature_is_rejected_and_not_stored(self):
        raw = json.dumps(ig_body(incoming("m1", "hello"))).encode()
        response = self.client.post("/meta/webhook", data=raw, content_type="application/json",
                                    headers={"X-Hub-Signature-256": sign(raw, "wrong")})
        self.assertEqual(response.status_code, 403)
        missing = self.client.post("/meta/webhook", data=raw, content_type="application/json")
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(self.colls.events.count_documents({}), 0)

    def test_admin_pages_still_need_login(self):
        self.assertEqual(self.client.get("/inbox/setup").status_code, 302)
        self.assertEqual(self.client.post("/inbox/setup/check").status_code, 400)   # CSRF still enforced


if __name__ == "__main__":
    unittest.main()
