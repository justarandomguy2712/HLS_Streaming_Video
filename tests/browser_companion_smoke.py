"""Kiểm thử Edge → companion loopback → FFmpeg → S3 và danh mục mô phỏng."""

import argparse
import ctypes
from ctypes import wintypes
import json
import logging
import os
import socket
import subprocess
from contextlib import ExitStack, closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import monotonic, sleep, time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

import boto3
import uvicorn
from moto.server import ThreadedMotoServer

from backend.browser_companion import create_app
from backend.config import PROJECT_ROOT, R2Settings, load_settings
from backend.database import get_video
from backend.processing import cloud_pipeline
from backend.processing.ffmpeg import InsufficientDiskSpace
from backend.processing.system_metrics import SystemMetrics
from backend.services.temp_storage import TemporaryStorage, tree_bytes
from tests.upload_smoke import generate_sample

ADMIN, USER, OTHER, SERVICE = (digit * 64 for digit in "1234")


@contextmanager
def http_server(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def companion_server(settings, port):
    server = uvicorn.Server(uvicorn.Config(create_app(settings, port=port), host="127.0.0.1", port=port,
                                          proxy_headers=False, log_level="warning"))
    thread = Thread(target=server.run)
    thread.start()
    try:
        deadline = monotonic() + 10
        while not server.started:
            if not thread.is_alive() or monotonic() >= deadline:
                raise RuntimeError("Không khởi động được companion kiểm thử.")
            sleep(0.05)
        yield
    finally:
        server.should_exit = True
        thread.join()


def api_status(local, path="/api/companion/jobs", *, method="GET", headers=None):
    try:
        with urlopen(Request(local + path, method=method, headers=headers or {}), timeout=10) as response:
            return response.status, response.headers, json.load(response) if method != "OPTIONS" else None
    except HTTPError as error:
        with error:
            return error.code, error.headers, None


@contextmanager
def windows_media_lock(path):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(path), 0x80000000, 3, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        kernel.CloseHandle(handle)


def test_concurrent(settings, port, local, website, worker, source, published):
    headers = {"Authorization": f"Bearer {ADMIN}"}
    lock = Lock()
    allow_uploads, started = Event(), Event()
    active, peaks, verified = {}, [0, 0], set()
    original_upload = cloud_pipeline.upload_verified
    metrics = SystemMetrics(True, 0.1)
    readings = []
    settings.uploads_dir.mkdir()
    settings.processing_dir.mkdir()
    budget = TemporaryStorage(replace(settings, max_temp_bytes=100))
    with budget.admit("held", 60):
        try:
            with budget.admit("rejected", 16):
                raise AssertionError("Disk admission accepted more than the configured budget")
        except InsufficientDiskSpace:
            pass
    with budget.admit("retried", 16):
        pass
    print("PASS disk budget rejects a second transfer until capacity is released")

    def upload(client, key, path, stop, **kwargs):
        if path.suffix != ".m4s":
            return original_upload(client, key, path, stop, **kwargs)
        with lock:
            active[key] = path.parent.name
            peaks[0] = max(peaks[0], len(active))
            peaks[1] = max(peaks[1], len(set(active.values())))
            started.set()
        try:
            while not allow_uploads.wait(0.05):
                if stop.is_set():
                    raise OSError("Stop for restart test")
            result = original_upload(client, key, path, stop, **kwargs)
            assert path.is_file()
            with lock:
                verified.add(key)
            sleep(0.08)
            return result
        finally:
            with lock:
                active.pop(key)

    def send(title, valid=True):
        body = source.read_bytes() if valid else b"invalid MP4"
        request = Request(local + "/api/companion/jobs", data=body, headers={
            **headers, "Content-Type": "video/mp4", "X-Filename": f"{title}.mp4", "X-Video-Title": title,
        })
        with urlopen(request, timeout=20) as response:
            assert response.status == 202
            item = json.load(response)
            assert item["id"] != item["job_id"]
            return item["id"]

    def wait_for(predicate):
        deadline = monotonic() + 90
        while monotonic() < deadline:
            jobs = {job["id"]: job for job in api_status(local, headers=headers)[2]["jobs"]}
            readings.append(metrics.snapshot())
            if predicate(jobs):
                return jobs
            sleep(0.15)
        raise AssertionError(jobs)

    with patch.object(cloud_pipeline, "upload_verified", upload):
        unknown = settings.processing_dir / "unknown-previous-job"
        unknown.mkdir()
        with companion_server(settings, port):
            assert unknown.is_dir()
            unknown.rmdir()
            with ThreadPoolExecutor(3) as clients:
                first = tuple(clients.map(send, ("restart-one", "restart-two")))
                assert started.wait(20)
                wait_for(lambda rows: all(rows[key]["phase"] in {"PROCESSING", "UPLOADING", "VERIFYING"}
                                          for key in first))
                extra = tuple(clients.map(send, ("extra-one", "extra-two", "extra-three")))
                invalid = send("isolated-failure", valid=False)
                assert wait_for(lambda rows: all(key in rows for key in extra))[extra[0]]["phase"] == "QUEUED"
            measured_before = tree_bytes(settings.uploads_dir) + tree_bytes(settings.processing_dir)
            assert measured_before >= source.stat().st_size * len(first + extra)
        # Cùng SQLite/S3, companion mới tiếp tục những video đã tiếp nhận.
        allow_uploads.set()
        locked_id = extra[-1]
        source_temp = settings.uploads_dir / f"{locked_id}.mp4"
        with windows_media_lock(source_temp), companion_server(settings, port):
            jobs = wait_for(lambda rows: rows[invalid]["phase"] == "FAILED" and
                            all(rows[key]["phase"] == "READY" for key in first + extra))
            assert jobs[locked_id]["cleanup"] in {"CLEANUP_PARTIAL", "CLEANUP_FAILED"}
            assert jobs[locked_id]["cleanup_audit"]["remaining_bytes"] == source.stat().st_size
            assert set(first + extra) <= published.keys()
            counts_before = len(verified)
        with companion_server(settings, port):
            jobs = wait_for(lambda rows: rows[locked_id]["cleanup"] == "CLEANUP_COMPLETED")
            assert not source_temp.exists() and len(verified) == counts_before
            assert not list(settings.processing_dir.iterdir())
            assert tree_bytes(settings.uploads_dir) == len(b"invalid MP4")
            assert len({jobs[key]["job_id"] for key in first + extra}) == 5
            assert all(jobs[key]["segments_created"] == jobs[key]["segments_verified"]
                       and jobs[key]["early_cleanup"]["segments"] == jobs[key]["segments_verified"]
                       and jobs[key]["cleanup_audit"]["remaining_segments"] == 0 for key in first + extra)
            if settings.processing_mode == "gpu":
                assert {jobs[key]["encoder"] for key in first + extra} == {"h264_nvenc"}
            print("PASS concurrency, restart, isolated FFprobe failure, Windows lock, cleanup resume",
                  {"upload_peak": peaks[0], "video_peak": peaks[1], "before_bytes": measured_before,
                   "after_bytes": tree_bytes(settings.uploads_dir), "segments": sum(
                      jobs[key]["early_cleanup"]["segments"] for key in first + extra),
                   "freed_bytes": sum(jobs[key]["early_cleanup"]["bytes"] +
                                      jobs[key]["cleanup_audit"]["freed_bytes"] for key in first + extra)})
            subprocess.run(["node", "tests/browser_companion_smoke.mjs", website, worker, local, str(source), "multiple"],
                           check=True)
            jobs = wait_for(lambda rows: sum(job["phase"] == "READY" for job in rows.values()) == 10)
            completed = [job for job in jobs.values() if job["phase"] == "READY"]
            print("PASS five browser uploads", {"ready": len(completed),
                  "after_bytes": tree_bytes(settings.uploads_dir) + tree_bytes(settings.processing_dir),
                  "segments_removed": sum(job["early_cleanup"]["segments"] for job in completed),
                  "segments_remaining": sum(job["cleanup_audit"]["remaining_segments"] for job in completed),
                  "freed_bytes": sum(job["early_cleanup"]["bytes"] + job["cleanup_audit"]["freed_bytes"]
                                     for job in completed)})
        subprocess.run(["node", "tests/browser_companion_smoke.mjs", website, worker, local, str(source), "play"],
                       check=True)
    assert 2 <= peaks[0] <= settings.r2.upload_concurrency and peaks[1] == 2, peaks
    print("METRICS", {key: max(sample[key] for sample in readings if key in sample)
                      for key in {"cpu_percent", "ram_used_bytes", "vram_used_mib", "encode_percent",
                                  "decode_percent"} if any(key in sample for sample in readings)})


def run(root, args, r2, s3):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    local = f"http://127.0.0.1:{port}"
    published = {}
    stalled_once = set()
    worker_origin = ""

    class Website(SimpleHTTPRequestHandler):
        def __init__(self, *values):
            super().__init__(*values, directory=str(PROJECT_ROOT / "frontend"))

        def do_GET(self):
            if self.path == "/js/config.js":
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.end_headers()
                self.wfile.write(f"export const WORKER_ENDPOINT = {json.dumps(worker_origin)};".encode())
            else:
                super().do_GET()

        def log_message(self, *_):
            pass

    class Worker(BaseHTTPRequestHandler):
        def reply(self, status, data=None):
            self.send_response(status)
            origin = self.headers.get("Origin")
            if origin and origin in {website, local}:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if data is not None:
                try:
                    self.wfile.write(json.dumps(data).encode())
                except ConnectionError:
                    pass

        def do_OPTIONS(self):
            self.reply(204)

        def do_GET(self):
            token = self.headers.get("Authorization", "").removeprefix("Bearer ")
            if self.path == "/api/auth/me":
                if token in {ADMIN, USER, OTHER}:
                    self.reply(200, {"id": token[0], "role": "USER" if token == USER else "ADMIN"})
                else:
                    self.reply(401)
            elif self.path.startswith("/api/local/videos/") and token == SERVICE:
                item = published.get(self.path.rsplit("/", 1)[-1])
                self.reply(200 if item else 404, item)
            elif self.path.startswith("/api/videos/") and token in {ADMIN, USER}:
                identifier, _, resource = self.path.removeprefix("/api/videos/").partition("/")
                item = published.get(identifier)
                if not item:
                    return self.reply(404)
                if not resource:
                    return self.reply(200, {**item, "playback_url": f"/api/videos/{identifier}/playlist.m3u8"})
                if not (resource in {"init.mp4", "playlist.m3u8"} or
                        resource.startswith("seg_") and resource.endswith(".m4s")):
                    return self.reply(404)
                obj = s3.get_object(Bucket=r2.bucket_name, Key=item["playlist_key"].rsplit("/", 1)[0] + "/" + resource)
                with closing(obj["Body"]) as body:
                    self.send_response(200)
                    self.send_header("Access-Control-Allow-Origin", website)
                    self.send_header("Content-Type", obj["ContentType"])
                    self.send_header("Content-Length", str(obj["ContentLength"]))
                    self.end_headers()
                    try:
                        self.wfile.write(body.read())
                    except ConnectionError:
                        pass
            else:
                self.reply(200, {"items": list(published.values()) if self.path.endswith("/videos") else []})

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/auth/login":
                viewer = data["username"] == "lab-viewer"
                self.reply(200, {"token": USER if viewer else ADMIN, "expires_at": int(time()) + 3600,
                                 "user": {"username": data["username"], "role": "USER" if viewer else "ADMIN"}})
                return
            if self.path != "/api/local/videos" or self.headers.get("Authorization") != f"Bearer {SERVICE}":
                return self.reply(403)
            identifier = data["id"]
            # Lỗi tạm thời ở lần đầu để kiểm tra upload xong vẫn chưa READY.
            if not args.concurrent and identifier not in stalled_once:
                stalled_once.add(identifier)
                sleep(1.3)
                return self.reply(503, {"detail": "Lỗi danh mục mô phỏng"})
            assert s3.head_object(Bucket=r2.bucket_name, Key=data["playlist_key"])["ContentLength"] > 0
            published[identifier] = {**data, "status": "READY"}
            self.reply(200, published[identifier])

        def log_message(self, *_):
            pass

    with http_server(Website) as website, http_server(Worker) as worker_origin:
        source = args.source.resolve(strict=True) if args.source else root / "fixture.mp4"
        if not args.source:
            generate_sample(args.ffmpeg, source, 12, "libx264", "aac")
        settings = replace(load_settings(), r2=r2, worker_endpoint=worker_origin,
                           browser_admin_origin=website, processing_service_token=SERVICE,
                           uploads_dir=root / "uploads", processing_dir=root / "processing",
                           database_path=root / "catalog.sqlite3", disk_reserve_bytes=0,
                           ffmpeg_bin=args.ffmpeg, ffprobe_bin=args.ffprobe, keep_original=False,
                           delete_after_verification=True, stream_segments=not args.batch, processing_mode=args.mode,
                           allow_stream_copy=not args.no_copy, video_encoder="auto", enable_nvenc=True,
                           enable_hw_decode="auto", allow_cpu_fallback=True,
                           upload_chunk_bytes=1024 * 1024, progress_update_interval_ms=250,
                           segment_seconds=args.segment_seconds,
                           max_upload_bytes=source.stat().st_size + 1024)
        if args.concurrent:
            settings = replace(settings, enable_multiple_video_upload=True, processing_concurrency=2,
                               local_file_transfer_concurrency=3, cleanup_max_retries=1,
                               cleanup_retry_delay_seconds=0.2, delete_segment_after_verification=True)
            test_concurrent(settings, port, local, website, worker_origin, source, published)
            return
        admin_headers = {"Authorization": f"Bearer {ADMIN}"}
        with companion_server(settings, port):
            assert api_status(local)[0] == 401
            assert api_status(local, headers={"Authorization": f"Bearer {USER}"})[0] == 403
            assert api_status(local, headers={**admin_headers, "Origin": "https://other.invalid"})[0] == 403
            assert api_status(local, headers={**admin_headers, "Host": "attacker.invalid"})[0] == 403
            status, headers, _ = api_status(local, method="OPTIONS", headers={
                "Origin": website, "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type,x-filename,x-video-title",
            })
            assert status == 200 and headers["Access-Control-Allow-Origin"] == website
            subprocess.run(["node", "tests/browser_companion_smoke.mjs", website, worker_origin, local, str(source)],
                           check=True, env=os.environ.copy())
            identifier, = published
            row = get_video(settings.database_path, identifier)
            assert row["online_synced"] and row["cleanup_pending"] == 0
            assert row["original_size"] == source.stat().st_size
            assert not list(settings.uploads_dir.iterdir()) and not list(settings.processing_dir.iterdir())
            assert api_status(local, headers={"Authorization": f"Bearer {OTHER}"})[2]["jobs"] == []
            print(f"PASS upload {row['original_size']} bytes, {row['duration']:.2f}s, "
                  f"{row['segment_count']} segments, cleanup, admin scoping")
        with companion_server(settings, port):
            job, = api_status(local, headers=admin_headers)[2]["jobs"]
            assert job["phase"] == "READY" and job["verification"] == "verified" and job["cleanup"] == "CLEANUP_COMPLETED"
            if args.encoder:
                assert job["encoder"] == args.encoder, job
            print(f"PASS trạng thái READY, xác minh và dọn tệp sau khởi động lại companion, encoder={job['encoder']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--source", type=Path)
    parser.add_argument("--segment-seconds", type=Decimal, default=Decimal(4))
    parser.add_argument("--mode", choices=["auto", "copy", "cpu", "gpu"], default="auto")
    parser.add_argument("--no-copy", action="store_true")
    parser.add_argument("--batch", action="store_true")
    parser.add_argument("--concurrent", action="store_true")
    parser.add_argument("--encoder")
    parser.add_argument("--scratch-dir", type=Path, required=True)
    args = parser.parse_args()
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    args.scratch_dir.mkdir(parents=True, exist_ok=True)
    emulator = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    emulator.start()
    try:
        host, port = emulator.get_host_and_port()
        r2 = R2Settings(f"http://{host}:{port}", "browser-test", "local-test-key", "local-test-secret")
        with ExitStack() as stack:
            s3 = stack.enter_context(closing(boto3.client(
                "s3", endpoint_url=r2.endpoint_url, region_name="us-east-1",
                aws_access_key_id=r2.access_key_id, aws_secret_access_key=r2.secret_access_key,
            )))
            directory = stack.enter_context(TemporaryDirectory(prefix="browser-", dir=args.scratch_dir))
            s3.create_bucket(Bucket=r2.bucket_name)
            run(Path(directory).resolve(), args, r2, s3)
    finally:
        emulator.stop()


if __name__ == "__main__":
    main()
