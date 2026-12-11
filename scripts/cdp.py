"""A small Chrome DevTools Protocol client over --remote-debugging-pipe, standard library only.

Chrome reads commands from file descriptor 3 and writes answers to file descriptor 4, each message a JSON
object ended by a NUL byte. Used by scripts/smoke_frontend.py; no project dependency, the machine's Chrome.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from queue import Empty, Queue

CHROME_CANDIDATES = [
    os.environ.get("CHROME_PATH", ""),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    shutil.which("google-chrome") or "",
    shutil.which("chromium") or "",
    shutil.which("chromium-browser") or "",
]


def find_chrome() -> str:
    for path in CHROME_CANDIDATES:
        if path and Path(path).exists():
            return path
    raise SystemExit("Chrome bulunamadı; CHROME_PATH ortam değişkeniyle yolunu verin.")


class CdpError(RuntimeError):
    pass


class Browser:
    """One headless Chrome with one page. Events are collected; `console_errors` keeps the page's errors."""

    def __init__(self, width: int = 1280, height: int = 860, chrome: str | None = None) -> None:
        self.profile = tempfile.mkdtemp(prefix="gridlens-smoke-")
        to_chrome_r, to_chrome_w = os.pipe()
        from_chrome_r, from_chrome_w = os.pipe()

        args = [
            chrome or find_chrome(),
            "--headless=new",
            "--remote-debugging-pipe",
            f"--user-data-dir={self.profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-networking",
            "--use-angle=swiftshader",
            "--enable-unsafe-swiftshader",
            f"--window-size={width},{height}",
            "about:blank",
        ]
        # Chrome wants the pipe ends at 3 and 4; the shell's redirections put them there (Popen closes extra
        # descriptors after preexec_fn runs, so dup2 there would not survive).
        shell = ['/bin/sh', '-c', f'exec "$@" 3<&{to_chrome_r} 4>&{from_chrome_w}', 'sh', *args]
        self.proc = subprocess.Popen(
            shell, pass_fds=(to_chrome_r, from_chrome_w),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        os.close(to_chrome_r)
        os.close(from_chrome_w)
        self._out = os.fdopen(to_chrome_w, "wb", buffering=0)
        self._in = os.fdopen(from_chrome_r, "rb", buffering=0)
        self._next_id = 0
        self._lock = threading.Lock()
        self._answers: dict[int, Queue] = {}
        self.events: Queue = Queue()
        self.console_errors: list[str] = []
        self.requests_failed: list[str] = []
        self.dialogs: list[str] = []
        self.auto_accept_dialogs = True
        self.dialog_answer = True  # what an auto-handled confirm() answers (False: "İptal")
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self.session: str | None = None
        self._open_page(width, height)

    # protocol ---------------------------------------------------------------------------------------------
    def _read_loop(self) -> None:
        buffer = b""
        while True:
            chunk = self._in.read(65536)
            if not chunk:
                return
            buffer += chunk
            while b"\0" in buffer:
                raw, buffer = buffer.split(b"\0", 1)
                message = json.loads(raw)
                if "id" in message and message["id"] in self._answers:
                    self._answers[message["id"]].put(message)
                elif "method" in message:
                    self._on_event(message)

    def _on_event(self, message: dict) -> None:
        method, params = message["method"], message.get("params", {})
        if method == "Runtime.exceptionThrown":
            d = params["exceptionDetails"]
            text = d.get("exception", {}).get("description") or d.get("text", "")
            self.console_errors.append(f"exception: {text}")
        elif method == "Runtime.consoleAPICalled" and params.get("type") in ("error", "assert"):
            parts = [str(a.get("value", a.get("description", ""))) for a in params.get("args", [])]
            self.console_errors.append("console.error: " + " ".join(parts))
        elif method == "Log.entryAdded" and params["entry"].get("level") == "error":
            e = params["entry"]
            self.console_errors.append(f"log: {e.get('text', '')} {e.get('url', '')}".strip())
        elif method == "Page.javascriptDialogOpening":
            self.dialogs.append(f"{params.get('type')}: {params.get('message')}")
            if self.auto_accept_dialogs:
                threading.Thread(
                    target=self.send, args=("Page.handleJavaScriptDialog", {"accept": self.dialog_answer}), daemon=True
                ).start()
        self.events.put(message)

    def send(self, method: str, params: dict | None = None, timeout: float = 60.0, browser: bool = False) -> dict:
        with self._lock:
            self._next_id += 1
            mid = self._next_id
            self._answers[mid] = Queue()
        message = {"id": mid, "method": method, "params": params or {}}
        if self.session and not browser:
            message["sessionId"] = self.session
        self._out.write(json.dumps(message).encode() + b"\0")
        try:
            answer = self._answers[mid].get(timeout=timeout)
        except Empty:
            raise CdpError(f"{method}: {timeout} s içinde yanıt yok") from None
        finally:
            self._answers.pop(mid, None)
        if "error" in answer:
            raise CdpError(f"{method}: {answer['error']}")
        return answer.get("result", {})

    def _open_page(self, width: int, height: int) -> None:
        target = self.send("Target.createTarget", {"url": "about:blank"},
                           browser=True)
        attached = self.send("Target.attachToTarget", {"targetId": target["targetId"], "flatten": True},
                             browser=True)
        self.session = attached["sessionId"]
        for domain in ("Page", "Runtime", "Log", "Network"):
            self.send(f"{domain}.enable")
        self.viewport(width, height)

    # page helpers -------------------------------------------------------------------------------------------
    def viewport(self, width: int, height: int, mobile: bool = False) -> None:
        self.send("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 2 if mobile else 1, "mobile": mobile,
        })
        self.send("Emulation.setTouchEmulationEnabled", {"enabled": mobile})

    def navigate(self, url: str, timeout: float = 30.0) -> None:
        self.send("Page.navigate", {"url": url})
        self.wait_for("document.readyState === 'complete'", timeout=timeout)

    def evaluate(self, expression: str, timeout: float = 60.0):
        result = self.send("Runtime.evaluate", {
            "expression": expression, "awaitPromise": True, "returnByValue": True,
        }, timeout=timeout)
        if "exceptionDetails" in result:
            d = result["exceptionDetails"]
            raise CdpError(d.get("exception", {}).get("description") or d.get("text", "evaluate failed"))
        return result.get("result", {}).get("value")

    def run(self, statement: str, timeout: float = 60.0) -> None:
        """Evaluate for its effect only (the value, e.g. a map object, is not sent back)."""
        self.evaluate(f"void ({statement})", timeout=timeout)

    def wait_for(self, expression: str, timeout: float = 60.0, interval: float = 0.25):
        deadline = time.monotonic() + timeout
        while True:
            try:
                value = self.evaluate(expression)
            except CdpError:
                value = None
            if value:
                return value
            if time.monotonic() > deadline:
                raise CdpError(f"bekleme süresi doldu ({timeout} s): {expression}")
            time.sleep(interval)

    def screenshot(self, path: str | Path) -> None:
        data = self.send("Page.captureScreenshot", {"format": "png"})["data"]
        Path(path).write_bytes(base64.b64decode(data))

    def mouse(self, kind: str, x: float, y: float, buttons: int = 0, button: str = "none") -> None:
        self.send("Input.dispatchMouseEvent", {
            "type": kind, "x": x, "y": y, "button": button, "buttons": buttons, "clickCount": 1,
        })

    def click_at(self, x: float, y: float) -> None:
        self.mouse("mouseMoved", x, y)
        self.mouse("mousePressed", x, y, buttons=1, button="left")
        self.mouse("mouseReleased", x, y, buttons=0, button="left")

    def drag(self, x0: float, y0: float, x1: float, y1: float, steps: int = 8) -> None:
        self.mouse("mouseMoved", x0, y0)
        self.mouse("mousePressed", x0, y0, buttons=1, button="left")
        for i in range(1, steps + 1):
            t = i / steps
            self.mouse("mouseMoved", x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, buttons=1)
            time.sleep(0.03)
        self.mouse("mouseReleased", x1, y1, buttons=0, button="left")

    def close(self) -> None:
        try:
            self.send("Browser.close", browser=True, timeout=5)
        except Exception:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        shutil.rmtree(self.profile, ignore_errors=True)

    def __enter__(self) -> "Browser":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
