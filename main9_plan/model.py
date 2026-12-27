"""A-plan float32 inference and deterministic replay."""
from pathlib import Path
from datetime import date
import hashlib
import json
import numpy as np

RISK = ["V", "KO", "LIN", "KMI", "TMO"]
ALL = RISK + ["BOXX"]
MODEL = Path(__file__).with_name("a.npz")
SOURCE = "a8b8c043fc2d2e999555e8fd9ae8f3df03b743959d923706814bc3bdafb5b217"


class PlanError(ValueError):
    pass


def check(ok, message):
    if not ok:
        raise PlanError(message)


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()


ARTIFACT_SHA256 = "433aba83199e43eae4f4cb82fd8457e038903c63c7ac5b6cb76c416c71ce68e8"


def load_model():
    check(hashlib.sha256(MODEL.read_bytes()).hexdigest() == ARTIFACT_SHA256, "artifact checksum")
    with np.load(MODEL, allow_pickle=False) as archive:
        m = dict(archive)
    check(m["tickers"].tolist() == RISK and str(m["source"]) == SOURCE, "wrong artifact")
    return m


def policy(m, t, w, mu, cov):
    w = np.asarray(w, np.float32)
    market = np.r_[mu, cov[np.triu_indices(5)]].astype(np.float32)
    x = np.r_[t-1, 2*w-1, (market-m["center"])/m["scale"]].astype(np.float32)
    a = np.tanh(m["net.0.weight"] @ x + m["net.0.bias"])
    b = np.tanh(m["net.2.weight"] @ a + m["net.2.bias"])
    out = (m["net.4.weight"] @ b + m["net.4.bias"])[0]
    # d[(2-t) softplus(out)]/dw, including transformed weight inputs.
    g = m["net.4.weight"][0] * (1-b*b)
    g = (g @ m["net.2.weight"]) * (1-a*a)
    grad = 2*(2-t)*np.exp(-np.logaddexp(np.float32(0), -out))*(g @ m["net.0.weight"][:, 1:6])
    raw = -grad/2
    lower = np.where(w <= 1e-6, np.float32(0), np.float32(-.5))
    u = np.clip(raw, lower, .5)
    if w.sum() >= 1-1e-6 and u.sum() > 0:
        lo, hi = 0., max(0., float(max(raw-lower)))
        for _ in range(32):
            mid = (lo+hi)/2
            if np.clip(raw-mid, lower, .5).sum() > 0:
                lo = mid
            else:
                hi = mid
        u = np.clip(raw-(lo+hi)/2, lower, .5)
    return u.astype(float)


def replay(data, end, m):
    dates = data["sessions"]
    check(data["tickers"] == RISK and dates == sorted(set(dates)) and end in dates,
          "session calendar or ticker mismatch")
    check([d for d in sorted(data["returns"]) if d <= end] == [d for d in dates if d <= end],
          "missing session or return")
    previous = data["previous"]
    check(previous[:7] != dates[0][:7], "start on first monthly session")
    weights = np.array([.16]*5+[.20])
    history = digest([previous, hashlib.sha256(MODEL.read_bytes()).hexdigest()])
    for day in dates:
        check(previous < day and date.fromisoformat(day).weekday() < 5, "invalid session")
        ret = np.array(data["returns"][day], float)
        check(ret.shape == (5,) and np.isfinite(ret).all() and min(ret)>-1, "bad return")
        weights *= np.r_[1+ret, np.exp(.03/252)]
        weights /= weights.sum()
        month = day[:7] != previous[:7]
        if month:
            count = 0
            fit = data["markets"][day]
            check(fit["through"] == previous and fit["window"] == 252, "market cutoff")
            mu, cov = np.array(fit["mu"]), np.array(fit["cov"])
            check(mu.shape == (5,) and cov.shape == (5,5) and np.allclose(cov,cov.T)
                  and np.linalg.eigvalsh(cov).min()>0, "invalid market")
        history = digest([history, day, ret.tolist(), fit if month else None])
        decision = count % 5 == 0
        t = count/252 if decision else None
        if decision:
            w = weights[:5]
            x = np.maximum(w + policy(m, t, w, mu, cov)*5/252, 0)
            if x.sum() > 1:
                s = np.sort(x)[::-1]
                x = np.maximum(x-max((s.cumsum()-1)/np.arange(1,6)), 0)
            weights = np.r_[x, max(0., 1-x.sum())]
        check(np.isfinite(weights).all() and abs(weights.sum()-1)<1e-10, "bad weights")
        yield dict(date=day, target=weights.tolist(), decision=decision, policy_time=t,
                   history=history, session=count)
        if day == end:
            return
        previous = day
        count += 1
