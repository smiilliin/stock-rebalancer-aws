"""Only the explicit main9-live-plan subcommand invokes these reads."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile

from . import plan, read
from .broker import Reader, balances, snapshot
from .market import boundary, extend, download
from .model import PlanError, check, digest, load_model, replay


@contextmanager
def exclusive(folder):
    folder.mkdir(parents=True,exist_ok=True)
    with (folder/"live.lock").open("a+b") as f:
        if os.name=="nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield  # OS releases lock on close or process exit


def save(path, record):
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False,mode="w") as tmp:
        json.dump(dict(payload=record,checksum=digest(record)),tmp,allow_nan=False)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name,path)


def execute(folder,reader,clock,provider=download):
    initial = balances(reader)  # before any state access
    cal,opening,last = boundary(clock())
    day = str(last.date())
    account_key = digest(["main9",reader.account])
    with exclusive(folder):
        path = folder/"live-v1.json"
        model = load_model()
        data = None
        duplicate = False
        if path.exists():
            obj = read(path)
            old = obj["payload"]
            check(digest(old)==obj["checksum"] and old["version"]==1 and
                  old["account"]==account_key,"wrong account or corrupt state")
            data = old["data"]
            prev = data["sessions"][-1]
            check(cal.sessions_in_range(data["sessions"][0],prev).strftime("%Y-%m-%d").tolist()
                  ==data["sessions"],"revised session calendar")
            check(list(replay(data,prev,model))[-1]==old["shadow"],"changed model/history")
            duplicate = prev==day
        data = extend(cal,last,data,provider)
        shadow = list(replay(data,day,model))[-1]
        acct = snapshot(reader,clock,day,opening,initial)
        _,opened,completed = boundary(clock())
        check(opened==opening and completed==last,"session changed during processing")
        proposals = [] if duplicate or not shadow["decision"] else plan(acct,shadow["target"])
        result = dict(dry_run=True,completed=day,decision=shadow["decision"],
                      duplicate=duplicate,proposals=proposals)
        if not duplicate:
            save(path,dict(version=1,account=account_key,data=data,shadow=shadow))
        return result


def cli(argv):
    p = argparse.ArgumentParser(prog="main.py main9-live-plan",allow_abbrev=False)
    p.add_argument("--state-dir",type=Path,required=True)
    p.add_argument("--read-only",action="store_true",required=True)
    args = p.parse_args(argv)
    try:
        result = execute(args.state_dir,Reader(),lambda:datetime.now(timezone.utc))
        print(json.dumps(result))
        return 0
    except Exception as exc:
        # Never echo a provider response, token, account number or URL.
        message = str(exc) if isinstance(exc,PlanError) else type(exc).__name__
        print("Main9 read-only stopped:",message,file=sys.stderr)
        return 2
