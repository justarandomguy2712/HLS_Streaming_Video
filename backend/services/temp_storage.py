"""Dành trước dung lượng cho file đến và cửa sổ HLS của các worker."""

import shutil
from contextlib import contextmanager
from threading import Lock

from backend.processing.ffmpeg import InsufficientDiskSpace, require_disk_space


def tree_bytes(path):
    try:
        if path.is_symlink() or path.is_junction():
            return 0
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            return sum(tree_bytes(child) for child in path.iterdir())
    except FileNotFoundError:
        # Segment vừa được xóa, hoặc được chuyển tên trong vùng spool đã dự phòng.
        pass
    return 0


class TemporaryStorage:
    def __init__(self, settings):
        self.settings = settings
        # Batch hoặc giữ segment đến cuối cần vùng đĩa lớn hơn streaming.
        streaming = settings.stream_segments and settings.delete_segment_after_verification
        self.spool = settings.max_temp_bytes // (4 if streaming else 2)
        self.per_job = self.spool // settings.processing_concurrency
        self.pending = {}
        self.lock = Lock()

    @contextmanager
    def admit(self, identifier, length):
        settings = self.settings
        with self.lock:
            outstanding = sum(self.pending.values())
            remaining = outstanding + length
            used = sum(tree_bytes(path) for path in (settings.uploads_dir, settings.processing_dir))
            if used + remaining + self.spool > settings.max_temp_bytes:
                raise InsufficientDiskSpace("Hàng đợi đã dùng hết ngân sách đĩa tạm. Thử lại sau khi dọn tệp.")
            require_disk_space(settings.uploads_dir, settings.disk_reserve_bytes, remaining + self.spool)
            require_disk_space(settings.processing_dir, settings.disk_reserve_bytes, self.spool)
            self.pending[identifier] = length
        try:
            yield
        finally:
            with self.lock:
                del self.pending[identifier]

    def write(self, identifier, output, block):
        with self.lock:
            output.write(block)
            output.flush()
            self.pending[identifier] -= len(block)

    def can_process(self):
        with self.lock:
            free = min(shutil.disk_usage(path).free for path in (
                self.settings.uploads_dir, self.settings.processing_dir,
            ))
            return free >= self.settings.disk_reserve_bytes + sum(self.pending.values()) + self.spool
