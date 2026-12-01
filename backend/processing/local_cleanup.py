"""Dọn đúng media tạm của một video và kiểm kê lại trên Windows."""

import re
from datetime import UTC, datetime
from uuid import UUID

CLEAN_HLS = 1
CLEAN_MP4 = 2
SEGMENT = re.compile(r"seg_[0-9]{6,}\.m4s")
HLS_ARTIFACT = re.compile(r"(?:seg_[0-9]{6,}\.m4s|init\.mp4|playlist\.m3u8|metadata\.json)(?:\.tmp)?")
STREAM_ARTIFACTS = {"attempt", "attempt.tmp", "receipt.json", "receipt.tmp", "verified.jsonl"}


def checked(path):
    if path.resolve() != path or path.is_symlink() or path.is_junction():
        raise OSError("Đường dẫn media tạm bị chuyển hướng.")
    return path


def unlink_temporary(path, settings, stop):
    """Chỉ retry lỗi từ chối chia sẻ/khóa tệp của Windows."""
    checked(path)
    for attempt in range(settings.cleanup_max_retries + 1):
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            if getattr(exc, "winerror", None) not in {5, 32, 33} or attempt == settings.cleanup_max_retries:
                raise
            if stop.wait(settings.cleanup_retry_delay_seconds):
                raise


def cleanup_job(settings, video_id, flags, stop, progress=None):
    if str(UUID(video_id)) != video_id:
        raise ValueError("Video ID không hợp lệ.")
    processing = settings.processing_dir
    uploads = settings.uploads_dir
    paths = (processing / f".{video_id}.stream", processing / f".{video_id}.tmp", processing / video_id)
    source = uploads / f"{video_id}.mp4"

    def label(path):
        return f"{path.parent.name}/{path.name}" if path.parent in paths else str(path.name)

    def inventory():
        found, errors, directories = {}, {}, []
        for directory in paths if flags & CLEAN_HLS else ():
            try:
                checked(processing)
                checked(directory)
                if not directory.exists():
                    continue
                directories.append(directory)
                for path in directory.iterdir():
                    try:
                        if not checked(path).is_file():
                            raise OSError("Media tạm phải là tệp thường.")
                        found[path] = path.stat().st_size
                        if not HLS_ARTIFACT.fullmatch(path.name) and not (
                            directory == paths[0] and path.name in STREAM_ARTIFACTS
                        ):
                            errors[label(path)] = "Tệp ngoài danh sách media tạm do pipeline quản lý."
                    except OSError as exc:
                        errors[label(path)] = exc.strerror or str(exc)
            except OSError as exc:
                errors[label(directory)] = exc.strerror or str(exc)
        if flags & CLEAN_MP4:
            try:
                checked(uploads)
                for path in (source, source.with_suffix(".part")):
                    checked(path)
                    if path.exists() and not path.is_file():
                        errors[label(path)] = "Media tạm phải là tệp thường."
                    elif path.is_file():
                        found[path] = path.stat().st_size
            except OSError as exc:
                errors[label(source)] = exc.strerror or str(exc)
        return found, errors, directories

    before, errors, directories = inventory()
    if progress:
        progress.update(cleanup="CLEANUP_IN_PROGRESS")
    removed = {}
    for path, length in before.items():
        if label(path) in errors:
            continue
        try:
            if unlink_temporary(path, settings, stop):
                removed[path] = length
        except OSError as exc:
            errors[label(path)] = exc.strerror or str(exc)
    for directory in directories:
        try:
            if not any(checked(directory).iterdir()):
                directory.rmdir()
        except OSError as exc:
            errors[label(directory)] = exc.strerror or str(exc)
    after, scan_errors, remaining_dirs = inventory()
    errors.update(scan_errors)
    remaining = dict.fromkeys((label(path) for path in after), "Tệp vẫn còn sau cleanup.")
    remaining.update({label(path): "Thư mục chưa được xóa." for path in remaining_dirs
                      if not any(item.parent == path for item in after)})
    remaining.update(errors)
    complete = not (after or scan_errors or remaining_dirs)
    audit = {
        "status": ("CLEANUP_COMPLETED" if complete else
                   "CLEANUP_PARTIAL" if removed or len(after) < len(before) else "CLEANUP_FAILED"),
        "processing_paths": [str(path) for path in paths],
        "files_before": len(before), "bytes_before": sum(before.values()),
        "deleted_files": len(removed), "freed_bytes": sum(removed.values()),
        "segments_deleted": sum(bool(SEGMENT.fullmatch(path.name)) for path in removed),
        "remaining_files": len(after),
        "remaining_bytes": sum(after.values()),
        "remaining_segments": sum(bool(SEGMENT.fullmatch(path.name)) for path in after),
        "remaining": [] if complete else [{"path": name, "reason": reason} for name, reason in remaining.items()],
        "checked_at": datetime.now(UTC).isoformat(),
    }
    return audit
