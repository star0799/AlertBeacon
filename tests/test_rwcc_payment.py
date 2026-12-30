import json
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

import bot_server as bot


class PaymentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.log = Path(directory.name) / "rwcc_payments.jsonl"
        self.enterContext(patch.object(bot, "STATE_DIR", directory.name))
        self.enterContext(patch.object(bot, "PENDING_RWCC_CONFIRM_FILE", directory.name + "/pending.json"))
        self.enterContext(patch.object(bot, "PENDING_RWCC_CONFIRM_LOCK", directory.name + "/pending.lock"))
        self.enterContext(patch.object(bot, "PUBLIC_BASE_URL", "https://test.invalid"))
        self.enterContext(patch.object(bot, "_rwcc_forms", {}))
        self.enterContext(patch.object(bot.threading, "Timer"))
        self.enterContext(patch.object(bot, "get_latest_access_token", return_value="secret-token"))
        self.request = self.enterContext(patch.object(bot, "request_cruise"))
        self.refresh = self.enterContext(patch.object(bot, "_refresh_booking_for_payment"))
        self.enterContext(patch.object(bot.time, "sleep"))
        self.response = self.request.return_value
        self.response.status_code = 400
        self.response.json.return_value = {}

    def pay(self):
        result, status = bot._pay_port_charge_with_rwcc(12345678, "2026-12-30T03:00:00Z", "2")
        self.request.assert_called_once()
        raw = self.log.read_text(encoding="utf-8")
        for private in ("secret-token", "12345678", "private@example.com"):
            self.assertNotIn(private, raw + str(result.get("error")))
        return result, status, json.loads(raw)

    def test_payment(self):
        self.response.status_code = 200
        self.refresh.return_value = ({"port_charge_status": "paid"}, None)
        result, status, entry = self.pay()
        self.assertEqual(self.request.call_args.kwargs["json"], {
            "booking_id": 12345678,
            "recordUpdatedTime": "2026-12-30T03:00:00Z",
            "payment_method": [{"payment_for": "Port Charge", "payment_method": "RWCC Points"}],
        })
        self.assertEqual((result["ok"], status, entry["reason"]), (True, 200, "paid"))

    def test_validation_error(self):
        self.response.json.return_value = {
            "code": "400", "message": ["payment_method.0.payment_for invalid private@example.com"]
        }
        result, status, entry = self.pay()
        self.assertEqual(status, 502)
        self.assertIn("payment_for", result["error"])
        self.assertIn(entry["trace"], result["error"])
        self.assertEqual(entry["response"]["fields"], ["payment_method.0.payment_for"])

    def test_timeout(self):
        self.request.side_effect = TimeoutError("secret-token")
        result, _, entry = self.pay()
        self.assertIn(entry["trace"], result["error"])
        self.assertEqual(entry["reason"], "TimeoutError")

    def test_unpaid(self):
        self.response.status_code = 200
        self.refresh.return_value = ({"port_charge_status": "unpaid"}, None)
        result, _, entry = self.pay()
        self.assertFalse(result["ok"])
        self.assertEqual(entry["reason"], "payment_unconfirmed")

    def gateway(self):
        self.response.status_code = 201
        self.response.json.return_value = {"cybersource_response": {
            "endPoint": "https://example.invalid/secret-token",
            "config": {"amount": "0.00", "currency": "TWD", "transaction_type": "sale",
                       "signature": "secret-token", "bill_to_email": "private@example.com"},
        }}

    def test_gateway_unpaid(self):
        self.gateway()
        self.refresh.return_value = ({"port_charge_status": "unpaid"}, None)
        result, _, entry = self.pay()
        self.assertFalse(result["ok"])
        self.assertNotIn("信用卡", result["error"])
        self.assertIn("TWD 0.00", result["error"])
        self.assertEqual(entry["response"]["transaction_type"], "sale")
        self.assertEqual(entry["response"]["port_charge_status"], "unpaid")

    def test_gateway_paid_after_refresh(self):
        self.gateway()
        self.refresh.side_effect = [
            ({"port_charge_status": "pending"}, None),
            ({"port_charge_status": "paid", "payment_method": "RWCC Points"}, None),
        ]
        result, status, entry = self.pay()
        self.assertEqual((status, entry["reason"]), (200, "paid"))
        self.assertIn("客房積分", result["summary_text"])

    def test_already_paid(self):
        self.refresh.return_value = ({"port_charge_status": "paid"}, "time")
        with patch.object(bot, "_get_rwcc_pending", return_value={
            "booking_id": 12345678, "recordUpdatedTime": "time"
        }), patch.object(bot, "_pop_rwcc_pending", return_value=True) as claim:
            result, _ = bot._continue_rwcc_pending("test", True)
            self.assertTrue(result["ok"])
            claim.assert_called_once()
            self.request.assert_not_called()

    def gratuity(self):
        self.gateway()
        cs = self.response.json.return_value["cybersource_response"]
        cs["endPoint"] = "https://secureacceptance.cybersource.com/pay"
        cs["config"].update(amount="1600", transaction_uuid="mock-uuid")
        summary = {
            "payment_method": "RWCC Points", "port_charge_status": "unpaid",
            "cabin_fare": 1, "departure_date": "2027-01-06",
            "gratuity_charge_mode": [{"credit_card_amount": 1600, "currency": "TWD"}],
            "port_charge_mode": {"rwcc_points": 1, "port_charge_passengers": {
                "rwcc_points": [{"port_charge": 1300}]}},
        }
        self.refresh.return_value = (summary, "2026-12-30T03:00:00Z")
        return cs

    def test_line_gratuity_checkout(self):
        self.gratuity()
        with patch.object(bot, "_fetch_customer_report", return_value={"cabin_credits": 2}):
            offer = bot._get_rwcc_confirmation_offer("test", self.refresh.return_value[0])
        self.assertIn("TWD 1,600.00", offer["prompt_text"])
        bot._save_rwcc_pending("test", {
            "booking_id": 12345678, "recordUpdatedTime": "time",
            "required_rwcc_points": "1", "expires_at": int(bot.time.time()) + 300,
        })
        result, status = bot._continue_rwcc_pending("test", True)
        self.assertEqual(status, 200)
        self.assertTrue(result["payment_pending"])
        self.assertIsNone(bot._get_rwcc_pending("test"))
        self.assertIn("2 點客房積分", result["summary_text"])
        self.assertIn("TWD 1,600.00", result["summary_text"])
        self.assertIn(result["pay_url"], result["summary_text"])
        path = result["pay_url"].removeprefix("https://test.invalid")
        client = bot.app.test_client()
        for _ in range(2):
            preview = client.get(path)
            self.assertEqual(preview.status_code, 200)
            self.assertNotIn(b"secret-token", preview.data)
        response = client.post(path)
        self.assertIn(b"secureacceptance.cybersource.com/pay", response.data)
        self.assertIn(b"secret-token", response.data)
        self.assertEqual(client.post(path).status_code, 410)
        self.assertNotIn("secret-token", self.log.read_text(encoding="utf-8"))
        self.request.assert_called_once()

    def test_expired_link(self):
        self.gratuity()
        result, _, _ = self.pay()
        with patch.object(bot.time, "time", return_value=bot.time.time() + 301):
            path = result["pay_url"].removeprefix("https://test.invalid")
            self.assertEqual(bot.app.test_client().post(path).status_code, 410)

    def test_line_yes_message(self):
        self.gratuity()
        bot._save_rwcc_pending("test", {
            "booking_id": 12345678, "recordUpdatedTime": "time",
            "required_rwcc_points": "1", "expires_at": int(bot.time.time()) + 300,
        })
        event = SimpleNamespace(source=SimpleNamespace(user_id="test"),
                                message=SimpleNamespace(text="是"), reply_token="reply")
        with patch.object(bot, "add_cruise_user"), patch.object(bot, "feature_enabled", return_value=True), \
                patch.object(bot, "cruise_line_bot_api") as line:
            bot.handle_cruise_message(event)
            line.reply_message.assert_called_once()
            text = line.reply_message.call_args.args[1][0].text
            self.assertIn("https://test.invalid/cruise/rwcc/", text)
            self.assertIn("TWD 1,600.00", text)
            self.assertNotIn("secret-token", text)
            self.request.assert_called_once()

    def test_wrong_amount(self):
        self.gratuity()["config"]["amount"] = "2900"
        self.assertFalse(self.pay()[0]["ok"])
        self.assertFalse(bot._rwcc_forms)

    def test_wrong_gateway(self):
        self.gratuity()["endPoint"] = "https://cybersource.com.example.invalid/pay"
        self.assertFalse(self.pay()[0]["ok"])

    def test_replaced_order(self):
        self.gratuity()
        with patch.object(bot, "_get_rwcc_pending", return_value={
            "booking_id": 12345678, "recordUpdatedTime": "time"
        }):
            self.assertEqual(bot._continue_rwcc_pending("test", True)[1], 409)
        self.request.assert_not_called()

    def test_non_json(self):
        self.response.json.side_effect = ValueError("private@example.com")
        result, _, entry = self.pay()
        self.assertIn("JSON", result["error"])
        self.assertEqual(entry["status"], 400)
