"""Estado persistente (state.json) y bitácora de auditoría append-only (audit.jsonl)."""
import json
import os
import tempfile
import time


def now_ms():
    return int(time.time() * 1000)


def iso(ms):
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ms / 1000))


class Ledger:
    def __init__(self, state_dir, mode, dry_wallet=0.0):
        os.makedirs(state_dir, exist_ok=True)
        # Un archivo de estado por modo: el simulado nunca se mezcla con el real.
        self.path = os.path.join(state_dir, "state-%s.json" % mode)
        self.audit_path = os.path.join(state_dir, "audit-%s.jsonl" % mode)
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as fh:
                self.s = json.load(fh)
        else:
            self.s = {"mode": mode, "seq": 0, "trades": [], "tickets": {}, "locks": [],
                      "orders": [], "halted": None,
                      "wallet": {"USDT": float(dry_wallet)} if mode == "dry_run" else {}}
            self.save()

    def save(self):
        d = os.path.dirname(self.path)
        fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self.s, fh, indent=2)
        os.replace(tmp, self.path)

    def audit(self, event, **data):
        rec = {"ts": iso(now_ms()), "event": event, **data}
        with open(self.audit_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def next_id(self, prefix):
        self.s["seq"] += 1
        return "%s%04d" % (prefix, self.s["seq"])

    # --- consultas ---
    def open_trades(self):
        return [t for t in self.s["trades"] if t["status"] == "open"]

    def closed_trades(self):
        return [t for t in self.s["trades"] if t["status"] == "closed"]

    def trade(self, trade_id):
        for t in self.s["trades"]:
            if t["id"] == trade_id:
                return t
        return None

    def orders_since(self, ms):
        return [o for o in self.s["orders"] if o >= ms]
