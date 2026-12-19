"""Iter53: runs routes.business.apply_owner_plan(uid, plan) in its own process and prints JSON."""
import asyncio
import json
import sys

sys.path.insert(0, "/app/backend")
import server  # noqa: E402,F401
import routes.business as biz  # noqa: E402


async def main(uid, plan):
    await biz.apply_owner_plan(uid, None if plan == "none" else plan)
    return True


try:
    print("JSON:" + json.dumps({"result": asyncio.run(main(sys.argv[1], sys.argv[2])), "error": None}))
except Exception as e:  # noqa: BLE001
    print("JSON:" + json.dumps({"result": None, "error": repr(e)}))
