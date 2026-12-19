"""Iter52: runs a routes.dining coroutine in its own process with notify captured; prints JSON {result, error, calls}."""
import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, "/app/backend")
import server  # noqa: E402,F401
import routes.dining as dn  # noqa: E402

calls = []
dn.notify = lambda ids, title, msg, url="", key=None, kind="updates": calls.append({"ids": ids, "title": title, "msg": msg, "url": url, "key": key})


async def main(cmd, args):
    if cmd == "pay":
        return await dn.pay_dinner_deposit({"payload": {"request_id": args[0]}}, args[1])
    if cmd == "release":
        return await dn.release_unpaid_deposits(datetime.now(timezone.utc) + timedelta(minutes=int(args[0])))
    if cmd == "cancel":
        return await dn.cancel_dinner(args[0], {"id": args[1]})
    if cmd == "decline":
        return await dn.decide_dinner(args[0], dn.DinnerDecision(status="declined"), {"id": args[1], "role": "venue_owner"})
    if cmd == "pickup_status":
        return await dn._set_pickup_status(args[0], dn.PickupStatus(status=args[1]), {})
    raise SystemExit(f"unknown {cmd}")


out = {"result": None, "error": None, "calls": calls}
try:
    out["result"] = asyncio.run(main(sys.argv[1], sys.argv[2:]))
except Exception as e:  # noqa: BLE001
    out["error"] = f"{type(e).__name__}: {getattr(e, 'status_code', '')} {getattr(e, 'detail', e)}"
print("JSON:" + json.dumps(out, default=str))
