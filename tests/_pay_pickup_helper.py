"""Runs routes.dining.pay_pickup in its own process/event loop (motor binds to the first loop; other test modules close theirs)."""
import asyncio
import sys

sys.path.insert(0, "/app/backend")
import server  # noqa: E402,F401
import routes.dining as dn  # noqa: E402

print(asyncio.run(dn.pay_pickup({"payload": {"request_id": sys.argv[1]}}, sys.argv[2])))
