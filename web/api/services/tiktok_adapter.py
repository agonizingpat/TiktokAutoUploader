"""Cookie-session uploader dispatcher. Publishing stays independent of GUI browsers."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from autotok import Client
from autotok.errors import AutotokError, PublishUncertainError
from autotok.proxy import parse_proxy

log = logging.getLogger("api.upload")


@dataclass
class UploadOutcome:
    ok: bool
    message: str
    retryable: bool = False
    video_id: Optional[str] = None
    uncertain: bool = False


def upload_from_options(username: str, video_path: str, title: str, options: dict) -> UploadOutcome:
    """Publish through the saved cookie session; never launch a browser."""
    try:
        override = parse_proxy(options.get("proxy") or None)
        client = Client.from_account(username, proxy=override if override else True)
        result = client.upload(
            video_path, title,
            visibility=int(options.get("visibility_type", 0)),
            allow_comment=bool(int(options.get("allow_comment", 1))),
            allow_duet=bool(int(options.get("allow_duet", 0))),
            allow_stitch=bool(int(options.get("allow_stitch", 0))),
            ai_label=bool(int(options.get("ai_label", 0))),
        )
    except AutotokError as exc:
        return UploadOutcome(
            False, str(exc), retryable=exc.retryable,
            uncertain=isinstance(exc, PublishUncertainError),
        )
    except Exception as exc:
        log.exception("unexpected upload failure")
        return UploadOutcome(False, f"unexpected error: {exc}", retryable=False, uncertain=True)
    return UploadOutcome(True, "published", video_id=result.video_id)
