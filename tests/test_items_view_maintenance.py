import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from flask import Flask

from luxury_app import items_view_maintenance as maintenance
from luxury_app.auth import ROLE_ADMIN, ROLE_STAFF
from luxury_app.routes.dashboard import register as register_dashboard


class FakeLogs:
    def __init__(self):
        self.finished = None

    def insert_one(self, document):
        self.started = document
        return SimpleNamespace(inserted_id="log-1")

    def update_one(self, query, update):
        self.finished = update["$set"]
        return SimpleNamespace(modified_count=1)


class FakeLocks:
    def __init__(self):
        self.released = None

    def update_one(self, query, update):
        self.released = update
        return SimpleNamespace(modified_count=1)


class FakeOpenAIResponse:
    def __init__(self, payload, status_code=200, headers=None):
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {}
        self.text = ""

    def json(self):
        return self._payload


class ItemsViewMaintenanceTests(unittest.TestCase):
    def test_sold_cost_is_derived_from_sale_price(self):
        with patch(
            "luxury_app.items_view_maintenance.random.randint",
            return_value=12,
        ):
            self.assertEqual(maintenance._cost_from_sold_price(1120), 1000)

    def test_invalid_translation_output_is_retried_before_succeeding(self):
        responses = [
            FakeOpenAIResponse({"output_text": "香奈儿 CF"}),
            FakeOpenAIResponse({"output_text": ""}),
            FakeOpenAIResponse({"output_text": "Chanel Classic Flap"}),
        ]
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False), patch(
            "luxury_app.items_view_maintenance.requests.post",
            side_effect=responses,
        ) as post:
            translated = maintenance.translate_product_name("香奈儿 CF")

        self.assertEqual(translated, "Chanel Classic Flap")
        self.assertEqual(post.call_count, 3)

    def test_sold_maintenance_restores_source_price_and_sets_cost(self):
        items_view = MagicMock()
        items_view.find.return_value = [{
            "_id": "item-1",
            "sold_record": [{"sold_price": 1}],
        }]
        items_view.bulk_write.side_effect = [
            SimpleNamespace(modified_count=1),
            SimpleNamespace(modified_count=1),
        ]
        source_docs = [{
            "_id": "item-1",
            "status": "SOLD",
            "sold_record": [{"sold_price": 1120, "sold_currency": "SGD"}],
        }]

        with patch(
            "luxury_app.items_view_maintenance.random.randint",
            return_value=12,
        ):
            changed = maintenance._sync_sold_financials(
                items_view, source_docs
            )

        self.assertEqual(changed["sold_prices_restored"], 1)
        self.assertEqual(changed["sold_costs_recalculated"], 1)
        price_op = items_view.bulk_write.call_args_list[0].args[0][0]
        cost_op = items_view.bulk_write.call_args_list[1].args[0][0]
        self.assertEqual(price_op._doc["$set"]["sold_record.0.sold_price"], 1120)
        self.assertEqual(cost_op._doc["$set"]["cost"], 1000)
        self.assertTrue(cost_op._doc["$set"]["changed_cost"])
        self.assertNotIn("profit", cost_op._doc["$set"])

    def test_extracts_text_from_raw_responses_api_payload(self):
        payload = {
            "output": [{
                "type": "message",
                "content": [{"type": "output_text", "text": "Lady Dior Medium"}],
            }]
        }
        self.assertEqual(
            maintenance._extract_response_text(payload),
            "Lady Dior Medium",
        )

    def test_missing_openai_key_is_a_clear_retryable_maintenance_error(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}, clear=False):
            with self.assertRaisesRegex(
                maintenance.ItemsViewMaintenanceError,
                "OPENAI_API_KEY",
            ):
                maintenance.translate_product_name("迪奥五格")

    def test_maintenance_failure_is_logged_and_never_escapes_to_flask(self):
        logs = FakeLogs()
        locks = FakeLocks()
        with patch.object(
            maintenance,
            "maintain_items_view",
            side_effect=RuntimeError("simulated maintenance failure"),
        ):
            result = maintenance.run_items_view_maintenance(
                object(),
                object(),
                logs,
                locks,
                triggered_by="scheduled",
                acquired_owner="owner-1",
            )

        self.assertEqual(result["status"], "failed")
        self.assertIn("simulated maintenance failure", result["message"])
        self.assertEqual(logs.finished["status"], "failed")
        self.assertIsNotNone(logs.finished["finished_at"])
        self.assertIsNotNone(locks.released)

    def test_quality_failure_is_logged_as_partial_completion(self):
        logs = FakeLogs()
        locks = FakeLocks()
        summary = {
            "name_failed": 1,
            "translation_fatal": False,
            "translation_error": "translation validation failed",
        }
        with patch.object(
            maintenance,
            "maintain_items_view",
            return_value=summary,
        ):
            result = maintenance.run_items_view_maintenance(
                object(),
                object(),
                logs,
                locks,
                triggered_by="scheduled",
                acquired_owner="owner-1",
            )

        self.assertEqual(result["status"], "warning")
        self.assertEqual(logs.finished["status"], "warning")

    def test_safe_error_scrubs_database_credentials_and_api_keys(self):
        error = RuntimeError(
            "mongodb+srv://user:password@example.test/ sk-secretvalue123"
        )
        message = maintenance._safe_error(error)
        self.assertNotIn("user:password", message)
        self.assertNotIn("secretvalue123", message)

    def test_manual_trigger_failure_does_not_escape_to_the_request(self):
        with patch.object(
            maintenance,
            "_acquire_job_lease",
            side_effect=RuntimeError("database temporarily unavailable"),
        ):
            started = maintenance.trigger_items_view_maintenance(
                object(), object(), object(), object(), triggered_by="admin:test"
            )
        self.assertFalse(started)

    def test_manual_route_is_admin_only_and_starts_background_work(self):
        app = Flask(__name__)
        app.secret_key = "test-secret"
        dependencies = [object(), object(), object(), object()]
        register_dashboard(
            app,
            object(),
            maintenance_items=dependencies[0],
            maintenance_items_view=dependencies[1],
            maintenance_logs=dependencies[2],
            background_jobs=dependencies[3],
        )

        with app.test_client() as client, patch(
            "luxury_app.routes.dashboard.trigger_items_view_maintenance",
            return_value=True,
        ) as trigger:
            with client.session_transaction() as session:
                session["role"] = ROLE_ADMIN
                session["username"] = "owner"
            response = client.post("/admin/items-view-maintenance/run")
            self.assertEqual(response.status_code, 302)
            trigger.assert_called_once()

            with client.session_transaction() as session:
                session["role"] = ROLE_STAFF
            response = client.post("/admin/items-view-maintenance/run")
            self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()


class SoldProfitTests(unittest.TestCase):
    """Staff-facing SOLD profit = sale price - (derived) cost, in SGD."""

    def setUp(self):
        import mongomock
        self.view = mongomock.MongoClient().db.items_view

    def _sold(self, _id, price, cost, cost_ccy="SGD", **extra):
        doc = {"_id": _id, "status": "SOLD", "cost": cost, "cost_currency": cost_ccy,
               "changed_cost": True, "sold_record": [{"sold_price": price, "sold_currency": "SGD"}]}
        doc.update(extra)
        self.view.insert_one(doc)

    def test_existing_sgd_profit_is_kept_and_others_are_recalculated(self):
        self._sold("legacy", 3000, 2700, profit=300, profit_currency="SGD")
        self._sold("rmb", 3780, 3316, profit=2500, profit_currency="RMB")
        self._sold("missing", 2880, 2667)
        self._sold("unconverted", 2880, 15000, cost_ccy="RMB", profit=900, profit_currency="RMB")
        self.view.insert_one({"_id": "shelf", "status": "ON_SHELF", "cost": 100, "cost_currency": "SGD"})

        result = maintenance._sync_sold_profit(self.view, [])

        self.assertEqual(result["sold_profits_recalculated"], 2)
        legacy = self.view.find_one({"_id": "legacy"})
        self.assertEqual((legacy["profit"], legacy["profit_currency"]), (300, "SGD"))
        self.assertNotIn("changed_profit", legacy)
        rmb = self.view.find_one({"_id": "rmb"})
        self.assertEqual((rmb["profit"], rmb["profit_currency"], rmb["changed_profit"]), (464, "SGD", True))
        self.assertEqual(self.view.find_one({"_id": "missing"})["profit"], 213)
        # Cost not yet in the sale currency: nothing sensible to subtract, left for a later run.
        self.assertEqual(self.view.find_one({"_id": "unconverted"})["profit_currency"], "RMB")
        self.assertNotIn("profit", self.view.find_one({"_id": "shelf"}))

        again = maintenance._sync_sold_profit(self.view, [])
        self.assertEqual(again["sold_profits_recalculated"], 0)

    def test_freshly_copied_sold_item_replaces_its_real_sgd_profit(self):
        # Copied from items in this run: an SGD profit here is the real one.
        self._sold("fresh", 1120, 1000, profit=777, profit_currency="SGD")
        self._sold("old", 1120, 1000, profit=50, profit_currency="SGD")

        result = maintenance._sync_sold_profit(self.view, ["fresh"])

        self.assertEqual(result["sold_profits_recalculated"], 1)
        self.assertEqual(self.view.find_one({"_id": "fresh"})["profit"], 120)
        self.assertEqual(self.view.find_one({"_id": "old"})["profit"], 50)

    def test_summary_mentions_recalculated_profits(self):
        message = maintenance._summary_message({"sold_profits_recalculated": 7})
        self.assertIn("已售利润重算 7", message)
