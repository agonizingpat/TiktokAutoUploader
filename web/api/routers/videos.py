"""The video library on the shared volume (``AUTOTOK_VIDEOS_DIR``).

Files added here can be scheduled as local uploads by name.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from datetime import datetime, timezone
from typing import List

from fastapi import APIRouter, File, HTTPException, UploadFile, status

from api.schemas import VideoFileInfo
from api.services import videos as library

router = APIRouter(prefix="/api/videos", tags=["videos"])


def _info(path) -> VideoFileInfo:
    st = path.stat()
    return VideoFileInfo(
        name=path.name,
        size_bytes=st.st_size,
        modified_at=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
    )


@router.get("", response_model=List[VideoFileInfo])
def list_videos():
    d = library.library_dir()
    return [_info(p) for p in sorted(d.iterdir()) if p.is_file() and not p.name.startswith(".")]


@router.post("", response_model=VideoFileInfo, status_code=status.HTTP_201_CREATED)
def add_video(video: UploadFile = File(...)):
    """Save an uploaded file into the library (streamed to disk)."""
    try:
        name = library.safe_filename(video.filename or "")
    except ValueError as e:
        raise HTTPException(status_code=415, detail=str(e))
    root = library.library_dir()
    stem, suffix = os.path.splitext(name)
    fd, partial_name = tempfile.mkstemp(prefix=".upload-", suffix=".part", dir=root)
    partial = root / partial_name
    dest = None
    try:
        with os.fdopen(fd, "wb") as out:
            shutil.copyfileobj(video.file, out, length=1024 * 1024)
        # The temporary file starts mode 0600 (mkstemp default). Videos are
        # library assets consumed by the scheduler and ordinary host tools, so
        # publish them readable by the project user/group (subject to umask).
        os.chmod(partial, 0o644)
        # A hard link publishes the completed file atomically and refuses to
        # overwrite a file created by another simultaneous upload.
        for index in range(10_000):
            candidate_name = f"{stem}{suffix}" if index == 0 else f"{stem}-{index + 1}{suffix}"
            candidate = root / candidate_name
            try:
                os.link(partial, candidate)
                dest = candidate
                break
            except FileExistsError:
                continue
        if dest is None:
            raise HTTPException(status_code=409, detail="Could not allocate a unique video filename.")
    finally:
        try:
            partial.unlink()
        except FileNotFoundError:
            pass
    return _info(dest)


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
def delete_video(name: str):
    try:
        path = library.resolve(name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    path.unlink()
