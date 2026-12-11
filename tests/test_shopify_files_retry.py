import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from luxury_app import shopify_files as sf

META = {"filename": "036 results.png", "mime_type": "image/png", "size": 1000}
SINCE = datetime(2026, 12, 11, 10, 41, 0, tzinfo=timezone.utc)


def node(name, file_id="gid://shopify/MediaImage/1", status="READY"):
    url = f"https://cdn.shopify.com/s/files/1/files/{name}?v=1" if name else None
    return {"id": file_id, "fileStatus": status, "image": {"url": url} if url else None}


class FindRecentFileTests(unittest.TestCase):
    def test_matches_shopify_renamed_file_created_after_the_upload(self):
        with patch.object(sf, "shopify_gql", return_value={"files": {"nodes": [node("036_results_dc2067e8.png")]}}) as gql:
            found = sf.find_recent_file("036 results.png", SINCE)
        self.assertEqual(found["id"], "gid://shopify/MediaImage/1")
        query = gql.call_args[0][1]["query"]
        self.assertIn("filename:036*", query)
        self.assertIn("created_at:>='2026-12-11T10:40:55Z'", query)

    def test_other_names_and_short_names_do_not_match(self):
        with patch.object(sf, "shopify_gql", return_value={"files": {"nodes": [node("0369_other.png")]}}):
            self.assertIsNone(sf.find_recent_file("036 results.png", SINCE))
        with patch.object(sf, "shopify_gql") as gql:
            self.assertIsNone(sf.find_recent_file("图.png", SINCE))
            gql.assert_not_called()

    def test_still_processing_file_without_url_counts(self):
        with patch.object(sf, "shopify_gql", return_value={"files": {"nodes": [node(None, status="UPLOADED")]}}):
            self.assertEqual(sf.find_recent_file("036 results.png", SINCE)["fileStatus"], "UPLOADED")


class RetryCreateTests(unittest.TestCase):
    def test_retry_returns_existing_file_without_creating(self):
        with patch.object(sf, "find_recent_file", return_value=node("036_results_dc2067e8.png", "gid://x/9")), \
             patch.object(sf, "_create_shopify_file") as create:
            result = sf.create_shopify_content_file("res://1", META, retry_since=SINCE)
        create.assert_not_called()
        self.assertEqual((result["shopify_file_id"], result["already_created"]), ("gid://x/9", True))

    def test_retry_creates_when_nothing_found_or_lookup_fails(self):
        for lookup in ({"return_value": None}, {"side_effect": RuntimeError("down")}):
            with patch.object(sf, "find_recent_file", **lookup), \
                 patch.object(sf, "_create_shopify_file", return_value={"id": "gid://new", "fileStatus": "READY"}) as create:
                result = sf.create_shopify_content_file("res://1", META, retry_since=SINCE)
            create.assert_called_once()
            self.assertEqual(result["shopify_file_id"], "gid://new")

    def test_first_attempt_never_looks_up(self):
        with patch.object(sf, "find_recent_file") as find, \
             patch.object(sf, "_create_shopify_file", return_value={"id": "gid://new", "fileStatus": "READY"}):
            sf.create_shopify_content_file("res://1", META)
        find.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class FastCreateAndStatusTests(unittest.TestCase):
    def test_wait_false_skips_the_status_polling(self):
        with patch.object(sf, "_create_shopify_file", return_value={"id": "gid://shopify/MediaImage/5",
                                                                     "fileStatus": "UPLOADED"}), \
             patch.object(sf, "_wait_for_file_status") as wait:
            result = sf.create_shopify_content_file("res://1", META, wait=False)
        wait.assert_not_called()
        self.assertEqual(result["file_status"], "UPLOADED")
        with patch.object(sf, "_create_shopify_file", return_value={"id": "gid://shopify/MediaImage/5",
                                                                     "fileStatus": "UPLOADED"}), \
             patch.object(sf, "_wait_for_file_status", side_effect=lambda c: {**c, "fileStatus": "READY"}) as wait:
            self.assertEqual(sf.create_shopify_content_file("res://1", META)["file_status"], "READY")
        wait.assert_called_once()

    def test_file_statuses_batches_and_ignores_bad_ids(self):
        ids = [f"gid://shopify/MediaImage/{i}" for i in range(150)] + ["nonsense", 7]
        calls = []

        def gql(query, variables):
            calls.append(len(variables["ids"]))
            return {"nodes": [{"id": i, "fileStatus": "READY"} for i in variables["ids"]] + [None]}

        with patch.object(sf, "shopify_gql", side_effect=gql):
            statuses = sf.file_statuses(ids)
        self.assertEqual(calls, [100, 50])
        self.assertEqual(len(statuses), 150)
        self.assertEqual(statuses["gid://shopify/MediaImage/3"], "READY")


class StatusRouteTests(unittest.TestCase):
    def test_status_endpoint(self):
        from flask import Flask
        from luxury_app.routes.shopify_files import register

        app = Flask(__name__, template_folder="../templates")
        app.secret_key = "test-secret"
        register(app)
        with app.test_client() as client, \
                patch("luxury_app.routes.shopify_files.file_statuses",
                      return_value={"gid://shopify/MediaImage/1": "FAILED"}):
            ok = client.post("/shopify/files/bulk-upload/status", json={"ids": ["gid://shopify/MediaImage/1"]})
            bad = client.post("/shopify/files/bulk-upload/status", json={"ids": "x"})
        self.assertEqual(ok.json, {"ok": True, "statuses": {"gid://shopify/MediaImage/1": "FAILED"}})
        self.assertEqual(bad.status_code, 400)
