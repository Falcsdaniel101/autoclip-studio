"""End-to-end check of the real web UI in headless Microsoft Edge, driven over the Chrome DevTools Protocol (stdlib).

Starts `app.py --browser --no-open` with a temp AUTOCLIP_HOME/TAKECUT_HOME, opens the ?k= URL from the discovery file
and checks: the live preview image arrives (no endless spinner), the pinned preview leaves room for the controls,
dragging the caption updates the settings, a plain click never arms keyboard nudges (U5), toggling the headline never
moves the captions, and the client boxes match the boxes the backend measured. Screenshots: tests/output_examples/ui_*.png.

Run by hand on the fixed port: .venv\\Scripts\\python.exe tests\\test_frontend_ui.py [port]
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tests" / "output_examples"
EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
EDGE = next((p for p in EDGE_CANDIDATES if os.path.isfile(p)), None) or shutil.which("msedge")
VW, VH = 1440, 900


# ---------------------------------------------------------------- minimal websocket client (RFC 6455)

class WS:
    def __init__(self, url: str):
        hostport, path = url[len("ws://"):].split("/", 1)
        host, port = hostport.rsplit(":", 1)
        self.sock = socket.create_connection((host, int(port)), timeout=120)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("handshake websocket falhou")
            buf += chunk
        head, self.rest = buf.split(b"\r\n\r\n", 1)
        assert b" 101 " in head.split(b"\r\n")[0], head

    def _take(self, n: int) -> bytes:
        while len(self.rest) < n:
            chunk = self.sock.recv(1 << 16)
            if not chunk:
                raise ConnectionError("websocket fechado")
            self.rest += chunk
        out, self.rest = self.rest[:n], self.rest[n:]
        return out

    def send(self, text: str) -> None:
        data = text.encode()
        n = len(data)
        hdr = bytearray([0x81])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(bytes(hdr) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> str:
        msg = b""
        while True:
            b0, b1 = self._take(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._take(8))[0]
            payload = self._take(n)
            op = b0 & 0x0F
            if op == 0x8:
                raise ConnectionError("websocket fechado")
            if op in (0x9, 0xA):
                continue
            msg += payload
            if b0 & 0x80:
                return msg.decode("utf-8")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class CDP:
    def __init__(self, ws_url: str):
        self.ws = WS(ws_url)
        self.n = 0

    def send(self, method: str, **params):
        self.n += 1
        mid = self.n
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == mid:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})

    def js(self, expr: str):
        r = self.send("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r:
            raise RuntimeError(f"JS: {expr[:100]} -> {r['exceptionDetails']}")
        return r["result"].get("value")

    def wait(self, expr: str, timeout: float, what: str):
        end = time.time() + timeout
        while time.time() < end:
            v = self.js(expr)
            if v:
                return v
            time.sleep(0.2)
        raise TimeoutError(f"{what} (erros JS: {self.js('window.__errs || []')})")

    def shot(self, name: str) -> None:
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / name).write_bytes(base64.b64decode(self.send("Page.captureScreenshot", format="png")["data"]))

    def mouse(self, kind: str, x: float, y: float, buttons: int = 0, button: str = "none") -> None:
        self.send("Input.dispatchMouseEvent", type=kind, x=x, y=y, button=button, buttons=buttons, clickCount=1)

    def click(self, x: float, y: float) -> None:
        self.mouse("mouseMoved", x, y)
        self.mouse("mousePressed", x, y, buttons=1, button="left")
        self.mouse("mouseReleased", x, y, button="left")

    def key(self, key: str, vk: int) -> None:
        for t in ("rawKeyDown", "keyUp"):
            self.send("Input.dispatchKeyEvent", type=t, key=key, code=key, windowsVirtualKeyCode=vk)


def _get_state(info: dict) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{info['port']}/api/get_state", method="POST",
                                 data=json.dumps({"args": []}).encode(),
                                 headers={"Content-Type": "application/json", "X-TakeCut-Token": info["token"]})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())["data"]


BOX = "document.querySelector('.pv-box-captions')"
POS = "JSON.stringify(TC.settings.get('captions.position'))"
SPIN_DONE = "document.querySelector('.pv-spinner').hidden && !document.querySelector('.pv-stage').classList.contains('is-stale')"
TO_PREVIEW = ("(() => { const s = document.querySelector('.psec-preview'), sc = s.closest('.panel-scroll');"
              " sc.scrollTop += s.getBoundingClientRect().top - sc.getBoundingClientRect().top + 40; })()")
ERR_HOOK = ("window.__errs = []; addEventListener('error', e => __errs.push(String(e.message)));"
            " addEventListener('unhandledrejection', e => __errs.push(String(e.reason && (e.reason.message || e.reason))));")
SWITCH = """(() => { const sw = document.querySelector('#psec-headline .psec-head .switch');
    if (!sw) return null; SCROLL; const r = sw.getBoundingClientRect();
    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    return [r.left + r.width / 2, r.top + r.height / 2, !!(hit && sw.contains(hit))]; })()"""


def _box_center(c: CDP):
    return c.js(f"(() => {{ const b = {BOX}.getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height / 2]; }})()")


def _check_ui(c: CDP, info: dict, takes: Path) -> dict:
    r: dict = {}
    c.js(f"TC.api.call('add_folders', [{json.dumps(str(takes))}]).then(() => TC.app.refreshState())")
    c.wait("document.querySelectorAll('.folder-row').length === 1", 30, "pasta listada")
    c.js("localStorage.setItem('takecut.preview.pinned', 'true')")
    c.send("Page.reload")
    time.sleep(0.5)
    c.wait("document.readyState === 'complete' && !document.body.classList.contains('is-booting')", 120, "boot após reload")

    # 1) the live preview image arrives (imageWidth regression: the request threw and the spinner never ended)
    c.wait("(document.querySelector('.pv-img').getAttribute('src') || '').startsWith('data:image/png')", 120,
           "imagem da pré-visualização")
    c.wait(SPIN_DONE, 120, "fim do spinner")
    r["preview_img"] = c.js("[document.querySelector('.pv-img').naturalWidth, document.querySelector('.pv-img').naturalHeight]")
    assert c.js("document.querySelector('.pv-placeholder').hidden && document.querySelector('.pv-error').hidden")

    # 2) pinned 9:16: whole sticky section ≈ 55vh, stage clearly bigger than the old 190 px
    c.js(TO_PREVIEW)
    time.sleep(0.4)
    r["pinned_vertical"] = c.js("""(() => { const s = document.querySelector('.psec-preview'), st = document.querySelector('.pv-stage');
        const a = s.getBoundingClientRect(), b = st.getBoundingClientRect();
        return { pinned: s.classList.contains('is-pinned'), top: a.top - s.closest('.panel-scroll').getBoundingClientRect().top,
                 section_h: a.height, stage_w: b.width, stage_h: b.height, panel_scroll_h: s.closest('.panel-scroll').clientHeight }; })()""")
    pv = r["pinned_vertical"]
    assert pv["pinned"] and abs(pv["top"]) < 1, pv
    assert pv["section_h"] <= 0.56 * VH and pv["stage_w"] >= 260, pv
    c.shot("ui_preview_pinned_vertical.png")

    # 3) dragging the caption box updates the settings (local and stored)
    before = json.loads(c.js(POS))
    x, y = _box_center(c)
    c.mouse("mouseMoved", x, y)
    c.mouse("mousePressed", x, y, buttons=1, button="left")
    for i in range(1, 11):
        c.mouse("mouseMoved", x + 2 * i, y - 4 * i, buttons=1)
    c.mouse("mouseReleased", x + 20, y - 40, button="left")
    after = json.loads(c.js(POS))
    r["drag"] = {"before": before, "after": after}
    assert after["y"] < before["y"] - 0.02 and after["x"] > before["x"], r["drag"]
    assert c.js(f"document.activeElement !== {BOX}"), "o arrasto deixou o foco na caixa"
    end = time.time() + 15
    while _get_state(info)["settings"]["captions"]["position"] != after and time.time() < end:
        time.sleep(0.3)
    r["drag_stored"] = _get_state(info)["settings"]["captions"]["position"]
    assert r["drag_stored"] == after, r
    c.shot("ui_caption_dragged.png")

    # 4) U5: a click without movement never arms keyboard nudges; Tab focus still does (accessibility)
    pos0 = json.loads(c.js(POS))
    c.click(*_box_center(c))
    c.key("ArrowDown", 40)
    c.key("ArrowLeft", 37)
    time.sleep(0.7)
    pos1 = json.loads(c.js(POS))
    r["click_then_keys"] = {"before": pos0, "after": pos1}
    assert pos1 == pos0, r["click_then_keys"]
    c.key("Tab", 9)
    c.js(f"{BOX}.focus()")
    c.key("ArrowRight", 39)
    time.sleep(0.7)
    pos2 = json.loads(c.js(POS))
    r["tab_then_key"] = {"before": pos1, "after": pos2}
    assert pos2["x"] > pos1["x"] and pos2["y"] == pos1["y"], r["tab_then_key"]
    c.js(f"{BOX}.blur()")
    time.sleep(0.6)

    # 5) toggling the headline (real clicks under the pinned preview) never moves the captions
    pos3 = json.loads(c.js(POS))
    sw = c.js(SWITCH.replace("SCROLL", "sw.scrollIntoView({block: 'center'})"))
    assert sw and sw[2], f"chave do título ausente ou coberta pelo preview: {sw}"
    states = []
    for _ in range(2):
        c.click(sw[0], sw[1])
        time.sleep(0.4)
        sw = c.js(SWITCH.replace("SCROLL", "0"))
        assert sw[2], "o preview fixado passou a cobrir a chave do título"
        states.append(c.js("TC.settings.get('headline.enabled')"))
        if states[-1]:
            c.wait(SPIN_DONE, 120, "render com título")
            time.sleep(0.4)
            c.shot("ui_headline_on.png")
    time.sleep(1.0)
    r["headline_toggle"] = {"states": states, "before": pos3, "after": json.loads(c.js(POS)),
                            "stored": _get_state(info)["settings"]["captions"]["position"]}
    assert states == [True, False], r["headline_toggle"]
    assert r["headline_toggle"]["after"] == pos3 == r["headline_toggle"]["stored"], r["headline_toggle"]

    # 6) client boxes (browser font metrics) == boxes the backend measured on the rendered overlays
    for orient, (W, H) in (("vertical", (1080, 1920)), ("horizontal", (1920, 1080))):
        c.js(f"""TC.settings.set('format.orientation', '{orient}'); TC.settings.set('headline.text', 'Como eu triplico as vendas no TikTok');
                 TC.settings.set('headline.enabled', true); TC.settings.set('arrow.enabled', true); TC.preview.settingsChanged()""")
        cmp = c.js("""(async () => { const s = TC.settings.all();
            const res = await TC.api.call('render_preview', { settings: { format: s.format, captions: s.captions, headline: s.headline,
                                                              arrow: s.arrow }, sample_text: 'Uma linha de teste', max_width: 540 });
            const out = {}; for (const k of ['captions', 'headline', 'arrow']) out[k] = { server: res.boxes[k], local: TC.preview.localRect(k) };
            return out; })()""")
        diffs = {}
        for k, v in cmp.items():
            s, lo = v["server"], v["local"]
            diffs[k] = {"dy_px": round(max(abs(s["y0"] - lo["y0"]), abs(s["y1"] - lo["y1"])) * H, 1)}
            if k != "headline":  # the headline box keeps the wrap width (what its handles resize)
                diffs[k]["dx_px"] = round(max(abs(s["x0"] - lo["x0"]), abs(s["x1"] - lo["x1"])) * W, 1)
        r[f"boxes_{orient}"] = diffs
        assert all(d["dy_px"] <= 0.02 * H and d.get("dx_px", 0) <= 0.02 * W for d in diffs.values()), diffs
        c.wait(SPIN_DONE, 120, "render com título e seta")
        time.sleep(0.4)
        c.shot(f"ui_overlays_{orient}.png")
    c.js("TC.settings.set('headline.enabled', false); TC.settings.set('arrow.enabled', false); TC.preview.settingsChanged()")
    c.wait(SPIN_DONE, 120, "render sem título")

    # 7) pinned 16:9: the stage fills the panel width
    c.js(TO_PREVIEW)
    time.sleep(0.5)
    r["pinned_horizontal"] = c.js("""(() => { const s = document.querySelector('.psec-preview'), st = document.querySelector('.pv-stage'),
        f = document.querySelector('.pv-frame'), cs = getComputedStyle(f);
        return { section_h: s.getBoundingClientRect().height, stage_w: st.getBoundingClientRect().width,
                 frame_inner_w: f.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight) }; })()""")
    ph = r["pinned_horizontal"]
    assert ph["stage_w"] >= ph["frame_inner_w"] - 1 and ph["section_h"] <= 0.56 * VH, ph
    c.shot("ui_preview_pinned_horizontal.png")
    c.js("TC.settings.set('format.orientation', 'vertical'); TC.preview.settingsChanged()")
    c.wait(SPIN_DONE, 120, "render final")
    r["js_errors"] = c.js("window.__errs || []")
    assert r["js_errors"] == [], r["js_errors"]
    return r


def run_ui(work: Path, port: int = 0) -> dict:
    home = work / "home"
    takes = work / "Meu video"
    profile = work / "edge"
    for d in (home, takes, profile):
        d.mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "tests" / "fixtures" / "Videos" / "01.mp4", takes / "take1.mp4")
    env = dict(os.environ, AUTOCLIP_HOME=str(home), TAKECUT_HOME=str(home), PYTHONUTF8="1")
    log = open(work / "app.log", "wb")
    app = subprocess.Popen([sys.executable, str(ROOT / "app.py"), "--browser", "--port", str(port), "--no-open"],
                           cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
    edge = None
    c = None
    try:
        info = None
        end = time.time() + 60
        while time.time() < end and info is None:
            p = next(home.rglob("backend.json"), None)
            if p:
                try:
                    info = json.loads(p.read_text(encoding="utf-8-sig"))
                except ValueError:
                    pass
            if app.poll() is not None:
                raise RuntimeError("app.py terminou ao iniciar: " + (work / "app.log").read_text("utf-8", "replace"))
            time.sleep(0.2)
        assert info, "arquivo de descoberta do backend não apareceu"
        edge = subprocess.Popen([EDGE, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}",
                                 f"--window-size={VW},{VH}", "--no-first-run", "--no-default-browser-check",
                                 "--disable-extensions", "--disable-sync", "about:blank"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        dev_port = None
        end = time.time() + 30
        while time.time() < end and dev_port is None:
            f = profile / "DevToolsActivePort"
            if f.is_file() and f.read_text().strip():
                dev_port = int(f.read_text().split()[0])
            time.sleep(0.2)
        assert dev_port, "o Edge não abriu a porta de depuração"
        with urllib.request.urlopen(f"http://127.0.0.1:{dev_port}/json/list", timeout=10) as resp:
            page = next(t for t in json.loads(resp.read().decode()) if t["type"] == "page")
        c = CDP(page["webSocketDebuggerUrl"])
        c.send("Page.enable")
        c.send("Runtime.enable")
        c.send("Page.addScriptToEvaluateOnNewDocument", source=ERR_HOOK)
        c.send("Emulation.setDeviceMetricsOverride", width=VW, height=VH, deviceScaleFactor=1, mobile=False)
        c.send("Page.navigate", url=f"http://127.0.0.1:{info['port']}/?k={info['ui_key']}")
        c.wait("document.readyState === 'complete' && !document.body.classList.contains('is-booting')", 120, "boot da interface")
        return _check_ui(c, info, takes)
    finally:
        if c is not None:
            try:
                c.send("Browser.close")
            except Exception:
                pass
            c.ws.close()
        if edge is not None:
            try:
                edge.wait(10)
            except subprocess.TimeoutExpired:
                edge.kill()
                edge.wait(10)
        app.terminate()
        try:
            app.wait(15)
        except subprocess.TimeoutExpired:
            app.kill()
            app.wait(10)
        log.close()


@pytest.mark.slow
@pytest.mark.skipif(EDGE is None or sys.platform != "win32", reason="Microsoft Edge não encontrado")
def test_real_ui_in_headless_edge(tmp_path):
    res = run_ui(tmp_path)
    assert res["preview_img"][0] > 0


if __name__ == "__main__":
    work = Path(tempfile.mkdtemp(prefix="ui_check_"))
    try:
        print(json.dumps(run_ui(work, int(sys.argv[1]) if len(sys.argv) > 1 else 8796), indent=1, ensure_ascii=False))
    finally:
        shutil.rmtree(work, ignore_errors=True)
