"""Photo storage kept in your own MongoDB (collection `file_blobs`), so uploads need no outside service.

Same interface as before (put_object / get_object); photos are capped at 8 MB in routes/uploads.py,
well under MongoDB's 16 MB document limit."""
import os
from datetime import datetime, timezone

from bson.binary import Binary
from pymongo import MongoClient

APP_NAME = "nocturne"

_client = MongoClient(os.environ["MONGO_URL"])
_blobs = _client[os.environ["DB_NAME"]]["file_blobs"]


def put_object(path: str, data: bytes, content_type: str) -> dict:
    """Saves the photo (overwrites if the path exists). Returns {"path", "size"}."""
    _blobs.replace_one(
        {"_id": path},
        {"_id": path, "data": Binary(data), "content_type": content_type, "size": len(data),
         "created_at": datetime.now(timezone.utc)},
        upsert=True,
    )
    return {"path": path, "size": len(data)}


def get_object(path: str) -> tuple[bytes, str]:
    doc = _blobs.find_one({"_id": path})
    if not doc:
        raise RuntimeError("File not found")
    return bytes(doc["data"]), doc.get("content_type", "application/octet-stream")
