import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from decimal import Decimal as D
import tempfile
from unittest.mock import Mock, patch

from main9_plan.model import digest
from main9_plan.online import save
from main9_plan.review import make_review, public_review, order_body, submit_plan, wait_for_cash, fund_buys, cli, REVIEW_NAME

NOW = datetime(2026, 12, 28, 15, 30, tzinfo=timezone.utc)
BUY = {"symbol": "KO", "side": "BUY", "usd": "12.34", "fee": "0.01234"}
BUY2 = {**BUY, "symbol": "LIN", "usd": "15.00"}
SELL = {"symbol": "V", "side": "SELL", "quantity": "0.123456", "estimated_net": "24.00"}


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.reader = Mock(account="1")
        self.state = {"version": 1, "account": digest(["main9", "1"]),
                      "shadow": {"date": "2026-12-24", "decision": True}}
        self.holdings = {"KO":["0","0"]}
        self.review = make_review(self.state, [BUY, BUY2], NOW,self.holdings)
        save(self.folder / REVIEW_NAME, self.review)
        self.sender = Mock(side_effect=["id-1","id-2","id-3"])
        self.waiter = Mock(return_value=D("1000"))
        cal = Mock()
        cal.session_close.return_value = NOW + timedelta(hours=1)
        self.calendar = patch("main9_plan.review.boundary",
                              return_value=(cal, NOW-timedelta(hours=1), NOW.date()))
        self.calendar.start()
        self.addCleanup(self.calendar.stop)
        self.fresh = patch("main9_plan.review.current_plan", return_value=(self.state, [BUY, BUY2], self.holdings))
        self.mock_fresh = self.fresh.start()
        self.addCleanup(self.fresh.stop)

    def submit(self, approved=None, now=NOW):
        return submit_plan(self.folder, self.reader, lambda: now,
                           self.review if approved is None else approved, self.sender, self.waiter)

    def test_order_contract_exact_buy_and_sell(self):
        self.assertEqual(order_body(BUY), {"symbol": "KO", "side": "BUY",
                                         "orderType": "MARKET", "orderAmount": "12.34"})
        self.assertEqual(order_body(SELL)["quantity"], "0.123456")
        with self.assertRaisesRegex(ValueError, "symbol"):
            order_body({**BUY, "symbol": "XXX"})

    def test_whole_approved_plan_once(self):
        result = self.submit()
        self.assertEqual(result, {"submitted": 2, "status": "accepted_not_filled"})
        self.assertEqual(self.sender.call_count,2)
        bodies = [c.args[1] for c in self.sender.call_args_list]
        self.assertEqual([x["orderAmount"] for x in bodies], ["12.34", "15.00"])
        self.assertNotEqual(bodies[0]["clientOrderId"], bodies[1]["clientOrderId"])
        with self.assertRaisesRegex(ValueError, "already attempted"):
            self.submit()
        renewed = make_review(self.state,[BUY,BUY2],NOW+timedelta(seconds=10),self.holdings)
        save(self.folder/REVIEW_NAME,renewed)
        with self.assertRaisesRegex(ValueError, "already attempted"):
            self.submit(renewed,now=NOW+timedelta(seconds=10))
        self.assertEqual(self.sender.call_count,2)

    def test_mixed_batch_waits_for_confirmed_sells_before_buying(self):
        approved = make_review(self.state, [SELL, BUY, BUY2], NOW,self.holdings)
        save(self.folder / REVIEW_NAME, approved)
        self.mock_fresh.return_value = self.state, [SELL, BUY, BUY2], self.holdings
        events = []
        self.sender.side_effect = lambda reader, body: events.append(body["side"]) or f"id-{len(events)}"
        def gate(reader, sells, buys):
            events.append("verified_funds")
            self.assertEqual(sells[0][0], "id-1")
            self.assertEqual(len(buys),2)
            return D("1000")
        self.waiter.side_effect = gate
        self.assertEqual(self.submit(approved)["submitted"],3)
        self.assertEqual(events,["SELL","verified_funds","BUY","BUY"])

    def test_insufficient_or_unconfirmed_sale_never_submits_buys(self):
        approved=make_review(self.state,[SELL,BUY],NOW,self.holdings)
        save(self.folder/REVIEW_NAME,approved)
        self.mock_fresh.return_value=self.state,[SELL,BUY],self.holdings
        self.waiter.side_effect=ValueError("sale or cash not confirmed")
        with self.assertRaisesRegex(ValueError,"submitted 1 of 2"):
            self.submit(approved)
        self.sender.assert_called_once()

    def test_cash_gate_checks_exact_sell_fill_and_usd(self):
        body=order_body(SELL)
        reader=Mock(token="fixture",account="1")
        row={"orderId":"fixture-order","symbol":"V","side":"SELL","currency":"USD",
             "status":"PENDING","execution":{"filledQuantity":"0"}}
        reader.fetch.side_effect=[{"result":row},{"result":{**row,"status":"FILLED",
                               "execution":{"filledQuantity":body["quantity"]}}}]
        reader.get.return_value={"currency":"USD","cashBuyingPower":"100"}
        with patch("main9_plan.review.time.sleep"):
            self.assertEqual(wait_for_cash(reader,[("fixture-order",body)],[order_body(BUY)]),D("100"))
        self.assertEqual(reader.fetch.call_count,2)
        reader.get.assert_called_once_with("buying-power",currency="USD")

    def test_small_funding_shortfall_scales_approved_buy_maxima(self):
        from main9_plan import FEE,RESERVE
        buys=[order_body(BUY),order_body(BUY2)]
        planned=sum(D(b["orderAmount"]) for b in buys)*(1+FEE)+RESERVE
        cash=planned-D(".00852")
        funded=fund_buys(buys,cash)
        self.assertEqual(len(funded),2)
        self.assertTrue(all(D(a["orderAmount"])<=D(b["orderAmount"]) for a,b in zip(funded,buys)))
        self.assertLessEqual(sum(D(b["orderAmount"]) for b in funded)*(1+FEE)+RESERVE,cash)
        self.assertEqual(fund_buys(buys,D("0.50")),[])

    def test_changed_or_expired_approval_never_submit(self):
        with self.assertRaisesRegex(ValueError, "plan changed"):
            self.submit({**self.review, "proposals":[BUY]})
        with self.assertRaisesRegex(ValueError, "expired"):
            self.submit(now=NOW+timedelta(minutes=6))
        self.sender.assert_not_called()

    def test_price_jitter_keeps_exact_approved_amount(self):
        self.mock_fresh.return_value = self.state, [{**BUY, "usd":"12.35"},BUY2], self.holdings
        self.submit()
        self.assertEqual(self.sender.call_args_list[0].args[1]["orderAmount"],"12.34")

    def test_changed_direction_holdings_or_model_never_submit(self):
        self.mock_fresh.return_value = self.state, [SELL,BUY2], self.holdings
        with self.assertRaisesRegex(ValueError, "directions changed"):
            self.submit()
        self.mock_fresh.return_value = self.state, [BUY,BUY2], {"KO":["1","1"]}
        with self.assertRaisesRegex(ValueError, "holdings"):
            self.submit()
        self.mock_fresh.return_value = {**self.state, "a":"changed"}, [BUY,BUY2], self.holdings
        with self.assertRaisesRegex(ValueError, "model state changed"):
            self.submit()
        self.sender.assert_not_called()

    def test_partial_ambiguity_never_retries(self):
        self.sender.side_effect = ["id-1", TimeoutError()]
        with self.assertRaisesRegex(ValueError, "submitted 1 of 2"):
            self.submit()
        with self.assertRaisesRegex(ValueError, "already attempted"):
            self.submit()
        self.assertEqual(self.sender.call_count,2)

    def test_noninteractive_submit_stops_before_reader(self):
        with patch("main9_plan.review.sys.stdin.isatty", return_value=False), \
                patch("main9_plan.review.Reader") as broker:
            self.assertEqual(cli(["--state-dir",str(self.folder)]), 2)
        broker.assert_not_called()

    def test_single_plan_approval_and_no_public_ids(self):
        self.assertNotIn("review_id",public_review(self.review))
        self.assertNotIn("order",public_review(self.review)["proposals"][0])
        with patch("main9_plan.review.sys.stdin.isatty",return_value=True), \
             patch("main9_plan.review.sys.stdout.isatty",return_value=True), \
             patch("main9_plan.review.Reader",return_value=self.reader), \
             patch("main9_plan.review.refresh_review",return_value=self.review), \
             patch("main9_plan.review.submit_plan",return_value={"submitted":2}) as send, \
             patch("builtins.input",return_value="n") as approve:
            self.assertEqual(cli(["--state-dir",str(self.folder)]),0)
            approve.assert_called_once()
            send.assert_not_called()
            approve.return_value="y"
            self.assertEqual(cli(["--state-dir",str(self.folder)]),0)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[3],self.review)

    def test_review_displays_all_weights_even_without_orders(self):
        from io import StringIO
        from main9_plan.online import weight_report
        from main9_plan.review import refresh_review
        weights = weight_report((D("100"), {}, D("100")), [.16,.16,.16,.16,.16,.20])
        self.mock_fresh.return_value = self.state, [], self.holdings, weights
        refreshed = refresh_review(self.folder, self.reader, lambda: NOW)
        self.assertEqual(refreshed["weights"], weights)
        self.mock_fresh.assert_called_with(self.folder, self.reader, unittest.mock.ANY, include_weights=True)
        output = StringIO()
        with patch("main9_plan.review.sys.stdin.isatty", return_value=True), \
             patch("main9_plan.review.sys.stdout", output), \
             patch.object(output, "isatty", return_value=True), \
             patch("main9_plan.review.Reader", return_value=self.reader), \
             patch("main9_plan.review.refresh_review", return_value=refreshed), \
             patch("main9_plan.review.submit_plan") as send:
            self.assertEqual(cli(["--state-dir", str(self.folder)]), 0)
            send.assert_not_called()
        table = output.getvalue()
        for symbol in ("V", "KO", "LIN", "KMI", "TMO", "BOXX", "USD", "Total"):
            self.assertIn(symbol, table)
        self.assertLess(table.index("Current %"), table.index("No orders."))

    def test_empty_plan_does_not_request_approval(self):
        empty=make_review(self.state,[],NOW)
        with patch("main9_plan.review.sys.stdin.isatty",return_value=True), \
             patch("main9_plan.review.sys.stdout.isatty",return_value=True), \
             patch("main9_plan.review.Reader",return_value=self.reader), \
             patch("main9_plan.review.refresh_review",return_value=empty), \
             patch("main9_plan.review.submit_plan") as send, patch("builtins.input") as approve:
            self.assertEqual(cli(["--state-dir",str(self.folder)]),0)
            approve.assert_not_called()
            send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
