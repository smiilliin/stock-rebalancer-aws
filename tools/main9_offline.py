"""Run offline with the research Python environment."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import numpy as np
import pandas as pd
import torch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from main9_plan.model import RISK, ALL, SOURCE, MODEL, replay, policy, check, load_model

p = argparse.ArgumentParser()
p.add_argument("research", type=Path)
p.add_argument("--export", action="store_true")
p.add_argument("--prices", type=Path)
p.add_argument("--calendar", type=Path, help="CSV date column, confirmed sessions")
p.add_argument("--start", default="2019-01-02")
p.add_argument("--end", default="2019-02-08")
p.add_argument("--output", type=Path)
args = p.parse_args()
sys.path.insert(0, str(args.research / "src"))
from ou_hjb.main9 import Main9Config, engine

base = args.research/"results/main9"
pt = base/"value_network.pt"
check(hashlib.sha256(pt.read_bytes()).hexdigest()==SOURCE, "unrecognized checkpoint")
ck = torch.load(pt, map_location="cpu", weights_only=True)
settings = json.loads((base/"config.json").read_text())
check(json.loads(json.dumps(ck["config"]))==settings and settings["tickers"]==RISK, "config mismatch")
cfg = Main9Config(tickers=tuple(RISK), include_boxx=True, hidden_layer_sizes=(96,96),
                  gamma=2., eta=2., horizon=2., u_max=.5, estimation_window=252,
                  prior_excess_mean_annual=0., prior_sd_annual=.1)
sd = ck["state_dict"]
if args.export:
    np.savez(MODEL, source=SOURCE, tickers=RISK, **{k:v.numpy() for k,v in sd.items()})
model = load_model()
net = engine.BoxxValueNetwork(cfg, sd["center"], sd["scale"])
net.load_state_dict(sd)
torch.set_num_threads(1)
rng = np.random.default_rng(817)
w = rng.dirichlet(np.ones(6),128)[:,:5]
w[:32] /= w[:32].sum(1,keepdims=True)
w[32:40] = 0
t = np.arange(128)%5*5/252
mu = rng.normal(.08,.07,w.shape)
a = rng.normal(0,.1,(128,5,5))
cov = a @ a.transpose(0,2,1)
inputs = (t,w,mu,cov)
expected = net.policy(*(torch.tensor(x,dtype=torch.float32) for x in inputs), cfg).numpy()
actual = np.array([policy(model,*row) for row in zip(*inputs)])
print("max torch error", abs(actual-expected).max())
np.testing.assert_allclose(actual, expected, atol=2e-6)
if args.export:
    np.savez(ROOT/"tests/main9_reference.npz", t=t,w=w,mu=mu,cov=cov,u=expected)


def read(path):
    return pd.read_csv(path,parse_dates=["date"],float_precision="round_trip").set_index("date")


def bundle(returns, markets):
    days = returns.index[returns.index>=pd.Timestamp(args.start)]
    check(days[0]==pd.Timestamp(args.start) and days[-1]==pd.Timestamp(args.end), "missing endpoint")
    def prev(d):
        return returns.index[returns.index.get_loc(d)-1].date().isoformat()
    fmt = days.strftime("%Y-%m-%d").tolist()
    fits = {}
    for d,row in markets.loc[days[0]:days[-1]].iterrows():
        fits[d.date().isoformat()] = dict(window=252,through=prev(d),
            mu=[row["mu_"+s] for s in RISK],
            cov=[[row[f"cov_{s}_{b}"] for b in RISK] for s in RISK])
    return dict(tickers=RISK,previous=prev(days[0]),sessions=fmt,markets=fits,
                returns=dict(zip(fmt,returns.loc[days,RISK].values.tolist())))


if args.output:
    prices = read(args.prices or base/"adjusted_prices.csv")[RISK]
    dates = read(args.calendar or base/"adjusted_prices.csv").loc[:args.end].index
    check(not args.prices or args.calendar, "supply independent calendar")
    i = dates.get_loc(pd.Timestamp(args.start))
    check(i>=253 and dates.is_unique and dates.is_monotonic_increasing, "calendar/window")
    prices = prices.reindex(dates[i-253:])
    check((prices>0).all().all(), "missing session or price")
    returns = prices.pct_change(fill_method=None).iloc[1:]
    markets,_ = engine._estimate_markets(returns,cfg)
    data = bundle(returns,markets.set_index("date"))
    list(replay(data,args.end,model))
    args.output.write_text(json.dumps(data,allow_nan=False))
else:
    ref = read(base/"daily_portfolio.csv")
    args.start,args.end = "2019-01-02","2026-12-24"
    data = bundle(read(base/"adjusted_prices.csv")[RISK].pct_change().iloc[1:],read(base/"market_scenarios.csv"))
    rows = list(replay(data,args.end,model))
    diff = np.array([r["target"] for r in rows])-ref[["weight_"+s for s in ALL]].values
    print(len(rows),sum(r["decision"] for r in rows),"max weight error",abs(diff).max())
    check(abs(diff).max()<1e-5 and [r["decision"] for r in rows]==ref.weekly_policy_applied.tolist(),"parity")
