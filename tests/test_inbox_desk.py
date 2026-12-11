import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import mongomock
from flask import Flask
from werkzeug.security import generate_password_hash

from luxury_app import inbox, inbox_ai, inbox_desk
from luxury_app.auth import require_login
from luxury_app.routes.inbox import register as register_inbox
from luxury_app.routes.inbox_desk import register as register_desk
from luxury_app.security import init_csrf

T0 = datetime(2026, 12, 11, 14, 0)


class DeskBase(unittest.TestCase):
    def setUp(self):
        db = mongomock.MongoClient().db
        self.db = db
        self.colls = inbox.Collections.from_db(db)
        self.users = db.users
        self.admin_id = self.users.insert_one({"username": "ming", "password_hash": generate_password_hash("pw"),
                                               "role": "Admin"}).inserted_id
        self.users.insert_one({"username": "staff", "password_hash": generate_password_hash("pw"), "role": "Staff"})
        app = Flask(__name__, template_folder="../templates")
        app.secret_key = "x" * 40
        app.add_url_rule("/login", "login", lambda: "main login")
        init_csrf(app)
        register_inbox(app, self.colls)
        register_desk(app, self.colls, self.users)
        require_login(app, self.users)
        self.client = app.test_client()
        patch.dict("os.environ", {"INBOX_COOKIE_SECURE": "false"}).start()
        patch("luxury_app.routes.inbox_desk.time.sleep").start()
        self.addCleanup(patch.stopall)

    def login(self, username="ming", password="pw"):
        with self.client.session_transaction() as s:
            s["_csrf_token"] = "tok"
        return self.client.post("/inbox/w/login", data={"username": username, "password": password, "_csrf": "tok"})

    def seed(self):
        c = self.colls
        c.conversations.insert_many([
            {"_id": "wa:1:name:Alice", "channel": "whatsapp", "customer": {"id": "name:Alice", "name": "Alice"},
             "last_message_at": T0, "last_message": {"direction": "in", "text": "price?"}, "counts": {"in": 2, "out": 1}},
            {"_id": "ig:9:555", "channel": "instagram", "customer": {"id": "555", "username": "bob_bags", "name": "Bob"},
             "last_message_at": T0 + timedelta(hours=1), "last_message": {"direction": "out", "text": "ok"}},
            {"_id": "wa:1:6591234567", "channel": "whatsapp", "customer": {"id": "6591234567", "name": "Carol (C+)",
             "phone": "+6591234567"}, "last_message_at": T0 - timedelta(days=2)},
        ])
        c.messages.insert_many([
            {"_id": "m2", "conversation_id": "wa:1:name:Alice", "channel": "whatsapp", "direction": "out", "text": "second",
             "sent_at": T0, "capture_seq": 2, "wa_web": {"time_source": "text"}},
            {"_id": "m1", "conversation_id": "wa:1:name:Alice", "channel": "whatsapp", "direction": "in", "text": "first",
             "sent_at": T0, "capture_seq": 1, "wa_web": {"time_source": "text"}},
            {"_id": "m0", "conversation_id": "wa:1:name:Alice", "channel": "whatsapp", "direction": "in", "type": "image",
             "sent_at": T0 - timedelta(minutes=5), "attachments": [{"type": "image"}], "wa_web": {"time_source": "seen"}},
        ])



class DeskTests(DeskBase):
    def test_login_sets_a_30_day_cookie_and_opens_the_desk(self):
        self.assertEqual(self.client.get("/inbox").headers["Location"], "/inbox/w/login")
        response = self.login()
        self.assertEqual((response.status_code, response.headers["Location"]), (302, "/inbox"))
        cookie = [h for h in response.headers.getlist("Set-Cookie") if h.startswith("le_inbox=")][0]
        self.assertIn("Max-Age=2592000", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Path=/inbox", cookie)
        page = self.client.get("/inbox")
        self.assertEqual(page.status_code, 200)
        self.assertIn("客服工作台", page.get_data(as_text=True))
        stored = self.db["inbox_sessions"].find_one({})
        self.assertNotIn(cookie.split(";")[0].split("=", 1)[1], json.dumps(stored, default=str))   # only the hash is kept

    def test_wrong_password_and_non_admin_are_refused(self):
        self.assertEqual(self.login(password="nope").status_code, 401)
        self.assertEqual(self.login(username="staff").status_code, 403)
        self.assertEqual(self.db["inbox_sessions"].count_documents({}), 0)

    def test_desk_cookie_does_not_open_the_rest_of_the_system(self):
        self.login()
        self.assertEqual(self.client.get("/inbox/setup").status_code, 302)       # main login still needed
        self.assertIn("/login", self.client.get("/inbox/setup").headers["Location"])

    def test_conversations_newest_first_search_and_filter(self):
        self.seed()
        self.login()
        data = self.client.get("/inbox/w/api/conversations").get_json()
        self.assertEqual([c["id"] for c in data["conversations"]], ["ig:9:555", "wa:1:name:Alice", "wa:1:6591234567"])
        ig = data["conversations"][0]
        self.assertEqual((ig["name"], ig["sub"], ig["channel"]), ("@bob_bags", "Bob", "instagram"))
        wa = self.client.get("/inbox/w/api/conversations?channel=whatsapp").get_json()["conversations"]
        self.assertEqual(len(wa), 2)
        found = self.client.get("/inbox/w/api/conversations?q=%28C%2B%29").get_json()["conversations"]   # regex chars are literal
        self.assertEqual([c["id"] for c in found], ["wa:1:6591234567"])

    def test_messages_in_time_order_with_same_minute_tiebreak(self):
        self.seed()
        self.login()
        data = self.client.get("/inbox/w/api/conversations/wa%3A1%3Aname%3AAlice/messages").get_json()
        self.assertEqual([m["id"] for m in data["messages"]], ["m0", "m1", "m2"])
        self.assertEqual([m["estimated"] for m in data["messages"]], [True, False, False])
        self.assertEqual(data["messages"][0]["attachments"], [{"type": "image", "title": None}])
        self.assertTrue(data["messages"][1]["sent_at"].endswith("Z"))
        older = self.client.get("/inbox/w/api/conversations/wa%3A1%3Aname%3AAlice/messages?before="
                                + data["messages"][1]["sent_at"]).get_json()
        self.assertEqual([m["id"] for m in older["messages"]], ["m0"])
        self.assertEqual(self.client.get("/inbox/w/api/conversations/nope/messages").status_code, 404)

    def test_api_without_login_answers_401(self):
        response = self.client.get("/inbox/w/api/conversations")
        self.assertEqual((response.status_code, response.get_json()["login"]), (401, True))

    def test_revoked_expired_or_demoted_logins_stop_working(self):
        self.login()
        self.assertEqual(self.client.get("/inbox").status_code, 200)
        sessions = self.db["inbox_sessions"]
        sessions.update_one({}, {"$set": {"expires_at": inbox.utc_now() - timedelta(seconds=1)}})
        self.assertEqual(self.client.get("/inbox").status_code, 302)
        sessions.update_one({}, {"$set": {"expires_at": inbox.utc_now() + timedelta(days=1)}})
        self.users.update_one({"_id": self.admin_id}, {"$set": {"role": "Staff"}})
        self.assertEqual(self.client.get("/inbox").status_code, 302)
        self.users.update_one({"_id": self.admin_id}, {"$set": {"role": "Admin"}})
        self.assertEqual(self.client.get("/inbox").status_code, 200)
        with self.client.session_transaction() as s:
            s["_csrf_token"] = "tok"
        self.client.post("/inbox/w/logout", data={"_csrf": "tok"})
        self.assertEqual(self.client.get("/inbox").status_code, 302)
        self.assertIsNotNone(sessions.find_one({})["revoked_at"])

    def test_expiry_slides_with_use(self):
        user = self.users.find_one({"username": "ming"})
        token = inbox_desk.start_session(self.colls, user, now=T0)
        later = T0 + timedelta(days=29)
        self.assertIsNotNone(inbox_desk.resolve(self.colls, self.users, token, now=later))
        doc = self.db["inbox_sessions"].find_one({})
        self.assertEqual(doc["expires_at"], later + inbox_desk.LIFETIME)
        self.assertIsNotNone(inbox_desk.resolve(self.colls, self.users, token, now=later + timedelta(days=29)))
        self.assertIsNone(inbox_desk.resolve(self.colls, self.users, token, now=later + timedelta(days=60)))
        self.assertIsNone(inbox_desk.resolve(self.colls, self.users, "made-up-token", now=later))

    def test_devices_list_and_sign_out_others(self):
        user = self.users.find_one({"username": "ming"})
        inbox_desk.start_session(self.colls, user, user_agent="Old iPhone")
        self.login()
        devices = self.client.get("/inbox/w/devices").get_json()["devices"]
        self.assertEqual(sorted(d["current"] for d in devices), [False, True])
        with self.client.session_transaction() as s:
            s["_csrf_token"] = "tok"
        out = self.client.post("/inbox/w/devices/revoke", json={"others": True}, headers={"X-CSRF-Token": "tok"})
        self.assertEqual(out.get_json()["revoked"], 1)
        self.assertEqual(len(self.client.get("/inbox/w/devices").get_json()["devices"]), 1)
        self.assertEqual(self.client.get("/inbox").status_code, 200)       # this device stays in


class FakeOpenAI:
    """Stands in for requests: records calls, answers like the OpenAI API."""

    def __init__(self, draft="Hi Rachel, yes it's still here. Saturday 3pm works, see you then.", status=200):
        self.calls, self.draft, self.status = [], draft, status

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        outer = self

        class R:
            status_code = outer.status
            text = ""

            def json(self):
                if outer.status >= 400:
                    return {"error": {"message": "quota exceeded"}}
                if url.endswith("/audio/transcriptions"):
                    return {"text": "告诉她周六下午三点可以来看"}
                return {"output": [{"type": "message", "content": [{"type": "output_text", "text": "“" + outer.draft + "”"}]}],
                        "usage": {"input_tokens": 900, "output_tokens": 40}}
        return R()


class DraftTests(DeskBase):
    def setUp(self):
        super().setUp()
        self.seed()
        self.login()
        with self.client.session_transaction() as s:
            s["_csrf_token"] = "tok"
        self.fake = FakeOpenAI()
        patch.object(inbox_ai, "requests", self.fake).start()
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}).start()

    def post_draft(self, **kwargs):
        return self.client.post("/inbox/w/api/conversations/wa%3A1%3Aname%3AAlice/draft",
                                headers={"X-CSRF-Token": "tok"}, **kwargs)

    def test_typed_instruction_gives_a_clean_draft_and_is_logged(self):
        response = self.post_draft(json={"instruction": "说周六三点可以来看"})
        data = response.get_json()
        self.assertEqual(response.status_code, 200, data)
        self.assertEqual(data["draft"], "Hi Rachel, yes it's still here. Saturday 3pm works, see you then.")   # quotes removed
        url, call = self.fake.calls[-1]
        self.assertTrue(url.endswith("/v1/responses"))
        body = call["json"]
        self.assertEqual(body["model"], "gpt-5.4-mini")
        self.assertIn("同一边", body["instructions"])
        self.assertIn("客人：first", body["input"])
        self.assertIn("我们：second", body["input"])
        self.assertIn("说周六三点可以来看", body["input"])
        self.assertFalse(body["store"])
        run = self.db["inbox_ai_runs"].find_one({})
        self.assertEqual((run["instruction"]["source"], run["usage"]["input_tokens"]), ("text", 900))
        self.assertEqual(run["context_message_ids"], ["m0", "m1", "m2"])

    def test_voice_note_is_transcribed_first(self):
        from io import BytesIO
        response = self.post_draft(data={"audio": (BytesIO(b"x" * 5000), "voice.webm", "audio/webm")},
                                   content_type="multipart/form-data")
        data = response.get_json()
        self.assertEqual((data["source"], data["instruction"]), ("voice", "告诉她周六下午三点可以来看"))
        self.assertTrue(self.fake.calls[0][0].endswith("/v1/audio/transcriptions"))
        self.assertEqual(self.fake.calls[0][1]["data"]["model"], "gpt-4o-mini-transcribe")
        self.assertIn("告诉她周六下午三点可以来看", self.fake.calls[1][1]["json"]["input"])

    def test_refining_sends_the_previous_draft(self):
        self.post_draft(json={"instruction": "短一点", "previous_draft": "Hi Rachel, long version"})
        body = self.fake.calls[-1][1]["json"]
        self.assertIn("上一版草稿：\nHi Rachel, long version", body["input"])
        self.assertIn("修改要求：\n短一点", body["input"])

    def test_copy_is_recorded_with_edits(self):
        run_id = self.post_draft(json={}).get_json()["id"]
        out = self.client.post(f"/inbox/w/api/drafts/{run_id}/copied", json={"text": "my own edit"},
                               headers={"X-CSRF-Token": "tok"})
        self.assertTrue(out.get_json()["ok"])
        run = self.db["inbox_ai_runs"].find_one({})
        self.assertEqual((run["copied_text"], run["copied_edited"], run["instruction"]["source"]),
                         ("my own edit", True, "none"))

    def test_errors_are_explained(self):
        self.fake.status = 429
        response = self.post_draft(json={"instruction": "hi"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("quota exceeded", response.get_json()["message"])
        self.assertIsNotNone(self.db["inbox_ai_runs"].find_one({})["error"])
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            self.assertIn("OPENAI_API_KEY", self.post_draft(json={}).get_json()["message"])

    def test_draft_needs_the_desk_login(self):
        self.client.delete_cookie(inbox_desk.COOKIE_NAME, path=inbox_desk.COOKIE_PATH)
        self.assertEqual(self.post_draft(json={}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
