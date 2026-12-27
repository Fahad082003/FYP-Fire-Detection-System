"""Video relay: turns the RTSP link of a camera into MJPEG, which browsers can show. The supervisor (start.ps1) runs it.

GET /<camera id> with the X-Device-Key header, on this PC only; the Sentinel server asks for it when somebody watches the camera
(views.camera_stream). The links come from the server's own camera list, so a camera added on the Live Cameras page needs no other setup.
A camera is read only while somebody watches it, each in a process of its own: OpenCV opens the cameras of one process one after
another, so three cameras took 8 s instead of 3. When no new picture arrives the response ends: an old picture is never
repeated as if it were live. Links hold passwords: they are never printed.
"""
import hmac
import json
import os
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("OPENCV_LOG_LEVEL", "SILENT")  # its messages can contain the link
import cv2  # noqa: E402

FPS, MAX_WIDTH = 10, 1280
# A camera opens in 2 to 4 s; the server waits 30 s, then the page asks again.
FIRST_PICTURE_SECONDS, STALE_SECONDS, IDLE_SECONDS = 28, 8, 60


class Camera(threading.Thread):
    """Reads one link while it is watched and keeps only the latest JPEG, shared by every viewer."""

    def __init__(self, camera_id: str, url: str):
        super().__init__(daemon=True)
        self.camera_id, self.url = camera_id, url
        self.jpeg, self.seq, self.cond = None, 0, threading.Condition()
        self.used = time.monotonic()

    def watched(self) -> bool:
        return time.monotonic() - self.used < IDLE_SECONDS

    def run(self):
        while self.watched():
            # The link goes through stdin: a command line is visible to other programs.
            reader = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--read"], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            threading.Thread(target=self.stop_when_idle, args=(reader,), daemon=True).start()
            opened = False
            try:
                reader.stdin.write(self.url.encode())
                reader.stdin.close()
                while len(size := reader.stdout.read(4)) == 4:
                    jpeg = reader.stdout.read(struct.unpack(">I", size)[0])
                    if not opened:
                        opened = True
                        print(time.strftime("%H:%M:%S"), self.camera_id, "video opened", flush=True)
                    with self.cond:
                        self.jpeg, self.seq = jpeg, self.seq + 1
                        self.cond.notify_all()
            except OSError:
                pass  # the reader ended
            finally:
                reader.kill()
                reader.stdout.close()
                reader.wait()
            if not opened:
                print(time.strftime("%H:%M:%S"), self.camera_id,
                      "video did not open (address, password or channel wrong, or camera off)", flush=True)
            time.sleep(1)

    def stop_when_idle(self, reader):
        while reader.poll() is None:
            if not self.watched():
                reader.kill()
            time.sleep(1)

    def next_picture(self, seen: int, seconds: float):
        """(jpeg, number) newer than `seen`, or None."""
        with self.cond:
            self.used = time.monotonic()
            fresh = self.cond.wait_for(lambda: self.seq != seen, timeout=seconds)
            self.used = time.monotonic()
            return (self.jpeg, self.seq) if fresh else None


def read_camera(url: str, out) -> None:
    """The reader process: writes JPEGs (4 bytes length, then the picture) until the camera fails or the relay is gone."""
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 10000])
    due = 0.0
    while cap.grab():
        now = time.monotonic()
        if now < due:
            continue
        due = now + 1 / FPS
        ok, frame = cap.retrieve()
        if ok and frame.shape[1] > MAX_WIDTH:
            height = round(frame.shape[0] * MAX_WIDTH / frame.shape[1])
            frame = cv2.resize(frame, (MAX_WIDTH, height), interpolation=cv2.INTER_AREA)
        if ok:
            ok, buffer = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ok:
            out.write(struct.pack(">I", len(buffer)) + buffer.tobytes())
            out.flush()


class Relay:
    def __init__(self, api: str, key: str):
        self.api, self.key = api.rstrip("/"), key
        self.cameras, self.lock = {}, threading.Lock()

    def link(self, camera_id: str) -> str:
        request = urllib.request.Request(f"{self.api}/api/cameras", headers={"X-Device-Key": self.key})
        with urllib.request.urlopen(request, timeout=10) as response:
            return next((c.get("streamUrl") or "" for c in json.loads(response.read()) if c["id"] == camera_id), "")

    def camera(self, camera_id: str) -> Camera | None:
        url = self.link(camera_id)  # asked every time: an edited link or a deleted camera counts at once
        if not url.startswith(("rtsp://", "rtsps://")):
            return None
        with self.lock:
            camera = self.cameras.get(camera_id)
            if camera is None or camera.url != url or not camera.is_alive():
                camera = self.cameras[camera_id] = Camera(camera_id, url)
                camera.start()
            return camera


def make_handler(relay: Relay):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if not hmac.compare_digest(self.headers.get("X-Device-Key", ""), relay.key):
                return self.send_error(401)
            try:
                camera = relay.camera(self.path.strip("/"))
            except (OSError, ValueError):
                return self.send_error(502, "The camera list is unavailable")
            if camera is None:
                return self.send_error(404)
            picture = camera.next_picture(camera.seq, FIRST_PICTURE_SECONDS)
            if picture is None:
                return self.send_error(503, "No picture from the camera")
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                while picture:
                    jpeg, seq = picture
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpeg) + jpeg + b"\r\n")
                    picture = camera.next_picture(seq, STALE_SECONDS)
            except OSError:
                pass  # the viewer closed the page

        def log_message(self, *args):
            pass

    return Handler


def serve(api: str, key: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(Relay(api, key)))
    server.daemon_threads = True
    return server


if __name__ == "__main__":
    if sys.argv[1:] == ["--read"]:
        try:
            read_camera(sys.stdin.read(), sys.stdout.buffer)
        except OSError:
            pass  # the relay closed the pipe
        os._exit(0)
    device_key = os.environ.get("SENTINEL_DEVICE_KEY", "")
    if not device_key:
        raise SystemExit("SENTINEL_DEVICE_KEY is not set (the supervisor sets it from .env).")
    relay_port = int(os.environ.get("SENTINEL_VIDEO_PORT", "8091"))
    print(f"Video relay on http://127.0.0.1:{relay_port}", flush=True)
    serve(os.environ.get("SENTINEL_API_URL", "http://127.0.0.1:5291"), device_key, relay_port).serve_forever()
