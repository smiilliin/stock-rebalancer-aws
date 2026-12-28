import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import main9_plan as app
from main9_plan.model import replay, policy, load_model

ROOT = Path(__file__).resolve().parents[1]
MARKET = ROOT/"examples/market.json"
START = "2019-01-02"
END = "2019-02-08"


class TestPlan(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root/"state"
        self.path = self.root/"mock.json"
        self.sample = app.read(ROOT/"examples/mock.json")

    def execute(self, day=END):
        self.sample["date"] = day
        for q in self.sample["quotes"].values():
            q["date"] = day
        self.path.write_text(json.dumps(self.sample))
        return app.run(self.path,MARKET,self.state,START,day)

    def test_disallowed_first(self):
        self.sample["holdings"]["MMM"] = dict(quantity=1,sellable=1)
        self.sample["quotes"].clear()
        with patch.object(app,"plan") as plan, patch.object(app,"replay") as advance:
            with self.assertRaisesRegex(ValueError,"MMM"):
                self.execute()
            plan.assert_not_called()
            advance.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_blocks(self):
        self.sample["open_orders"] = ["partial"]
        with self.assertRaisesRegex(ValueError,"pending"):
            self.execute()
        self.sample["open_orders"] = []
        self.sample["quotes"]["KO"]["date"] = START
        with self.assertRaisesRegex(ValueError,"stale"):
            app.validate(self.sample,END)
        del self.sample["quotes"]["KO"]
        with self.assertRaisesRegex(KeyError,"KO"):
            self.execute()
        self.assertFalse(self.state.exists())

    def test_restart(self):
        first = self.execute(START)
        self.assertAlmostEqual(first["shadow"]["target"][0],.162091505,7)
        self.assertEqual(self.execute("2019-01-03")["proposals"],[])
        self.assertEqual(self.execute("2019-02-01")["shadow"]["policy_time"],0)
        final = self.execute()
        self.assertEqual(final["shadow"]["policy_time"],5/252)
        self.assertAlmostEqual(sum(final["shadow"]["target"]),1)
        self.assertLess(final["shadow"]["target"][-1],.20)
        with patch.object(app,"plan",side_effect=AssertionError):
            self.assertEqual(self.execute(),final)
        with self.assertRaisesRegex(ValueError,"rollback"):
            self.execute(START)
        self.state = self.root/"fresh"
        self.assertEqual(self.execute(),final)

    def test_market_boundary(self):
        d = app.read(MARKET)
        del d["returns"]["2019-01-03"]
        self.assertEqual(len(list(replay(d,START,load_model()))),1)
        with self.assertRaisesRegex(ValueError,"missing session"):
            list(replay(d,END,load_model()))
        d["markets"][START]["through"] = START
        with self.assertRaisesRegex(ValueError,"cutoff"):
            list(replay(d,START,load_model()))

    def test_budget(self):
        self.sample["holdings"]["V"]["sellable"]="0.12345678"
        account = app.validate(self.sample,END)
        self.assertEqual(app.plan(account,[0,1,0,0,0,0])[0]["quantity"],"0.123456")
        for x in (.8,.798,.7975):
            self.assertEqual(app.plan(account,[x,0,0,0,0,0]),[])
        self.sample["holdings"]["V"]["sellable"]=0
        buys = app.plan(app.validate(self.sample,END),[0,.6,.4,0,0,0])
        self.assertEqual(len(buys),2)
        self.assertLessEqual(sum(app.D(b["usd"])+app.D(b["fee"]) for b in buys),app.D("199.99"))
        self.sample["usd"]="0.99"
        self.assertFalse(app.plan(app.validate(self.sample,END),[0,1,0,0,0,0]))

    def test_mixed_plan_uses_estimated_proceeds_without_overbudget(self):
        from decimal import Decimal as D
        assets = {s:(D("100"), D(0), D(0)) for s in app.ALL}
        assets["V"] = (D("100"), D(8), D(8))
        account=(D("200"), assets, D("1000"))
        orders=app.plan(account,[.2,.4,.4,0,0,0])
        self.assertEqual([x["side"] for x in orders],["SELL","BUY","BUY"])
        proceeds=sum(D(x["estimated_net"]) for x in orders if x["side"]=="SELL")
        buys=sum(D(x["usd"])+D(x["fee"]) for x in orders if x["side"]=="BUY")
        self.assertLessEqual(buys,D("200")+proceeds-app.RESERVE)
        self.assertGreater(buys,D("200"))

    def test_reference(self):
        model = load_model()
        with np.load(ROOT/"tests/main9_reference.npz",allow_pickle=False) as f:
            u = [policy(model,*row) for row in zip(f["t"],f["w"],f["mu"],f["cov"])]
            np.testing.assert_allclose(u,f["u"],atol=2e-6)

    def test_cli(self):
        # Block any attempt to import the broker or dotenv, even under live flags.
        code = ("import sys,runpy; sys.modules.update(toss_client=None,dotenv=None); "
                "runpy.run_path('main.py',run_name='__main__')")
        cmd = [sys.executable,"-B","-c",code,"main9","--snapshot",str(self.path),
               "--market",str(MARKET),"--state-dir",str(self.state),"--start",START,"--as-of",END]
        def invoke():
            self.path.write_text(json.dumps(self.sample))
            return subprocess.run(cmd,cwd=ROOT,capture_output=True,
                env=dict(os.environ,TOSS_DRY_RUN="false",TOSS_ENABLE_ORDERS="true"))
        self.sample["holdings"]["MMM"] = {}
        blocked = invoke()
        self.assertEqual(blocked.returncode,2)
        self.assertIn(b"MMM",blocked.stderr)
        self.assertFalse(self.state.exists())
        del self.sample["holdings"]["MMM"]
        ok = invoke()
        self.assertEqual(ok.returncode,0,ok.stderr)
        self.assertTrue(json.loads(ok.stdout)["dry_run"])
