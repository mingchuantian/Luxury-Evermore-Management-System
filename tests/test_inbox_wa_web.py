import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import mongomock
from flask import Flask

from luxury_app import inbox, inbox_wa_web
from luxury_app.auth import require_login
from luxury_app.routes.inbox import register as register_inbox
from luxury_app.security import init_csrf

TOKEN = "t" * 32
ENV = {"INBOX_CAPTURE_TOKENS": f"shop-pc:{TOKEN}, short:abc"}
OWN = "6580000000:12@c.us"
CUST = "6591234567@c.us"
SEEN = "2026-12-11T14:30:00.000Z"          # 22:30 Singapore


def item(msg_id="3EB0AAA", from_me=False, text="hi", pre="[10:21 pm, 11/12/2026] Alice: ", **extra):
    data = {"kind": "message", "data_id": f"{'true' if from_me else 'false'}_{CUST}_{msg_id}",
            "chat_title": "Alice", "pre": pre, "text": text, "type": "text", "seen_at": SEEN}
    data.update(extra)
    return data


def web(msg_id, from_me=None, **extra):
    """An item as WhatsApp Web shows it today: a bare message id, the chat known only by its name."""
    data = item(msg_id, data_id=msg_id.ljust(20, "0"), **extra)
    if from_me is not None:
        data["from_me"] = from_me
    return data


def batch(*items, wid=OWN):
    return {"v": 1, "ext_version": "0.1.0", "account": {"wid": wid}, "tz_offset_min": -480,
            "state": {"logged_in": True}, "items": list(items)}


class ParsingTests(unittest.TestCase):
    def test_data_id(self):
        ids = inbox_wa_web.parse_data_id(f"true_{CUST}_3EB0ABC123")
        self.assertEqual(ids, {"from_me": True, "chat_jid": CUST, "msg_id": "3EB0ABC123", "participant": None})
        group = inbox_wa_web.parse_data_id("false_120363000@g.us_ABCDEF_6591234567@c.us")
        self.assertEqual((group["chat_jid"], group["participant"]), ("120363000@g.us", "6591234567@c.us"))
        self.assertIsNone(inbox_wa_web.parse_data_id("garbage"))

    def test_jid_user(self):
        self.assertEqual(inbox_wa_web.jid_user('"6580000000:12@c.us"'), "6580000000")
        self.assertEqual(inbox_wa_web.jid_user("1234@lid"), "1234@lid")
        self.assertEqual(inbox_wa_web.jid_user("120363000@g.us"), "120363000@g.us")

    def test_pre_picks_the_reading_closest_to_when_it_was_seen(self):
        seen = datetime(2026, 12, 11, 14, 30)
        # d/m/y, 12-hour clock, Singapore (UTC+8 → offset -480)
        at, author = inbox_wa_web.parse_pre("[10:21 pm, 11/12/2026] Alice: ", seen, -480)
        self.assertEqual((at, author), (datetime(2026, 12, 11, 14, 21), "Alice"))
        # m/d/y with 24-hour clock
        at, _ = inbox_wa_web.parse_pre("[22:21, 12/11/2026] Bob: ", seen, -480)
        self.assertEqual(at, datetime(2026, 12, 11, 14, 21))
        # yesterday, 2-digit year
        at, _ = inbox_wa_web.parse_pre("[9:05 am, 10/12/26] +65 9123 4567: ", seen, -480)
        self.assertEqual(at, datetime(2026, 12, 10, 1, 5))
        # a phone clock a few minutes ahead must not flip the date to m/d
        at, _ = inbox_wa_web.parse_pre("[10:38 pm, 11/12/2026] Alice: ", seen, -480)
        self.assertEqual(at, datetime(2026, 12, 11, 14, 38))
        self.assertEqual(inbox_wa_web.parse_pre("nothing", seen, 0), (None, None))

    def test_tokens(self):
        self.assertEqual(inbox_wa_web.capture_tokens(ENV), {TOKEN: "shop-pc"})   # too-short token ignored
        self.assertEqual(inbox_wa_web.device_for("Bearer " + TOKEN, ENV), "shop-pc")
        self.assertIsNone(inbox_wa_web.device_for("Bearer nope", ENV))
        self.assertIsNone(inbox_wa_web.device_for("", ENV))


class RouteTests(unittest.TestCase):
    def setUp(self):
        db = mongomock.MongoClient().db
        self.colls = inbox.Collections.from_db(db)
        self.users = db.users
        app = Flask(__name__, template_folder="../templates")
        app.secret_key = "x" * 40
        app.add_url_rule("/login", "login", lambda: "login")
        init_csrf(app)
        register_inbox(app, self.colls)
        require_login(app, self.users)
        self.client = app.test_client()
        patch.dict("os.environ", ENV).start()
        self.addCleanup(patch.stopall)

    def send(self, body, token=TOKEN):
        return self.client.post("/inbox/capture/wa-web", data=json.dumps(body), content_type="application/json",
                                headers={"Authorization": f"Bearer {token}"})

    def test_ping(self):
        ok = self.client.get("/inbox/capture/ping", headers={"Authorization": "Bearer " + TOKEN})
        self.assertEqual((ok.status_code, ok.get_json()["device"]), (200, "shop-pc"))
        self.assertEqual(self.client.get("/inbox/capture/ping").status_code, 401)

    def test_capture_needs_token_but_no_login_or_csrf(self):
        self.assertEqual(self.send(batch(item()), token="wrong-token-wrong-token").status_code, 401)
        self.assertEqual(self.colls.events.count_documents({}), 0)
        response = self.send(batch(item()))
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["messages"], 1)

    def test_messages_conversation_and_idempotency(self):
        self.send(batch(item(), item("3EB0BBB", from_me=True, text="Hello Alice", pre="[10:25 pm, 11/12/2026] LE: ")))
        self.send(batch(item()))   # re-render of the same row
        self.assertEqual(self.colls.messages.count_documents({}), 2)
        incoming = self.colls.messages.find_one({"direction": "in"})
        self.assertEqual(incoming["_id"], f"wa:6580000000:false_{CUST}_3EB0AAA")
        self.assertEqual((incoming["text"], incoming["origin"], incoming["source"]), ("hi", "customer", "web_capture"))
        self.assertEqual(incoming["sent_at"], datetime(2026, 12, 11, 14, 21))
        self.assertEqual(incoming["wa_web"]["author"], "Alice")
        out = self.colls.messages.find_one({"direction": "out"})
        self.assertEqual(out["origin"], "business_app")
        conv = inbox.normalize_conversation(self.colls.conversations.find_one({}))
        self.assertEqual(conv["_id"], "wa:6580000000:6591234567")
        self.assertEqual((conv["customer"]["name"], conv["customer"]["phone"]), ("Alice", "+6591234567"))
        self.assertEqual((conv["counts"]["in"], conv["counts"]["out"]), (1, 1))
        self.assertEqual(conv["last_message"]["text"], "Hello Alice")
        event = self.colls.events.find_one({})
        self.assertEqual((event["provider"], event["device"], event["parse"]["status"]),
                         ("wa_web_ext", "shop-pc", "ok"))

    def test_edit_updates_text_and_media_rows(self):
        self.send(batch(item(text="hi")))
        self.send(batch(item(text="hi (edited)")))
        self.send(batch(item("3EB0IMG", text=None, type="image")))
        self.assertEqual(self.colls.messages.find_one({"_id": f"wa:6580000000:false_{CUST}_3EB0AAA"})["text"],
                         "hi (edited)")
        image = inbox.normalize_message(self.colls.messages.find_one({"type": "image"}))
        self.assertEqual((image["text"], image["attachments"]), (None, [{"type": "image"}]))

    def test_photo_time_survives_a_reload(self):
        first = item("3EB0PIC", text=None, type="image", pre="", time_label="10:21 pm")
        self.send(batch(first))
        later = dict(first, seen_at="2026-12-12T03:00:00.000Z", time_label="10:21 pm")
        self.send(batch(later))
        doc = self.colls.messages.find_one({"type": "image"})
        self.assertEqual(doc["sent_at"], datetime(2026, 12, 11, 14, 21))
        self.assertFalse(doc["wa_web"]["date_from_text"])

    def test_time_label(self):
        seen = datetime(2026, 12, 11, 14, 30)       # 22:30 in Singapore
        self.assertEqual(inbox_wa_web.parse_time_label("10:21 pm", seen, -480), datetime(2026, 12, 11, 14, 21))
        self.assertEqual(inbox_wa_web.parse_time_label("23:50", seen, -480), datetime(2026, 12, 10, 15, 50))
        self.assertIsNone(inbox_wa_web.parse_time_label("yesterday", seen, -480))

    def test_photo_gets_its_date_from_the_divider(self):
        old_photo = item("3EB0OLD", text=None, type="image", pre="", time_label="9:15 pm", day_label="10/12/2026")
        self.send(batch(old_photo))
        doc = self.colls.messages.find_one({"type": "image"})
        self.assertEqual(doc["sent_at"], datetime(2026, 12, 10, 13, 15))
        self.assertEqual(doc["wa_web"]["time_source"], "day_label")

    def test_estimated_time_is_corrected_and_conversation_rebuilt(self):
        # first seen without any date (a photo far up the chat): estimated as "now"
        self.send(batch(item("3EB0P1", text=None, type="image", pre="", time_label="")))
        conv = self.colls.conversations.find_one({})
        self.assertEqual(conv["last_message_at"], datetime(2026, 12, 11, 14, 30))
        # seen again with its divider: the real time wins, and the chat list moves back with it
        self.send(batch(item("3EB0P1", text=None, type="image", pre="", time_label="08:00", day_label="Yesterday"),
                        item("3EB0T1", text="hello", pre="[9:00 am, 10/12/2026] Alice: ")))
        doc = self.colls.messages.find_one({"_id": f"wa:6580000000:false_{CUST}_3EB0P1"})
        self.assertEqual(doc["sent_at"], datetime(2026, 12, 10, 0, 0))
        conv = self.colls.conversations.find_one({})
        self.assertEqual((conv["first_message_at"], conv["last_message_at"]),
                         (datetime(2026, 12, 10, 0, 0), datetime(2026, 12, 10, 1, 0)))
        self.assertEqual((conv["counts"]["in"], conv["last_message"]["text"]), (2, "hello"))
        # a later sighting with less information never makes it worse
        self.send(batch(item("3EB0P1", text=None, type="image", pre="", time_label="")))
        self.assertEqual(self.colls.messages.find_one({"_id": doc["_id"]})["sent_at"], datetime(2026, 12, 10, 0, 0))

    def test_day_labels(self):
        seen = datetime(2026, 12, 11, 14, 30)      # Friday 11 Dec, 22:30 in Singapore
        day = lambda label: inbox_wa_web.parse_day_label(label, seen, -480)
        from datetime import date
        self.assertEqual(day("TODAY"), date(2026, 12, 11))
        self.assertEqual(day("昨天"), date(2026, 12, 10))
        self.assertEqual(day("Monday"), date(2026, 12, 7))
        self.assertEqual(day("星期五"), date(2026, 12, 4))          # a weekday name means the past week
        self.assertEqual(day("10/12/2026"), date(2026, 12, 10))
        self.assertEqual(day("12/10/2026"), date(2026, 12, 10))      # m/d/y reading is the plausible one
        self.assertEqual(day("3 December 2026"), date(2026, 12, 3))
        self.assertEqual(day("December 3"), date(2026, 12, 3))
        self.assertEqual(day("2026年11月30日"), date(2026, 11, 30))
        self.assertIsNone(day("Messages are end-to-end encrypted. No one outside of this chat can read them."))

    def test_subtitle_names_are_not_stored_but_groups_are(self):
        group = dict(web("3EB0G1", pre="[10:00, 11/12/2026] Angel: "), from_me=False, is_group=True, chat_title="工作群")
        subtitle = dict(item("3EB0S1"), chat_title="click here for contact info")
        members = dict(item("3EB0S2"), chat_title="Angel, 田, You")
        business = dict(item("3EB0S3"), chat_title="Business Account")
        self.send(batch(group, subtitle, members, business, item("3EB0OK")))
        self.assertEqual(self.colls.messages.count_documents({}), 2)
        convs = {c["_id"]: c for c in self.colls.conversations.find({})}
        self.assertEqual(sorted(convs), ["wa:6580000000:6591234567", "wa:6580000000:name:工作群"])
        self.assertTrue(convs["wa:6580000000:name:工作群"]["customer"]["is_group"])
        self.assertEqual(self.colls.events.find_one({})["parse"]["unhandled"], ["bad_title"])

    def test_half_drawn_chat_switch_is_dropped(self):
        # header already says "Rob" but the bubbles are still Maryam's (one of them a file)
        seen = "2026-12-11T14:52:00Z"
        stale = [dict(dict(web("3AAA01", pre="[22:49, 11/12/2026] Maryam: "), from_me=False), chat_title="Rob", seen_at=seen),
                 dict(web("3AAA02", pre="", from_me=True, type="file", time_label="22:52"), chat_title="Rob", seen_at=seen, text=None)]
        good = [dict(dict(web("3BBB01", pre="[22:49, 11/12/2026] Rob: "), from_me=False), chat_title="Rob", seen_at="2026-12-11T14:53:00Z")]
        self.send(batch(*stale, *good))
        self.assertEqual([m["_id"].split(":")[-1].rstrip("0") for m in self.colls.messages.find({})], ["3BBB01"])
        self.assertIn("stale_chat", self.colls.events.find_one({})["parse"]["unhandled"])

    def test_clock_only_bubbles_take_the_neighbours_date_and_page_order(self):
        seen = "2026-12-12T16:30:00Z"          # looked at after midnight: the clock alone would say "today"
        rows = [dict(dict(web("2A0001", pre="[21:10, 11/12/2026] Luxury Evermore: "), from_me=True), seen_at=seen),
                dict(web("3B0002", pre="", from_me=True, type="file", time_label="21:15"), seen_at=seen,
                     text=None, file_name="2026-12-11_AQS9LS7.pdf"),
                dict(dict(web("2A0003", pre="[21:16, 11/12/2026] Luxury Evermore: "), from_me=True), seen_at=seen),
                dict(web("2A0004", pre="", from_me=True, type="image", time_label="00:05"), seen_at=seen, text=None)]
        self.send(batch(*rows))
        docs = {m["_id"].split(":")[-1].rstrip("0"): m for m in self.colls.messages.find({})}
        self.assertEqual(docs["3B0002"]["sent_at"], datetime(2026, 12, 11, 13, 15))
        self.assertEqual(docs["3B0002"]["wa_web"]["time_source"], "neighbor")
        self.assertEqual(docs["3B0002"]["attachments"], [{"type": "file", "title": "2026-12-11_AQS9LS7.pdf"}])
        self.assertEqual(docs["2A0004"]["sent_at"], datetime(2026, 12, 11, 16, 5))     # past midnight
        # same minute: page order wins, even when a later look sends them in another order
        same = [dict(dict(web("2A0101", pre="[22:43, 11/12/2026] Luxury Evermore: "), from_me=True), seen_at=seen),
                dict(dict(web("2A0102", pre="[22:43, 11/12/2026] Luxury Evermore: "), from_me=True), seen_at=seen)]
        self.send(batch(same[1]))
        self.send(batch(*same))
        ordered = [m["_id"].split(":")[-1].rstrip("0") for m in self.colls.messages.find({"_id": {"$regex": "2A010"}})
                   .sort([("sent_at", 1), ("capture_seq", 1)])]
        self.assertEqual(ordered, ["2A0101", "2A0102"])

    def test_quoted_reply_keeps_its_own_text_and_the_quote(self):
        row = dict(dict(web("2AC356", pre="[09:08, 11/12/2026] Luxury Evermore: "), from_me=True), text="Without box is ok",
                   quote={"author": "Maryam Canada", "text": "Or you mean just hand them the bag without the box?"})
        self.send(batch(row))
        doc = self.colls.messages.find_one({})
        self.assertEqual(doc["text"], "Without box is ok")
        self.assertEqual(doc["reply_to"]["text"], "Or you mean just hand them the bag without the box?")

    def test_whatsapp_cards_without_clock_are_skipped(self):
        card = dict(web("3EB003"), pre="", text=None, type="other", time_label="")
        self.send(batch(card))
        self.assertEqual(self.colls.messages.count_documents({}), 0)
        self.assertEqual(self.colls.events.find_one({})["parse"]["unhandled"], ["no_content"])

    def test_wipe_starts_over_and_refuses_old_queued_uploads(self):
        self.send(batch(item("3EB0A"), item("3EB0B", from_me=True)))
        self.send(batch())                                                                  # heartbeat
        self.colls.conversations.insert_one({"_id": "ig:1:2", "channel": "instagram"})
        result = inbox_wa_web.wipe(self.colls, by="ming")
        self.assertEqual((result["messages_removed"], result["conversations_removed"], result["uploads_removed"]), (2, 1, 1))
        self.assertEqual(self.colls.messages.count_documents({}), 0)
        self.assertEqual([c["_id"] for c in self.colls.conversations.find({})], ["ig:1:2"])
        self.assertEqual(self.colls.events.count_documents({"kind": inbox_wa_web.KIND_HEARTBEAT}), 1)
        # the computer still had old items queued: refused; the reset time is handed back
        response = self.send(batch(item("3EB0C")))
        data = response.get_json()
        self.assertEqual((data["messages"], data["dropped"]), (0, 1))
        self.assertTrue(data["reset_at"].endswith("Z"))
        self.assertEqual(self.colls.messages.count_documents({}), 0)
        # looked at after the wipe: recorded
        later = (inbox.utc_now() + timedelta(seconds=5)).isoformat() + "Z"
        self.assertEqual(self.send(batch(item("3EB0D", seen_at=later))).get_json()["messages"], 1)

    def test_rebuild_redoes_web_capture_from_raw_batches(self):
        self.send(batch(item("3EB0A"), item("3EB0B", from_me=True)))
        # data written by an older, buggy parser: wrong conversation
        self.colls.messages.update_many({}, {"$set": {"conversation_id": "wa:6580000000:name:click here for contact info"}})
        self.colls.conversations.insert_one({"_id": "wa:6580000000:name:click here for contact info", "channel": "whatsapp"})
        self.colls.conversations.insert_one({"_id": "ig:1:2", "channel": "instagram"})        # untouched
        result = inbox_wa_web.rebuild(self.colls)
        self.assertEqual((result["messages_removed"], result["messages_now"], result["batches"]), (2, 2, 1))
        ids = sorted(c["_id"] for c in self.colls.conversations.find({}))
        self.assertEqual(ids, ["ig:1:2", "wa:6580000000:6591234567"])
        self.assertEqual(self.colls.events.count_documents({}), 1)                          # raw kept

    def test_layout_problem_is_an_alert_state(self):
        self.assertIn("layout", inbox_wa_web.BAD_STATES)
        self.assertEqual(inbox_wa_web.page_state({"state": {"page": "layout"}}), "layout")

    def test_previews_and_heartbeats_are_kept_raw_only(self):
        self.send(batch({"kind": "chat_preview", "chat_title": "Bob", "preview": "you there?", "seen_at": SEEN}))
        self.send(batch())
        self.assertEqual(self.colls.messages.count_documents({}), 0)
        kinds = sorted(e["kind"] for e in self.colls.events.find({}))
        self.assertEqual(kinds, ["wa_web_capture", "wa_web_heartbeat"])
        status = inbox_wa_web.devices_status(self.colls)
        self.assertEqual([(d["name"], d["state"], d["state_ok"]) for d in status], [("shop-pc", "ok", True)])

    def test_bare_ids_since_december_2026(self):
        new_in = {"kind": "message", "data_id": "3EB0C0FFEE1234567890", "chat_title": "Alice", "from_me": False,
                  "pre": "[22:21, 11/12/2026] Alice: ", "text": "is it still available?", "type": "text", "seen_at": SEEN}
        new_out = dict(new_in, data_id="3EB0C0FFEE1234567891", from_me=True, pre="[22:23, 11/12/2026] LE Shop: ",
                       text="yes")
        guessed = dict(new_in, data_id="3EB0C0FFEE1234567892", pre="[22:24, 11/12/2026] LE Shop: ", text="price?")
        guessed.pop("from_me")
        phone = dict(new_in, data_id="AC0123456789ABCDEF0123456789ABCD", chat_title="+65 9123 4567",
                     pre="[22:25, 11/12/2026] +65 9123 4567: ")
        self.send(batch(new_in, new_out, guessed, phone))
        conv_ids = sorted(c["_id"] for c in self.colls.conversations.find({}))
        self.assertEqual(conv_ids, ["wa:6580000000:6591234567", "wa:6580000000:name:Alice"])
        alice = self.colls.conversations.find_one({"_id": "wa:6580000000:name:Alice"})
        self.assertEqual((alice["counts"]["in"], alice["counts"]["out"]), (1, 2))   # author != chat name -> ours
        self.assertEqual(alice["customer"]["name"], "Alice")
        self.assertEqual(self.colls.messages.find_one({"text": "yes"})["origin"], "business_app")
        self.assertEqual(self.colls.conversations.find_one({"_id": "wa:6580000000:6591234567"})["customer"]["phone"],
                         "+6591234567")

    def test_unknown_own_number_falls_back_to_device(self):
        self.send(batch(item(), wid=None))
        self.assertEqual(self.colls.conversations.find_one({})["_id"], "wa:web:shop-pc:6591234567")

    def test_reprocess_rebuilds_from_raw(self):
        self.send(batch(item()))
        self.colls.messages.delete_many({})
        self.colls.events.update_many({}, {"$set": {"parse.parser_version": 1}})
        counts = inbox.reprocess_events(self.colls)
        self.assertEqual(counts["ok"], 1)
        self.assertEqual(self.colls.messages.count_documents({}), 1)

    def test_rejects_bad_payloads(self):
        bad = self.client.post("/inbox/capture/wa-web", data="nope", content_type="application/json",
                               headers={"Authorization": "Bearer " + TOKEN})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.send({"items": "x"}).status_code, 400)


class WatchdogTests(unittest.TestCase):
    T0 = datetime(2026, 12, 11, 14, 0)

    def setUp(self):
        self.colls = inbox.Collections.from_db(mongomock.MongoClient().db)
        self.sent = []
        self.notify = lambda title, message, tags="", priority="default": self.sent.append(title)

    def beat(self, page, at):
        inbox_wa_web.record_device(self.colls, "shop-pc", {"ext_version": "0.3.0", "account": {"wid": OWN},
                                                           "state": {"page": page, "auto_open": True}}, False, now=at)

    def watch(self, minutes):
        return inbox_wa_web.watch_devices(self.colls, self.notify, env=ENV,
                                          now=self.T0 + timedelta(minutes=minutes))

    def test_quiet_computer_alerts_once_reminds_and_recovers(self):
        self.beat("ok", self.T0)
        self.assertEqual(self.watch(10), [])
        self.assertEqual(self.watch(16), ["shop-pc:offline"])
        self.assertEqual(self.watch(20), [])                        # no repeat
        self.assertEqual(self.watch(16 + 121), ["shop-pc:offline:again"])
        self.beat("ok", self.T0 + timedelta(minutes=140))
        self.assertEqual(self.watch(141), ["shop-pc:recovered"])
        self.assertEqual(len(self.sent), 3)
        self.assertIn("没有联络", self.sent[0])

    def test_bad_page_state_needs_a_grace_period(self):
        self.beat("ok", self.T0)
        self.beat("qr", self.T0 + timedelta(minutes=1))
        self.assertEqual(self.watch(2), [])                         # reload blip
        self.beat("qr", self.T0 + timedelta(minutes=4))
        self.assertEqual(self.watch(4), ["shop-pc:qr"])
        self.beat("phone_offline", self.T0 + timedelta(minutes=5))
        self.assertEqual(self.watch(9), ["shop-pc:phone_offline"])  # a different problem is a new alert
        self.beat("ok", self.T0 + timedelta(minutes=10))
        self.assertEqual(self.watch(10), ["shop-pc:recovered"])
        doc = self.colls.events.database["inbox_devices"].find_one({"_id": "shop-pc"})
        self.assertEqual((doc["account"], doc["ext_version"], doc["alert"]), ("6580000000", "0.3.0", None))

    def test_alerts_can_be_switched_off(self):
        self.beat("ok", self.T0)
        self.assertEqual(self.watch(20), ["shop-pc:offline"])
        inbox_wa_web.set_alerts(self.colls, "shop-pc", False, by="boss", env=ENV, now=self.T0 + timedelta(minutes=21))
        self.assertEqual(self.watch(16 + 125), [])                  # no reminder while off
        self.assertEqual(self.watch(16 + 500), [])
        status = inbox_wa_web.devices_status(self.colls, env=ENV, now=self.T0 + timedelta(minutes=600))[0]
        self.assertEqual((status["alerts_on"], status["alerts_changed_by"], status["alert"]), (False, "boss", None))
        inbox_wa_web.set_alerts(self.colls, "shop-pc", True, env=ENV)
        self.assertEqual(self.watch(601), ["shop-pc:offline"])      # back on: still offline -> told once
        with self.assertRaises(ValueError):
            inbox_wa_web.set_alerts(self.colls, "nobody", False, env=ENV)

    def test_two_workers_send_one_alert(self):
        self.beat("ok", self.T0)
        first = self.watch(20)
        second = self.watch(20)
        self.assertEqual((first, second), (["shop-pc:offline"], []))

    def test_ntfy_url_prefers_inbox_topic(self):
        self.assertEqual(inbox_wa_web.ntfy_url({"APPOINTMENT_NTFY_URL": "a", "INBOX_NTFY_URL": "b"}), "b")
        self.assertEqual(inbox_wa_web.ntfy_url({"APPOINTMENT_NTFY_URL": "a"}), "a")


if __name__ == "__main__":
    unittest.main()
