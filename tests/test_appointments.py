import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import mongomock
from flask import Flask

from luxury_app import appointments as ap


def utc(sgt_text):
    """'2026-12-07 15:00' Singapore time -> naive UTC."""
    day, clock = sgt_text.split()
    return ap.from_sgt(day, clock)


class Base(unittest.TestCase):
    def setUp(self):
        self.coll = mongomock.MongoClient().db.appointments
        self.sent = []
        self.patcher = patch.object(ap, "notify", lambda title, message, tags="", priority="default", sync=False:
                                    self.sent.append((title, message, priority)))
        self.patcher.start()
        ap.get_token(self.coll)

    def tearDown(self):
        self.patcher.stop()

    def add(self, when="2026-12-07 15:00", by="Yen", now=None, **extra):
        day, clock = when.split()
        payload = dict({"date": day, "time": clock, "customer": "Ms Tan", "by": by}, **extra)
        return ap.create(self.coll, payload, now=now or utc("2026-12-06 10:00"))


class LinkTests(Base):
    def test_token(self):
        token = ap.get_token(self.coll)
        self.assertGreaterEqual(len(token), 40)
        self.assertEqual(ap.get_token(self.coll), token)
        self.assertTrue(ap.token_ok(self.coll, token))
        self.assertFalse(ap.token_ok(self.coll, token[:-1] + "x"))
        self.assertFalse(ap.token_ok(self.coll, ""))
        fresh = ap.new_token(self.coll)
        self.assertFalse(ap.token_ok(self.coll, token))
        self.assertTrue(ap.token_ok(self.coll, fresh))


class EditTests(Base):
    def test_create_needs_only_date_and_time(self):
        with self.assertRaises(ap.AppointmentError):
            ap.create(self.coll, {"date": "2026-12-07", "time": ""})
        item = ap.create(self.coll, {"date": "2026-12-07", "time": "15:00"}, now=utc("2026-12-06 10:00"))
        self.assertEqual((item["date"], item["time"], item["status"]), ("2026-12-07", "15:00", "booked"))
        doc = self.coll.find_one({"kind": "appointment"})
        self.assertEqual(doc["starts_at"], datetime(2026, 12, 7, 7, 0))      # stored as UTC

    def test_host_other_and_notifications(self):
        item = self.add(host="Other", host_other="Ah Boy", bags="Kelly 25 gold\nLady small", contact="+65 9123 4567")
        self.assertEqual(item["host_label"], "Ah Boy")
        title, message, _ = self.sent[-1]
        self.assertEqual(title, "New appointment by Yen")
        self.assertIn("Mon 7 Dec, 3:00 PM", message)
        self.assertIn("Host: Ah Boy", message)
        # a host that is not Other drops the typed name
        moved = ap.update(self.coll, item["id"], {"date": "2026-12-08", "time": "11:30", "customer": "Ms Tan",
                                                  "host": "Miffy", "host_other": "x", "by": "Miffy",
                                                  "bags": item["bags"], "contact": item["contact"]},
                          now=utc("2026-12-06 11:00"))
        self.assertEqual((moved["host_label"], moved["updated_by"]), ("Miffy", "Miffy"))
        title, message, _ = self.sent[-1]
        self.assertEqual(title, "Appointment moved by Miffy")
        self.assertIn("Time: Mon 7 Dec, 3:00 PM → Tue 8 Dec, 11:30 AM", message)
        self.assertIn("Host: Miffy", message)

    def test_no_change_no_notification_cancel_and_delete(self):
        item = self.add()
        count = len(self.sent)
        ap.update(self.coll, item["id"], {"date": "2026-12-07", "time": "15:00", "customer": "Ms Tan"})
        self.assertEqual(len(self.sent), count)
        ap.update(self.coll, item["id"], {"date": "2026-12-07", "time": "15:00", "customer": "Ms Tan",
                                          "status": "cancelled", "by": "Yen"})
        self.assertEqual(self.sent[-1][0], "Appointment CANCELLED by Yen")
        ap.update(self.coll, item["id"], {"date": "2026-12-07", "time": "15:00", "customer": "Ms Tan",
                                          "notes": "call first"})
        self.assertEqual(self.sent[-1][0], "Appointment updated")
        ap.delete(self.coll, item["id"], by="Miffy")      # every change is announced, even on a cancelled one
        self.assertEqual(self.coll.count_documents({"kind": "appointment"}), 0)
        self.assertEqual(self.sent[-1][0], "Appointment DELETED by Miffy")
        self.assertIn("already cancelled", self.sent[-1][1])
        with self.assertRaises(ap.AppointmentError):
            ap.delete(self.coll, item["id"])
        other = self.add()
        ap.delete(self.coll, other["id"], by="Miffy")
        self.assertEqual(self.sent[-1][0], "Appointment DELETED by Miffy")

    def test_lists(self):
        self.add("2026-12-06 09:00", now=utc("2026-12-05 10:00"))      # earlier today: still upcoming
        self.add("2026-12-05 15:00", now=utc("2026-12-04 10:00"))      # yesterday: past
        self.add("2026-12-09 10:00")
        now = utc("2026-12-06 18:00")
        self.assertEqual([a["date"] for a in ap.list_appointments(self.coll, now=now)], ["2026-12-06", "2026-12-09"])
        self.assertEqual([a["date"] for a in ap.list_appointments(self.coll, past=True, now=now)], ["2026-12-05"])


class ReminderTests(Base):
    def reminders(self):
        return [t for t, _, _ in self.sent if t.startswith("⏰")]

    def test_two_hours_and_thirty_minutes_once_each(self):
        self.add("2026-12-07 15:00")
        self.sent.clear()
        ap.run_due(self.coll, now=utc("2026-12-07 12:30"))
        self.assertEqual(self.reminders(), [])
        ap.run_due(self.coll, now=utc("2026-12-07 13:00"))
        ap.run_due(self.coll, now=utc("2026-12-07 13:01"))
        self.assertEqual(self.reminders(), ["⏰ Appointment in 2 hours — 3:00 PM"])
        ap.run_due(self.coll, now=utc("2026-12-07 14:30"))
        ap.run_due(self.coll, now=utc("2026-12-07 14:35"))
        self.assertEqual(self.reminders()[1:], ["⏰ Appointment in 30 minutes — 3:00 PM"])
        self.assertEqual(self.sent[-1][2], "high")

    def test_moving_rearms_and_late_bookings_skip_reminders_already_covered(self):
        item = self.add("2026-12-07 15:00")
        ap.run_due(self.coll, now=utc("2026-12-07 13:00"))
        self.sent.clear()
        ap.update(self.coll, item["id"], {"date": "2026-12-07", "time": "17:00", "customer": "Ms Tan"},
                  now=utc("2026-12-07 13:10"))
        ap.run_due(self.coll, now=utc("2026-12-07 15:00"))
        self.assertEqual(self.reminders(), ["⏰ Appointment in 2 hours — 5:00 PM"])
        # booked 1 hour ahead: the 2-hour reminder is skipped, the 30-minute one comes
        self.sent.clear()
        self.add("2026-12-07 20:00", now=utc("2026-12-07 19:00"))
        ap.run_due(self.coll, now=utc("2026-12-07 19:01"))
        self.assertEqual(self.reminders(), [])
        ap.run_due(self.coll, now=utc("2026-12-07 19:30"))
        self.assertEqual(self.reminders(), ["⏰ Appointment in 30 minutes — 8:00 PM"])

    def test_cancelled_get_no_reminders(self):
        item = self.add("2026-12-07 15:00")
        ap.update(self.coll, item["id"], {"date": "2026-12-07", "time": "15:00", "customer": "Ms Tan",
                                          "status": "cancelled"}, now=utc("2026-12-06 12:00"))
        self.sent.clear()
        ap.run_due(self.coll, now=utc("2026-12-07 13:00"))
        ap.run_due(self.coll, now=utc("2026-12-07 14:30"))
        self.assertEqual(self.reminders(), [])

    def test_nightly_summary(self):
        self.add("2026-12-07 15:00", customer="Ms Tan")
        self.add("2026-12-07 11:00", customer="Mr Lim")
        self.add("2026-12-08 11:00", customer="Later")
        self.sent.clear()
        ap.run_due(self.coll, now=utc("2026-12-06 21:59"))
        self.assertEqual(self.sent, [])
        ap.run_due(self.coll, now=utc("2026-12-06 22:00"))
        ap.run_due(self.coll, now=utc("2026-12-06 22:30"))
        self.assertEqual(len(self.sent), 1)
        title, message, _ = self.sent[0]
        self.assertEqual(title, "Tomorrow (Mon 7 Dec): 2 appointments")
        self.assertLess(message.index("Mr Lim"), message.index("Ms Tan"))
        self.assertNotIn("Later", message)
        self.assertIn("11:00 AM", message)
        # a night with nothing the next day sends nothing
        self.sent.clear()
        ap.run_due(self.coll, now=utc("2026-12-08 22:00"))
        self.assertEqual(self.sent, [])


def jpeg_bytes(width=1200, height=800):
    import io
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (200, 120, 40)).save(buffer, "JPEG")
    return buffer.getvalue()


class LocalDataDir:
    """Photos go to a temporary data folder during the test."""

    def setUp(self):
        import os
        import tempfile
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"DATA_DIR": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()
        super().tearDown()


class PhotoTests(LocalDataDir, Base):
    def test_add_list_remove_and_delete_with_appointment(self):
        import io
        from pathlib import Path
        from luxury_app import local_files
        item = self.add()
        key = ap.save_photo(self.coll, item["id"], "WhatsApp 1.PNG", "image/png", io.BytesIO(b"png"), by="Yen")
        self.assertTrue(key.startswith(f"appointments/{item['id']}/"))
        self.assertTrue(key.endswith("-WhatsApp-1.png"))
        self.assertEqual((Path(self.tmp.name) / key).read_bytes(), b"png")
        ap.photos_added(self.coll, item["id"], 1, by="Yen")
        self.assertEqual(self.sent[-1][0], "📷 1 photo added by Yen")
        url = lambda k, size: f"/p/{k}?size={size}"
        listed = ap.list_appointments(self.coll, now=utc("2026-12-06 10:00"), photo_url=url)[0]
        self.assertEqual(listed["photos"], [{"key": key, "thumb": f"/p/{key}?size=thumb",
                                             "preview": f"/p/{key}?size=preview",
                                             "original": f"/p/{key}?size=original", "by": "Yen"}])
        self.assertEqual(listed["updated_by"], "Yen")
        for bad in [("a.pdf", "application/pdf", b"x"), ("empty.jpg", "image/jpeg", b"")]:
            with self.assertRaises(ap.AppointmentError):
                ap.save_photo(self.coll, item["id"], bad[0], bad[1], io.BytesIO(bad[2]))
        with patch.object(ap, "MAX_PHOTO_BYTES", 10), self.assertRaises(ap.AppointmentError):
            ap.save_photo(self.coll, item["id"], "big.jpg", "image/jpeg", io.BytesIO(b"x" * 11))
        self.assertEqual(len(list((Path(self.tmp.name) / "appointments" / item["id"]).iterdir())), 1)  # no leftovers

        ap.remove_photo(self.coll, item["id"], key, by="Miffy")
        self.assertEqual(self.sent[-1][0], "🗑 Photo removed by Miffy")
        self.assertFalse(local_files.exists(key))

        second = ap.save_photo(self.coll, item["id"], "bag.jpg", "image/jpeg", io.BytesIO(jpeg_bytes()))
        local_files.sized(second, "thumb")                    # a cached copy exists too
        ap.delete(self.coll, item["id"])
        self.assertFalse(local_files.exists(second))
        self.assertEqual([p for p in Path(self.tmp.name).rglob("*") if p.is_file()], [])

    def test_photo_missing_on_disk_is_skipped(self):
        item = self.add()
        self.coll.update_one({}, {"$push": {"photos": {"key": "appointments/x/gone.jpg", "at": utc("2026-12-06 10:00")}}})
        listed = ap.list_appointments(self.coll, now=utc("2026-12-06 10:00"), photo_url=lambda k, s: k)[0]
        self.assertEqual(listed["photos"], [])


class LocalFileTests(LocalDataDir, unittest.TestCase):
    def test_keys_cannot_leave_the_data_folder(self):
        from luxury_app import local_files
        for bad in ["../x.jpg", "a/../../x.jpg", "/etc/passwd", "a//b.jpg", ".hidden", "a/.cache", ""]:
            with self.assertRaises(ValueError, msg=bad):
                local_files.path_for(bad)
            self.assertFalse(local_files.exists(bad))

    def test_sizes_and_unreadable_images(self):
        import io
        from PIL import Image
        from luxury_app import local_files
        local_files.save("t/a.jpg", io.BytesIO(jpeg_bytes(3000, 1000)), 10 ** 8)
        with Image.open(local_files.sized("t/a.jpg", "thumb")) as im:
            self.assertEqual(im.size, (400, 133))
        with Image.open(local_files.sized("t/a.jpg", "preview")) as im:
            self.assertEqual(im.size, (1600, 533))
        self.assertEqual(local_files.sized("t/a.jpg", "original"), local_files.path_for("t/a.jpg"))
        local_files.save("t/b.heic", io.BytesIO(b"not an image"), 100)
        self.assertEqual(local_files.sized("t/b.heic", "thumb"), local_files.path_for("t/b.heic"))


class RouteTests(LocalDataDir, Base):
    def setUp(self):
        super().setUp()
        from luxury_app.auth import require_login
        from luxury_app.routes.appointments import register
        from luxury_app.security import init_csrf
        self.app = Flask(__name__, template_folder="../templates")
        self.app.secret_key = "t"
        init_csrf(self.app)
        register(self.app, self.coll)
        self.app.add_url_rule("/login", "login", lambda: "login")
        require_login(self.app, mongomock.MongoClient().db.users)
        self.client = self.app.test_client()
        self.token = ap.get_token(self.coll)

    def csrf(self):
        with self.client.session_transaction() as s:
            return s.get("_csrf_token")

    def test_link_works_without_login_and_only_with_the_token(self):
        page = self.client.get(f"/schedule/{self.token}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("noindex", page.headers["X-Robots-Tag"])
        self.assertIn(b"New appointment", page.data)
        self.assertEqual(self.client.get("/schedule/wrong-token").status_code, 404)
        self.assertEqual(self.client.get("/schedule/wrong-token/list").status_code, 404)
        # the rest of the system still needs a login
        self.assertEqual(self.client.get("/appointments").status_code, 302)

        headers = {"X-CSRF-Token": self.csrf()}
        saved = self.client.post(f"/schedule/{self.token}/save", headers=headers,
                                 json={"date": "2099-01-02", "time": "15:00", "customer": "Ms Tan", "by": "Yen"}).json
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(self.client.post(f"/schedule/{self.token}/save", headers=headers, json={"date": ""}).status_code, 400)
        listed = self.client.get(f"/schedule/{self.token}/list").json["items"]
        self.assertEqual([a["customer"] for a in listed], ["Ms Tan"])
        self.assertEqual(self.client.post(f"/schedule/{self.token}/save", json={"date": "2099-01-02", "time": "15:00"}).status_code, 400)
        self.assertTrue(self.client.post(f"/schedule/{self.token}/delete", headers=headers,
                                         json={"id": saved["item"]["id"], "by": "Yen"}).json["ok"])
        # a replaced link stops working at once
        ap.new_token(self.coll)
        self.assertEqual(self.client.get(f"/schedule/{self.token}").status_code, 404)


    def test_photo_upload_view_and_delete(self):
        import io
        self.client.get(f"/schedule/{self.token}")
        headers = {"X-CSRF-Token": self.csrf()}
        item = self.client.post(f"/schedule/{self.token}/save", headers=headers,
                                json={"date": "2099-01-02", "time": "15:00", "customer": "Ms Tan"}).json["item"]
        upload = lambda data, name="bag.jpg", h=headers: self.client.post(
            f"/schedule/{self.token}/photo-upload", headers=h, content_type="multipart/form-data",
            data={"id": item["id"], "by": "Yen", "file": (io.BytesIO(data), name)})
        self.assertEqual(upload(jpeg_bytes(), h={}).status_code, 400)          # CSRF required
        self.assertEqual(upload(b"%PDF", "a.pdf").status_code, 400)
        self.assertTrue(upload(jpeg_bytes()).json["ok"])
        data = self.client.get(f"/schedule/{self.token}/list").json
        self.assertTrue(data["photos_enabled"])
        photo = data["items"][0]["photos"][0]
        thumb = self.client.get(photo["thumb"])
        self.assertEqual((thumb.status_code, thumb.mimetype), (200, "image/jpeg"))
        self.assertLess(len(thumb.data), len(jpeg_bytes()))
        thumb.close()
        original = self.client.get(photo["original"])
        self.assertEqual(original.data, jpeg_bytes())
        original.close()
        # the photo needs the secret link, and only appointment photos are served
        self.assertEqual(self.client.get(photo["original"].replace(self.token, "wrong")).status_code, 404)
        self.assertEqual(self.client.get(f"/schedule/{self.token}/photo/other/x.jpg").status_code, 404)
        self.assertEqual(self.client.get(f"/schedule/{self.token}/photo/appointments/../../.env").status_code, 404)
        self.assertTrue(self.client.post(f"/schedule/{self.token}/photo-delete", headers=headers,
                                         json={"id": item["id"], "key": photo["key"], "by": "Yen"}).json["ok"])
        self.assertEqual(self.client.get(photo["original"]).status_code, 404)


if __name__ == "__main__":
    unittest.main()
