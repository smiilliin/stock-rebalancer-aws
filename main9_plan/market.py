"""NYSE completed-session inputs for the A checkpoint."""
from datetime import timedelta
from zoneinfo import ZoneInfo

import exchange_calendars as xc
import numpy as np
import pandas as pd
from arch import arch_model

from .model import RISK, check

NY = ZoneInfo("America/New_York")


def boundary(now):
    today = now.astimezone(NY).date()
    cal = xc.get_calendar("XNYS", start=f"{today.year-4}-01-01",end=f"{today.year+1}-12-31")
    check(cal.is_session(today), "NYSE closed today")
    opening = cal.session_open(today)
    close = cal.session_close(today)
    check(opening <= now <= close+timedelta(hours=2), "outside supported quote window")
    if now < close:
        last = cal.previous_session(today)
    else:
        check(now >= close+timedelta(minutes=30), "waiting for daily close")
        last = pd.Timestamp(today)
    return cal,opening,last


def download(index):
    import yfinance as yf
    frame = yf.download(RISK,start=str(index[0].date()),
                        end=str(index[-1].date()+timedelta(days=1)),
                        interval="1d",auto_adjust=False,ignore_tz=True,
                        progress=False,threads=False,timeout=15)
    return frame["Adj Close"]


def estimate(sample):
    check(sample.shape==(252,5), "short window")
    means,vols = [],[]
    for s in RISK:
        x = sample[s]-.03/252
        fit = arch_model(x*100,mean="Constant",vol="GARCH",p=1,q=1,
                         dist="normal",rescale=False).fit(disp="off",show_warning=False)
        check(fit.convergence_flag==0,"GARCH convergence "+s)
        h = np.maximum((np.asarray(fit.conditional_volatility)/100)**2,1e-12)
        v = max(float(fit.forecast(horizon=1,reindex=False).variance.iloc[-1,0])/10000,1e-12)
        precision = 1/h
        means.append(.03+252*(1/(1/(.1/252)**2+precision.sum()))*(x.to_numpy()*precision).sum())
        vols.append(np.sqrt(v*252))
    corr = np.nan_to_num(sample.corr().to_numpy(float))
    np.fill_diagonal(corr,1.)
    cov = np.diag(vols) @ corr @ np.diag(vols)
    smallest = np.linalg.eigvalsh(cov).min()
    if smallest<=1e-10:
        cov += np.eye(5)*(2e-10-smallest)
    return dict(window=252,through=str(sample.index[-1].date()),mu=means,cov=cov.tolist())


def extend(cal,last,old,provider=download):
    # Re-fetch enough history for the earliest missing decision. Never refit
    # previously consumed monthly estimates or rebase accrued shadow weights.
    if old:
        prior = pd.Timestamp(old["sessions"][-1])
        check(last>=prior,"calendar rollback")
        if last==prior:
            return old
        first = cal.next_session(prior)
    else:
        first = cal.date_to_session(last.replace(day=1),direction="next")
    idx = cal.sessions_in_range(cal.session_offset(first,-253),last)
    frame = provider(idx)
    check(frame.index.equals(idx) and frame.columns.is_unique and set(frame.columns)==set(RISK),
          "missing, extra or misaligned adjusted close")
    prices = frame[RISK].astype(float)
    check(np.isfinite(prices.values).all() and prices.values.min()>0,"invalid adjusted close")
    returns = prices.pct_change(fill_method=None).iloc[1:]
    data = old or dict(tickers=RISK,previous=str(idx[252].date()),sessions=[],markets={},returns={})
    for i,day in enumerate(returns.index):
        key = str(day.date())
        row = returns.iloc[i].tolist()
        if i<252:
            if key in data["returns"]:
                check(np.allclose(data["returns"][key],row,rtol=0,atol=2e-6),
                      "historical price revision "+key)
                returns.iloc[i] = data["returns"][key]
            continue
        if day.month!=returns.index[i-1].month:
            data["markets"][key] = estimate(returns.iloc[i-252:i])
        data["sessions"].append(key)
        data["returns"][key] = row
    return data
