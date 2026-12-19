"""Photo uploads (profiles, venues, events), stored in MongoDB (see storage.py).
Photos are public by design (bios, venue pages, event covers), so reads need no sign-in."""
import uuid
from datetime import datetime, timezone
from typing import Annotated

import requests
from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from starlette.concurrency import run_in_threadpool

from server import current_user, db
from storage import APP_NAME, get_object, put_object

router = APIRouter(prefix="/api")
UserDep = Annotated[dict, Depends(current_user)]
MAX_BYTES = 8 * 1024 * 1024
MIME_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
              "webp": "image/webp", "heic": "image/heic", "heif": "image/heif"}
EXT_FOR = {v: k for k, v in MIME_TYPES.items()}


def _storage_error(exc: Exception) -> HTTPException:
    code = getattr(getattr(exc, "response", None), "status_code", None)
    if code == 402:
        return HTTPException(503, "Photo uploads are paused right now — paste an image link instead")
    if code == 439:
        return HTTPException(503, "Photo storage is full — paste an image link instead")
    return HTTPException(503, "Couldn't save the photo — try again")


@router.post("/upload")
async def upload(user: UserDep, file: UploadFile = File(...)):
    data = await file.read()
    if not data:
        raise HTTPException(400, "Empty file")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "Photo is too large (max 8 MB)")
    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in (file.filename or "") else ""
    if ext not in MIME_TYPES:
        ext = EXT_FOR.get(file.content_type or "", "")
    if ext not in MIME_TYPES:
        raise HTTPException(400, "Only photos (JPG, PNG, WEBP, GIF, HEIC) can be uploaded")
    content_type = MIME_TYPES[ext]
    path = f"{APP_NAME}/uploads/{user['id']}/{uuid.uuid4()}.{ext}"
    try:
        result = await run_in_threadpool(put_object, path, data, content_type)
    except (requests.RequestException, RuntimeError) as exc:
        raise _storage_error(exc)
    record = {"id": str(uuid.uuid4()), "owner_id": user["id"], "storage_path": result["path"],
              "original_filename": file.filename, "content_type": content_type, "size": result.get("size", len(data)),
              "is_deleted": False, "created_at": datetime.now(timezone.utc).isoformat()}
    await db.files.insert_one(record.copy())
    return {"id": record["id"], "path": f"/api/files/{result['path']}"}


@router.get("/files/{path:path}")
async def download(path: str):
    record = await db.files.find_one({"storage_path": path, "is_deleted": False}, {"_id": 0})
    if not record:
        raise HTTPException(404, "File not found")
    try:
        data, ct = await run_in_threadpool(get_object, path)
    except (requests.RequestException, RuntimeError):
        raise HTTPException(503, "Photo unavailable right now")
    return Response(content=data, media_type=record.get("content_type", ct),
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})
