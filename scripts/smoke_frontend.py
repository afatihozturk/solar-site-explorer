"""Front-end smoke test in the machine's headless Chrome (no project dependency, no test framework).

Starts the app on a free port with a temporary project database (GRIDLENS_DB_PATH), or uses --url, and
checks that the page opens without console errors and that the flows below work end to end:

  point    type "36.95, 38.95" (Harran): place name, then the terrain, horizon, solar and production cards
  polygon  (added in V2-4b) paste a site, validate, save, reload, delete
  project_delete  (Parça 5) delete the open project: question, cancel, clean new-project state
  suitability  (V2-5) the score card: weights (a wrong sum is never sent, new weights give a new score),
           reset, a missing total score, and a slow answer for an earlier point dropped

V2-5: the point and polygon flows also check the suitability card in the "Arazi" tab (the 100 m note only
in point mode, the polygon's own statistics, the confidence as a separate field, the disclaimer, the
result recorded for a saved site).

Parça 5, ön iş 3 (layout): sticky tab bar, one site summary (no separate "Seçilen nokta" while a site is open,
the coordinate once), method notes in a closed "Yöntem ve sınırlar", a visible one-sentence disclaimer, the
Kaydet button's states, "+ Yeni proje" only inside the project selector (cancel keeps the project), two map
tool groups and a filled background for the open mode.

The OpenStreetMap street layer is never switched on (OSM tile policy). The point flow uses the real external
services through the app (cached after the first run). Screenshots go to --screens (default: a temporary
folder outside the repository).

    .venv/bin/python scripts/smoke_frontend.py                 # all flows, desktop and phone width
    .venv/bin/python scripts/smoke_frontend.py --flows point --url http://localhost:8000
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp import Browser, CdpError  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DESKTOP = (1280, 860)
PHONE = (390, 844)
CARD_TIMEOUT_S = 150.0  # first run with an empty cache: horizon and production may take a while


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """The app under uvicorn with its own temporary database, so the user's projects are never touched."""

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="gridlens-smoke-db-")
        self.port = free_port()
        env = dict(os.environ, GRIDLENS_DB_PATH=str(Path(self.tmp.name) / "smoke.sqlite3"))
        python = ROOT / ".venv" / "bin" / "python"
        self.log = open(Path(self.tmp.name) / "server.log", "wb")
        self.proc = subprocess.Popen(
            [str(python if python.exists() else sys.executable), "-m", "uvicorn", "backend.main:app",
             "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=ROOT, env=env, stdout=self.log, stderr=subprocess.STDOUT,
        )
        self.url = f"http://127.0.0.1:{self.port}/"
        deadline = time.monotonic() + 30
        while True:
            try:
                urllib.request.urlopen(self.url, timeout=2).read()
                return
            except OSError:
                if self.proc.poll() is not None or time.monotonic() > deadline:
                    self.stop()
                    raise SystemExit("Sunucu açılamadı; uvicorn çıktısına bakın.")
                time.sleep(0.3)

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()
        self.tmp.cleanup()


class Check:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def __call__(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append((name, bool(ok), detail))
        print(f"  [{'ok' if ok else 'HATA'}] {name}" + (f": {detail}" if detail else ""), flush=True)
        return bool(ok)

    @property
    def failed(self) -> int:
        return sum(1 for _, ok, _ in self.results if not ok)


def visible(selector: str) -> str:
    """JS: the element exists, is not hidden and takes up space."""
    return (f"(() => {{ const e = document.querySelector({selector!r}); if (!e) return false; "
            f"if (e.closest('[hidden]')) return false; const r = e.getBoundingClientRect(); "
            f"return r.width > 0 && r.height > 0; }})()")


def text(b: Browser, selector: str) -> str:
    return b.evaluate(f"(document.querySelector({selector!r}) || {{}}).textContent || ''").strip()


def bg(b: Browser, selector: str) -> str:
    return b.evaluate(f"getComputedStyle(document.querySelector({selector!r})).backgroundColor")


ACCENT_RGB = "rgb(47, 107, 90)"  # --accent-terrain #2F6B5A
SUIT_DISCLAIMER = "Bu skor hukuki uygunluk, imar izni ya da yatırım garantisi değildir."
SUIT_READY = "!document.getElementById('suit-body').hidden"
SUIT_SCORE = "(e => e ? e.textContent.trim() : '')(document.querySelector('#suit-score [aria-hidden]'))"


def tr1(value: float) -> str:
    """A score as the page writes it: one decimal, decimal comma (Intl tr-TR)."""
    return f"{value:.1f}".replace(".", ",")


def suit_shot(b: Browser, path: Path, anchor: str = "suit-card") -> None:
    """Scroll the panel so the suitability card (or the element `anchor`) starts at the top, then take a screenshot."""
    b.run("(() => { const p = document.querySelector('.panel'); "
          f"const c = document.getElementById({anchor!r}); "
          "p.scrollTop += c.getBoundingClientRect().top - p.getBoundingClientRect().top - 44; })()")
    time.sleep(0.3)
    b.screenshot(path)
    b.run("document.querySelector('.panel').scrollTop = 0")


def check_suitability_card(b: Browser, check: Check, mode: str, label: str) -> None:
    """V2-5: what the card shows in either mode (the values themselves come from the server)."""
    info = b.evaluate(
        "(() => { const q = id => document.getElementById(id); return {"
        "inTab: q('panel-terrain').contains(q('suit-card')), mode: q('suit-card').dataset.mode, "
        "scope: q('suit-scope').textContent, score: (document.querySelector('#suit-score [aria-hidden]') || {}).textContent || '', "
        "scoreText: (document.querySelector('#suit-score .visually-hidden') || {}).textContent || '', "
        "level: q('suit-level').textContent.trim(), levelOutside: !q('suit-score').contains(q('suit-level')), "
        "reasons: q('suit-reasons').children.length, "
        "rows: [...q('suit-components').rows].map(r => [...r.cells].map(c => c.textContent.trim())), "
        "inputs: ['slope','aspect','energy'].map(k => !!document.querySelector(`label[for=suit-w-${k}]`) && !!q('suit-w-' + k).value), "
        "stats: q('suit-stats').innerText, disclaimer: q('suit-disclaimer').textContent.trim(), "
        "method: q('suit-method-body').textContent, alert: q('suit-w-error').getAttribute('role') }; })()")
    check(f"uygunluk kartı Arazi sekmesinde ({label})", info["inTab"] and b.evaluate(visible("#suit-card"))
          and info["mode"] == mode, f"kip {info['mode']}")
    if mode == "point":
        check("nokta kipinde 100 m çevre notu", "100 m" in info["scope"] and "Nokta modu" in info["scope"], info["scope"])
    else:
        check("poligon kipinde 100 m notu yok, sahanın tamamı", "100 m" not in info["scope"]
              and info["scope"].startswith("Sahanın tamamı"), info["scope"])
    check(f"toplam puan metniyle ({label})", re.fullmatch(r"\d{1,3},\d / 100", info["score"]) is not None
          and info["scoreText"] == "100 üzerinden " + info["score"].split(" ")[0], f"{info['score']} | {info['scoreText']}")
    check(f"güven ayrı alan, nedenleriyle ({label})", info["level"] in ("Yüksek", "Orta", "Düşük") and info["levelOutside"]
          and info["reasons"] >= 1, info["level"])
    names = [r[0] for r in info["rows"]]
    check(f"bileşenler: ham değer, puan, ağırlık ({label})", names == ["Eğim", "Bakı", "Enerji"]
          and all(len(r) == 5 and r[1] and r[3] for r in info["rows"]) and "kWh/kWp" in info["rows"][2][1],
          " | ".join("/".join(r) for r in info["rows"]))
    check(f"üç etiketli ağırlık girişi ({label})", info["inputs"] == [True, True, True] and info["alert"] == "alert")
    check(f"arazi istatistikleri ({label})", all(w in info["stats"] for w in (
        "medyan", "p90", "en düşük", "en yüksek", "vektörel ortalama", "Örnek sayısı", "Eksik piksel", "DEM kaynağı")),
        info["stats"].replace("\n", " / ")[:160])
    check(f"uyarı cümlesi görünür ({label})", info["disclaimer"] == SUIT_DISCLAIMER and b.evaluate(visible("#suit-disclaimer")))
    check(f"yöntem ve eşikler kapalı bölümde ({label})", "≤ 3° ise 100" in info["method"] and "1.642,5" in info["method"]
          and not b.evaluate("document.getElementById('suit-method-body').checkVisibility()"), info["method"][:80])


def check_layout_basics(b: Browser, check: Check) -> None:
    """Ön iş 3: what the page shows before any point or site (project bar, map tool groups)."""
    check("Yeni proje yalnız proje seçicide", b.evaluate(
        "document.getElementById('new-project') === null && "
        "![...document.querySelectorAll('button')].some(x => x.textContent.trim().startsWith('Yeni proje')) && "
        "[...document.getElementById('project-select').options].some(o => o.value === 'new' && o.textContent.includes('Yeni proje'))"))
    check("Projeyi sil erişilebilir adla", b.evaluate(
        "(e => !!e && e.getAttribute('aria-label') === 'Projeyi sil')(document.getElementById('delete-project'))"))
    groups = b.evaluate(
        "[...document.querySelectorAll('.map-bars [role=group]')].map(g => g.getAttribute('aria-label') + ':' + "
        "[...g.querySelectorAll('button')].map(x => x.id).join(','))")
    check("harita araçları iki grup (Görünüm, Çizim)", groups == [
        "Görünüm:basemap-toggle,view-toggle,orbit-toggle",
        "Çizim:tool-point,tool-draw,tool-edit,tool-delete,tool-fit"], "; ".join(groups))
    pressed, idle = bg(b, "#tool-point"), bg(b, "#tool-draw")
    check("açık mod dolgu rengiyle", pressed == ACCENT_RGB and pressed != idle
          and b.evaluate("getComputedStyle(document.getElementById('tool-point')).color") == "rgb(255, 255, 255)",
          f"açık {pressed}, kapalı {idle}")
    check("kapalı araç soluk görünüyor", b.evaluate(
        "document.getElementById('tool-fit').disabled && "
        "parseFloat(getComputedStyle(document.getElementById('tool-fit')).opacity) < 1"))
    check("boş projede Kaydet kapalı", text(b, "#save-button") == "Kaydet"
          and b.evaluate("document.getElementById('save-button').disabled"), text(b, "#save-button"))


def open_page(b: Browser, url: str, check: Check) -> bool:
    b.navigate(url)
    try:
        b.wait_for("!!document.querySelector('#map canvas')", timeout=30)
        b.wait_for("!document.getElementById('view-toggle').disabled", timeout=30)
    except CdpError as exc:
        return check("sayfa açıldı", False, str(exc))
    check("sayfa açıldı", True)
    icon = b.evaluate("(document.querySelector('link[rel=icon]') || {}).href || ''")
    check("favicon bağlı", icon.endswith("favicon.svg"), icon)
    street = b.evaluate("document.getElementById('basemap-toggle').getAttribute('aria-pressed')")
    check("OSM sokak katmanı kapalı", street == "false")
    return True


def flow_point(b: Browser, url: str, check: Check, screens: Path, tag: str) -> None:
    print(f"nokta akışı ({tag})", flush=True)
    if not open_page(b, url, check):
        return
    b.run("(() => { const i = document.getElementById('search-input'); i.value = '36.95, 38.95'; "
          "i.dispatchEvent(new Event('input', {bubbles: true})); "
          "document.getElementById('search-form').requestSubmit(); })()")
    try:
        b.wait_for(visible("#coords"), timeout=30)
        check("koordinat kabul edildi", True, text(b, "#coords-value"))
    except CdpError as exc:
        check("koordinat kabul edildi", False, str(exc))
        return
    try:
        b.wait_for("(t => t.length > 0 && !t.endsWith('…'))(document.getElementById('place-name').textContent.trim())",
                   timeout=30)  # "Konum kontrol ediliyor…" comes first
        name = text(b, "#place-name")
        check("konum adı", "Harran" in name or "Şanlıurfa" in name, name)
    except CdpError as exc:
        check("konum adı", False, str(exc))
    for card, body in (("Arazi", "#terrain-body"), ("Ufuk", "#horizon-body"), ("Güneş", "#solar-body"),
                       ("Üretim", "#pv-body")):
        try:
            b.wait_for(f"!document.querySelector({body!r}).hidden", timeout=CARD_TIMEOUT_S)
            check(f"{card} kartı doldu", True)
        except CdpError:
            status = text(b, body.replace("-body", "-status"))
            check(f"{card} kartı doldu", False, status or "zaman aşımı")
    elevation = text(b, "#t-elev-point")
    check("rakım gösterildi", elevation.endswith("m"), elevation)
    try:
        b.wait_for(SUIT_READY, CARD_TIMEOUT_S)
        check_suitability_card(b, check, "point", "nokta")
        suit_shot(b, screens / f"suitability_point_{tag}.png")
    except CdpError:
        check("uygunluk kartı doldu (nokta)", False, text(b, "#suit-status") or "zaman aşımı")
    check("sekme çubuğu yapışkan", b.evaluate("getComputedStyle(document.getElementById('tabs')).position") == "sticky")
    check("noktada Seçilen nokta görünüyor", b.evaluate(visible("#coords")))
    if tag == "desktop":
        top, bottom = b.evaluate("[document.querySelector('#terrain-card').getBoundingClientRect().top, "
                                 "document.querySelector('.panel').getBoundingClientRect().bottom]")
        check("sonuçlar kaydırmadan görünüyor (nokta)", top < bottom - 120, f"kart {top:.0f}, panel sonu {bottom:.0f}")
    time.sleep(1.0)
    b.screenshot(screens / f"point_{tag}.png")

    # 2D/3D switch, a click on the map, the swap offer and a point at sea (V1 behaviour).
    b.run("document.getElementById('view-toggle').click()")
    flat = b.wait_for("document.getElementById('view-toggle').getAttribute('aria-pressed') === 'false'", 5)
    b.run("document.getElementById('view-toggle').click()")
    check("2D/3D geçişi", flat and b.evaluate(
        "document.getElementById('view-toggle').getAttribute('aria-pressed') === 'true'"))
    # A pressed view toggle gets a light accent fill (not only a coloured outline); #2F6B5A on it is 5.0:1.
    view_bg = bg(b, "#view-toggle")
    check("basılı 2D/3D düğmesi dolgulu", view_bg == "rgb(220, 234, 228)", view_bg)
    before = text(b, "#coords-value")
    box = b.evaluate("(r => [r.left + r.width * 0.6, r.top + r.height * 0.55])("
                     "document.getElementById('map').getBoundingClientRect())")
    time.sleep(2.0)  # let the flight settle; a click during a flight still selects a point
    b.click_at(*box)
    try:
        b.wait_for(f"document.getElementById('coords-value').textContent.trim() !== {before!r}", 10)
        b.wait_for(f"!document.querySelector('#terrain-body').hidden", CARD_TIMEOUT_S)
        check("haritaya tıklama noktayı seçti", True, text(b, "#coords-value"))
    except CdpError as exc:
        check("haritaya tıklama noktayı seçti", False, str(exc))

    def submit(value: str) -> None:
        b.run("(() => { const i = document.getElementById('search-input'); "
              f"i.value = {value!r}; document.getElementById('search-form').requestSubmit(); }})()")

    submit("32.85, 39.92")
    try:
        b.wait_for(visible("#swap"), 20)
        check("yer değiştirme önerisi", "dışında" in text(b, "#message"), text(b, "#message"))
        b.run("document.getElementById('swap-button').click()")
        b.wait_for("(t => t.length > 0 && !t.endsWith('…'))(document.getElementById('place-name').textContent.trim())", 30)
        check("öneri kabul edilince Ankara", "Ankara" in text(b, "#place-name"), text(b, "#place-name"))
    except CdpError as exc:
        check("yer değiştirme önerisi", False, str(exc))
    submit("40.75, 28.25")
    try:
        b.wait_for("document.getElementById('message').textContent.includes('denizde')", 20)
        check("deniz noktası reddedildi", b.evaluate("document.getElementById('terrain-card').hidden"))
    except CdpError as exc:
        check("deniz noktası reddedildi", False, str(exc))


HARRAN_SITE = "36.9487, 38.9477\n36.9487, 38.9522\n36.9514, 38.9522\n36.9514, 38.9477"
# Ankara written [lon, lat]: read as lat 32.85 it lands outside Turkey, swapped it is in Çankaya.
ANKARA_SWAPPED = "32.850, 39.920\n32.854, 39.920\n32.854, 39.923\n32.850, 39.923"
# 900 m x 780 m around Harran with a 360 m x 330 m hole in the middle: the centroid falls in the hole.
HOLED_SITE = {"type": "Polygon", "coordinates": [
    [[38.9450, 36.9470], [38.9550, 36.9470], [38.9550, 36.9540], [38.9450, 36.9540], [38.9450, 36.9470]],
    [[38.9480, 36.9490], [38.9480, 36.9520], [38.9520, 36.9520], [38.9520, 36.9490], [38.9480, 36.9490]]]}
SITE_READY = ("!document.getElementById('site-section').hidden && "
              "!document.getElementById('site-figures').hidden && "
              "!document.getElementById('site-status').textContent.includes('doğrulanıyor')")


def settle(b: Browser, timeout: float = 30.0) -> None:
    """Wait until the map stops moving (a fit to a site flies there, which takes a few seconds)."""
    time.sleep(0.3)
    b.wait_for("import('/dom.js').then(m => !m.state.map.isMoving())", timeout)


def flow_polygon(b: Browser, url: str, check: Check, screens: Path, tag: str) -> None:
    print(f"poligon akışı ({tag})", flush=True)
    if not open_page(b, url, check):
        return
    try:
        b.wait_for("!document.getElementById('tool-draw').disabled", 30)
        check("çizim aracı hazır (Terra Draw)", True)
    except CdpError as exc:
        check("çizim aracı hazır (Terra Draw)", False, str(exc))
        return
    check("başta sekmeler gizli, nokta seçili", b.evaluate(
        "document.getElementById('tabs').hidden && "
        "document.getElementById('tool-point').getAttribute('aria-pressed') === 'true'"))
    check_layout_basics(b, check)

    def paste(lines: str) -> None:
        b.run("(() => { document.getElementById('paste').open = true; "
              f"document.getElementById('paste-input').value = {lines!r}; "
              "document.getElementById('paste-button').click(); })()")

    # 1. Paste a site, the server measures it, the cards follow its location point.
    paste(HARRAN_SITE)
    try:
        b.wait_for(SITE_READY, 30)
        area = text(b, "#site-area")
        check("yapıştırılan saha doğrulandı", "dönüm" in area and "120.099" in area, area)
        check("konum noktası gösterildi", "ağırlık merkezi" in text(b, "#site-location"), text(b, "#site-location"))
        check("kaydedilmedi işareti", b.evaluate(visible("#site-unsaved")))
        check("Kaydet etkin", b.evaluate("!document.getElementById('save-button').disabled")
              and text(b, "#save-button") == "Kaydet", text(b, "#save-button"))
        check("alan önce dönüm, sonra m²", re.fullmatch(r"[\d.,]+ dönüm · [\d.]+ m²", area) is not None, area)
        b.wait_for("!document.querySelector('#terrain-body').hidden", CARD_TIMEOUT_S)
        b.wait_for("document.getElementById('location').classList.contains('on-site')", 10)
        # The method notes are in a closed "Yöntem ve sınırlar"; opened, the cards note is there and visible.
        closed = b.evaluate("!document.getElementById('site-method').open && "
                            "document.getElementById('site-method').contains(document.getElementById('cards-note')) && "
                            "document.getElementById('site-method').contains(document.getElementById('site-note'))")
        b.run("document.getElementById('site-method').open = true")
        check("kartlar sahanın konum noktası için (Yöntem ve sınırlar içinde)",
              closed and b.evaluate(visible("#cards-note")), text(b, "#cards-note"))
        b.run("document.getElementById('site-method').open = false")
    except CdpError as exc:
        check("yapıştırılan saha doğrulandı", False, str(exc))
        return
    try:
        b.wait_for(SUIT_READY + " && document.getElementById('suit-card').dataset.mode === 'polygon'", CARD_TIMEOUT_S)
        check_suitability_card(b, check, "polygon", "poligon")
        # The polygon's own pixels (Harran site: 160 GLO-30 pixels), not the 100 m circle's.
        expected = api(url, "POST", "api/suitability", {"geometry": {"type": "Polygon", "coordinates": [[
            [38.9477, 36.9487], [38.9522, 36.9487], [38.9522, 36.9514], [38.9477, 36.9514], [38.9477, 36.9487]]]}})
        n = expected["terrain"]["samples"]["pixel_count"]
        stats = b.evaluate("document.getElementById('suit-stats').innerText")
        check("poligon istatistikleri sunucuyla aynı", f"{n:,} piksel".replace(",", ".") in stats
              and b.evaluate(SUIT_SCORE) == tr1(expected["score"]) + " / 100", f"{n} piksel, puan {b.evaluate(SUIT_SCORE)}")
        check("kaydedilmemiş sahada kayıt notu yok", b.evaluate("document.getElementById('suit-record').hidden"))
        suit_shot(b, screens / f"suitability_polygon_{tag}.png")
    except CdpError:
        check("uygunluk kartı doldu (poligon)", False, text(b, "#suit-status") or "zaman aşımı")
    note = text(b, "#site-note")
    check("yöntem notu (AEQD, tolerans)", "AEQD" in note and "1.600 m" in note, note)
    # A closed <details> keeps its content laid out (content-visibility), so ask the browser whether it is shown.
    check("yöntem notu kapalı bölümde, ekranda değil", not b.evaluate("document.getElementById('site-note').checkVisibility()")
          and "AEQD" not in b.evaluate("document.querySelector('.panel').innerText"))
    # One site summary: no separate "Seçilen nokta", the location point's coordinate once on screen.
    point = text(b, "#site-location").split(" · ")[0]
    shown = b.evaluate(f"document.querySelector('.panel').innerText.split({point!r}).length - 1")
    check("sahada Seçilen nokta gizli, koordinat bir kez", not b.evaluate(visible("#coords"))
          and b.evaluate(visible("#site-location")) and shown == 1, f"{point} × {shown}")
    # Place name, imagery date and the summary read as one block: no divider between them while on the site.
    divider = b.evaluate("getComputedStyle(document.getElementById('site-section')).borderTopWidth")
    check("konum adı ve saha özeti tek blok (arada çizgi yok)", divider == "0px", divider)
    disclaimer = text(b, "#site-disclaimer")
    check("hukuki uyarı görünür, tek cümle", b.evaluate(visible("#site-disclaimer"))
          and disclaimer.count(".") == 1 and disclaimer.endswith("doğrulanmalıdır.") and "imar" in disclaimer, disclaimer)
    check("uyarılarda kod adı yok", not b.evaluate(
        "/near_boundary|vertices_merged|extra_dimensions_dropped/.test(document.body.innerText)"))

    # 2. Tabs: production cards in the second tab.
    b.run("document.getElementById('tab-production').click()")
    check("Üretim sekmesi", b.evaluate(visible("#pv-card")) and not b.evaluate(visible("#terrain-card")))
    b.run("document.getElementById('tab-terrain').click()")

    # 3. Name and save: the project is created with the site.
    b.run("(() => { const s = document.getElementById('site-name'); s.value = 'Kuzey parsel'; "
          "s.dispatchEvent(new Event('input', {bubbles: true})); "
          "const p = document.getElementById('project-name'); p.value = 'Duman testi'; "
          "p.dispatchEvent(new Event('input', {bubbles: true})); "
          "document.getElementById('save-button').click(); })()")
    try:
        b.wait_for("document.getElementById('save-status').textContent === 'Kaydedildi.'", 20)
        options = b.evaluate("[...document.getElementById('project-select').options].map(o => o.textContent)")
        check("proje ve saha kaydedildi", "Duman testi (1 saha)" in options, ", ".join(options))
        check("kaydedilince işaret kalktı", not b.evaluate(visible("#site-unsaved"))
              and b.evaluate("document.getElementById('save-button').disabled"))
        check("saha seçicide", text(b, "#site-select option:checked") == "Kuzey parsel", text(b, "#site-select option:checked"))
        check("Kaydet düğmesi Kaydedildi diyor", text(b, "#save-button") == "Kaydedildi"
              and b.evaluate("document.getElementById('save-button').disabled")
              and b.evaluate(visible("#site-saved")), text(b, "#save-button"))
        check("Kaydedildi durum satırında tekrarlanmıyor",
              b.evaluate("document.getElementById('save-status').classList.contains('quiet')"))
    except CdpError as exc:
        check("proje ve saha kaydedildi", False, str(exc) + " " + text(b, "#save-status"))
    try:
        # Straight after Kaydet (no reopening): the score moves to POST /api/sites/{id}/suitability and is recorded.
        b.wait_for(SUIT_READY + " && !document.getElementById('suit-record').hidden", 60)
        check("kaydedince puan hemen sahanın kaydına eklendi", "sahanın kaydına eklendi" in text(b, "#suit-record")
              and b.evaluate("document.getElementById('suit-card').dataset.mode") == "polygon", text(b, "#suit-record"))
    except CdpError:
        check("kaydedince puan hemen sahanın kaydına eklendi", False,
              f"kip {b.evaluate('document.getElementById(\'suit-card\').dataset.mode')}, kayıt notu gizli")
    if tag == "desktop":
        top, bottom = b.evaluate("[document.querySelector('#terrain-card').getBoundingClientRect().top, "
                                 "document.querySelector('.panel').getBoundingClientRect().bottom]")
        check("sonuçlar kaydırmadan görünüyor (saha)", top < bottom - 120, f"kart {top:.0f}, panel sonu {bottom:.0f}")
    time.sleep(0.5)
    b.screenshot(screens / f"polygon_saved_{tag}.png")
    # The tab bar sticks to the top of the panel when the panel is scrolled.
    b.run("document.querySelector('.panel').scrollTop = 900")
    time.sleep(0.3)
    gap = b.evaluate("document.getElementById('tabs').getBoundingClientRect().top - "
                     "document.querySelector('.panel').getBoundingClientRect().top")
    check("kaydırınca sekme çubuğu panelin üstünde", b.evaluate("document.querySelector('.panel').scrollTop") > 0
          and abs(gap) <= 1.5 and bg(b, "#tabs") not in ("rgba(0, 0, 0, 0)", "transparent"), f"fark {gap}")
    b.screenshot(screens / f"panel_sticky_{tag}.png")
    b.run("document.querySelector('.panel').scrollTop = 0")

    # 3b. "+ Yeni proje" in the selector: with an unsaved change it asks; cancelling keeps the project.
    saved_id = b.evaluate("document.getElementById('project-select').value")
    b.run("(() => { const s = document.getElementById('site-name'); s.value = 'Kuzey parsel X'; "
          "s.dispatchEvent(new Event('input', {bubbles: true})); })()")
    check("değişiklikte Kaydet yeniden etkin", text(b, "#save-button") == "Kaydet"
          and b.evaluate("!document.getElementById('save-button').disabled"), text(b, "#save-button"))
    choose_new = ("(() => { const s = document.getElementById('project-select'); s.value = 'new'; "
                  "s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    b.dialogs.clear()
    b.dialog_answer = False
    b.run(choose_new)
    time.sleep(0.5)
    b.dialog_answer = True
    check("Yeni proje seçeneği soru soruyor, vazgeçince proje kalıyor",
          len(b.dialogs) == 1 and b.dialogs[0].startswith("confirm")
          and b.evaluate("document.getElementById('project-select').value") == saved_id
          and b.evaluate("document.getElementById('site-name').value") == "Kuzey parsel X"
          and b.evaluate("document.getElementById('project-name').value") == "Duman testi", "; ".join(b.dialogs))
    b.dialogs.clear()
    b.run("(() => { const s = document.getElementById('site-name'); s.value = 'Kuzey parsel'; "
          "s.dispatchEvent(new Event('input', {bubbles: true})); })()")
    b.run(choose_new)
    try:
        b.wait_for("document.getElementById('project-select').value === '' && "
                   "document.getElementById('site-section').hidden", 5)
        check("Yeni proje seçeneği temiz proje açıyor", not b.dialogs
              and b.evaluate("document.getElementById('project-name').value") == "Yeni proje"
              and text(b, "#project-select option:checked").startswith("Yeni proje")
              and text(b, "#save-button") == "Kaydet", "; ".join(b.dialogs))
    except CdpError as exc:
        check("Yeni proje seçeneği temiz proje açıyor", False, str(exc))
    b.run(f"(() => {{ const s = document.getElementById('project-select'); s.value = {saved_id!r}; "
          "s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    try:
        b.wait_for(SITE_READY + " && document.getElementById('site-name').value === 'Kuzey parsel'", 20)
        check("kayıtlı proje yeniden açıldı", text(b, "#save-button") == "Kaydedildi", text(b, "#save-button"))
    except CdpError as exc:
        check("kayıtlı proje yeniden açıldı", False, str(exc))
    try:
        # A saved, unchanged site goes to POST /api/sites/{id}/suitability, which records the result.
        b.wait_for(SUIT_READY + " && !document.getElementById('suit-record').hidden", CARD_TIMEOUT_S)
        check("kayıtlı sahada puan kayda eklendi", "sahanın kaydına eklendi" in text(b, "#suit-record")
              and b.evaluate("document.getElementById('suit-card').dataset.mode") == "polygon", text(b, "#suit-record"))
    except CdpError:
        check("kayıtlı sahada puan kayda eklendi", False, text(b, "#suit-status") or "zaman aşımı")

    # 4. Pasted [lon, lat]: V1's text and the swap offer; accepting it gives a valid site in Ankara.
    paste(ANKARA_SWAPPED)
    try:
        b.wait_for(visible("#site-swap"), 20)
        check("ters yapıştırmada yer değiştirme önerisi", "dışında" in text(b, "#site-status"), text(b, "#site-status"))
        b.run("document.getElementById('site-swap-button').click()")
        b.wait_for(SITE_READY, 30)
        check("öneri kabul edildi, saha geçerli", not b.evaluate(visible("#site-swap")), text(b, "#site-area"))
        b.wait_for("document.getElementById('place-name').textContent.includes('Ankara')", 30)
        check("kartlar Ankara'daki konum noktasında", True, text(b, "#place-name"))
    except CdpError as exc:
        check("ters yapıştırmada yer değiştirme önerisi", False, str(exc) + " " + text(b, "#site-status"))

    # 4b. A site with a hole (GeoJSON): Terra Draw does not take holes, so it is shown in a fixed layer and
    #     "Düzenle" stays off; its location point is inside the polygon, not in the hole.
    paste(json.dumps(HOLED_SITE))
    try:
        b.wait_for(SITE_READY + " && document.getElementById('site-vertices').textContent.includes('delik')", 30)
        settle(b)
        shown = b.evaluate("import('/dom.js').then(m => m.state.map.getSource('site-static').serialize().data.features.length)")
        check("delikli saha haritada (düzenlenemez)", shown == 1 and b.evaluate("document.getElementById('tool-edit').disabled"),
              text(b, "#site-status"))
        check("delikli sahada konum noktası poligonun içinde", "poligonun içindeki" in text(b, "#site-location"),
              text(b, "#site-location"))
    except CdpError as exc:
        check("delikli saha haritada (düzenlenemez)", False, str(exc))

    # 5. Draw on the map (the unsaved site is discarded after a question), then drag a corner.
    settle(b)
    b.dialogs.clear()
    b.run("document.getElementById('tool-draw').click()")
    check("kaydedilmemiş saha için soru", any(d.startswith("confirm") for d in b.dialogs), "; ".join(b.dialogs))
    b.dialogs.clear()
    time.sleep(1.0)
    # Draw in the free part of the map: below the tool bars, above the hint at the bottom.
    left, top, width, height, bars_bottom, hint_top = b.evaluate(
        "(() => { const m = document.getElementById('map').getBoundingClientRect(); "
        "const bars = document.querySelector('.map-bars').getBoundingClientRect(); "
        "const hint = document.getElementById('draw-hint').getBoundingClientRect(); "
        "return [m.left, m.top, m.width, m.height, bars.bottom, hint.height ? hint.top : m.bottom - 30]; })()")
    free_top, free_bottom = bars_bottom + 10, hint_top - 10
    cx, cy = left + width / 2, (free_top + free_bottom) / 2
    half = min(width * 0.3, (free_bottom - free_top) * 0.4)
    corners = [(cx - half, cy - half), (cx + half, cy - half), (cx + half, cy + half), (cx - half, cy + half)]
    coords_before = text(b, "#coords-value")
    for x, y in corners:
        b.click_at(x, y)
        time.sleep(0.25)
    b.click_at(*corners[0])
    try:
        b.wait_for(SITE_READY, 30)
        check("çizilen saha doğrulandı", True, text(b, "#site-area"))
        check("çizimden sonra düzenle kipi", b.evaluate(
            "document.getElementById('tool-edit').getAttribute('aria-pressed') === 'true'"))
        check("düzenle kipi dolgu rengiyle", bg(b, "#tool-edit") == ACCENT_RGB and bg(b, "#tool-point") != ACCENT_RGB,
              f"{bg(b, '#tool-edit')} / {bg(b, '#tool-point')}")
        check("çizilen sahada yer değiştirme önerisi yok", not b.evaluate(visible("#site-swap")))
        check("çizim tıklamaları nokta seçmedi", text(b, "#coords-value") != "" and coords_before != "")
    except CdpError as exc:
        check("çizilen saha doğrulandı", False, str(exc) + " " + text(b, "#site-status"))
        b.screenshot(screens / f"polygon_draw_failed_{tag}.png")
        return
    area_before = text(b, "#site-area")
    settle(b)
    x, y = corners[2]
    b.drag(x, y, x + half * 0.5, y + half * 0.4)
    try:
        b.wait_for(f"document.getElementById('site-area').textContent !== {area_before!r} && ({SITE_READY})", 20)
        check("köşe sürüklenince alan yeniden hesaplandı", True, f"{area_before} → {text(b, '#site-area')}")
    except CdpError as exc:
        check("köşe sürüklenince alan yeniden hesaplandı", False, str(exc))
    b.screenshot(screens / f"polygon_drawn_{tag}.png")

    # 6. Delete the unsaved drawing (a question), then open the saved site again from the site list.
    b.dialogs.clear()
    b.run("document.getElementById('tool-delete').click()")
    check("çizimi silme sorusu", any(d.startswith("confirm") for d in b.dialogs), "; ".join(b.dialogs))
    check("çizim silindi", b.wait_for("document.getElementById('site-section').hidden", 5))
    b.dialogs.clear()
    b.run("(() => { const s = document.getElementById('site-select'); "
          "s.value = [...s.options].find(o => o.textContent === 'Kuzey parsel').value; "
          "s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    try:
        b.wait_for(SITE_READY + " && document.getElementById('site-name').value === 'Kuzey parsel'", 20)
        check("kayıtlı saha açıldı", "120.099" in text(b, "#site-area"), text(b, "#site-area"))
        check("açılan sahada değişiklik yok", not b.evaluate(visible("#site-unsaved")))
    except CdpError as exc:
        check("kayıtlı saha açıldı", False, str(exc))

    # 7. Unsaved change, then a reload: the browser asks first.
    b.run("(() => { const s = document.getElementById('site-name'); s.value = 'Kuzey parsel 2'; "
          "s.dispatchEvent(new Event('input', {bubbles: true})); })()")
    check("ad değişince kaydedilmedi", b.evaluate(visible("#site-unsaved")))
    b.dialogs.clear()
    b.click_at(left + 5, top + 5)  # a user gesture on the page (browsers ask only after one)
    try:
        b.send("Page.reload", {})
        b.wait_for("document.readyState === 'complete' && !!document.querySelector('#map canvas')", 30)
    except CdpError:
        pass
    check("sayfa yenilenirken tarayıcı uyarısı", any(d.startswith("beforeunload") for d in b.dialogs),
          "; ".join(b.dialogs) or "uyarı çıkmadı")
    b.dialogs.clear()

    # 8. Delete the saved site (a question, then gone from the project).
    b.wait_for("!document.getElementById('tool-draw').disabled", 30)
    check("yenilemeden sonra yeni proje", text(b, "#project-select option:checked").startswith("Yeni proje"))
    b.run("(() => { const s = document.getElementById('project-select'); "
          "s.value = [...s.options].find(o => o.textContent.startsWith('Duman testi')).value; "
          "s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    try:
        b.wait_for(SITE_READY, 20)
        check("kayıtlı proje açıldı, ad kaydedilmemiş hâliyle değil", text(b, "#site-select option:checked") == "Kuzey parsel")
        b.run("document.getElementById('tool-delete').click()")
        b.wait_for("document.getElementById('save-status').textContent === 'Saha silindi.'", 20)
        check("kayıtlı saha silindi", "Duman testi (0 saha)" in b.evaluate(
            "[...document.getElementById('project-select').options].map(o => o.textContent).join('|')"))
        check("silme sorusu soruldu", any("geri alınamaz" in d for d in b.dialogs), "; ".join(b.dialogs))
    except CdpError as exc:
        check("kayıtlı saha silindi", False, str(exc))
    b.dialogs.clear()
    b.screenshot(screens / f"polygon_end_{tag}.png")


# Inputs for the paste parser; the expected answer comes from V1's own parser (backend.geocode).
PARSER_CASES = ["39.92, 32.85", "39.92 32.85", "39,92 32,85", "39,92; 32,85", "39.92;32.85", "39,92,32,85",
                "37,38", "37, 38", "\u221239.5 32", "+39.92 , 32.85", "39.92", "39.92 32.85 10", "a b", " 36.95 ,38.95 "]
DELAY_FETCH = ("(() => { const orig = window.fetch; window.__delays = []; window.__calls = []; "
               "window.fetch = (url, opts) => { const m = (opts && opts.method) || 'GET'; window.__calls.push(m + ' ' + url); "
               "const d = window.__delays.find(([mm, re, ms]) => mm === m && new RegExp(re).test(String(url))); "
               "return d ? new Promise(r => setTimeout(r, d[2])).then(() => orig(url, opts)) : orig(url, opts); }; })()")


def api(base: str, method: str, path: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request) as response:
        raw = response.read()
        return json.loads(raw) if raw else {}


def flow_races(b: Browser, url: str, check: Check, screens: Path, tag: str) -> None:
    """Regression tests from the independent review (V2-4b): slow answers and failed saves."""
    print(f"yarış ve hata akışı ({tag})", flush=True)
    if not open_page(b, url, check):
        return
    b.wait_for("!document.getElementById('tool-draw').disabled", 30)
    sys.path.insert(0, str(ROOT))
    from backend.geocode import parse_coordinates  # noqa: E402

    # Paste parser = V1's coordinate parser, input by input.
    js = b.evaluate("import('/sites.js').then(m => JSON.stringify(%s.map(l => m.parseLine(l))))" % json.dumps(PARSER_CASES))
    ours = json.loads(js)
    v1 = [list(parse_coordinates(c)) if parse_coordinates(c) else None for c in PARSER_CASES]
    diff = [f"{c!r}: {o} / V1 {e}" for c, o, e in zip(PARSER_CASES, ours, v1) if o != e]
    check("yapıştırma satırları V1 ayrıştırıcısıyla aynı", not diff, "; ".join(diff))

    b.run(DELAY_FETCH)
    b.dialogs.clear()
    name = f"Yarış {tag}"  # the sizes share one database

    def paste(lines: str) -> None:
        b.run("(() => { document.getElementById('paste').open = true; "
              f"document.getElementById('paste-input').value = {lines!r}; "
              "document.getElementById('paste-button').click(); })()")

    def options() -> list[str]:
        return b.evaluate("[...document.getElementById('project-select').options].map(o => o.textContent)")

    # 1. The site is refused after the project was created: no empty project is left, the list is intact.
    before = len(api(url, "GET", "api/projects")["projects"])
    paste(HARRAN_SITE)
    b.wait_for(SITE_READY, 30)
    b.run("(() => { const s = document.getElementById('site-name'); s.value = 'A\\tB'; "
          "s.dispatchEvent(new Event('input', {bubbles: true})); "
          f"const p = document.getElementById('project-name'); p.value = {name!r}; "
          "p.dispatchEvent(new Event('input', {bubbles: true})); document.getElementById('save-button').click(); })()")
    b.wait_for("document.getElementById('save-status').classList.contains('error') && !document.getElementById('save-button').disabled", 20)
    after = api(url, "GET", "api/projects")["projects"]
    check("reddedilen sahada boş proje kalmıyor", len(after) == before and not any(p["name"] == name for p in after),
          text(b, "#save-status"))
    check("proje seçici dolu kalıyor", len(options()) >= 1 and text(b, "#project-select option:checked") != "", ", ".join(options()))
    check("çalışma ekranda kalıyor", b.evaluate(visible("#site-unsaved")))

    # 2. Typing the project name while a slow save is on its way is kept (and still unsaved).
    b.run("(() => { const s = document.getElementById('site-name'); s.value = 'Yarış sahası'; "
          "s.dispatchEvent(new Event('input', {bubbles: true})); })()")
    b.run("window.__delays.push(['POST', '/api/projects$', 1500])")
    b.run("document.getElementById('save-button').click()")
    time.sleep(0.3)
    disabled = b.evaluate("document.getElementById('project-name').disabled")
    check("kayıt sürerken Kaydediliyor…", text(b, "#save-button") == "Kaydediliyor…"
          and b.evaluate("document.getElementById('save-button').disabled"), text(b, "#save-button"))
    b.run(f"(() => {{ const p = document.getElementById('project-name'); p.value = {name + ' 2'!r}; "
          "p.dispatchEvent(new Event('input', {bubbles: true})); })()")  # a script can still type into it
    b.wait_for("document.getElementById('save-status').textContent === 'Kaydedildi.'", 20)
    dirty = b.evaluate("import('/sites.js').then(m => m.isDirty())")
    check("kayıt sürerken ad alanı kapalı", disabled)
    check("kayıt sürerken yazılan ad korunuyor", b.evaluate("document.getElementById('project-name').value") == name + " 2" and dirty,
          f"dirty={dirty}")
    b.run("window.__delays.length = 0")
    b.run(f"(() => {{ const p = document.getElementById('project-name'); p.value = {name!r}; "
          "p.dispatchEvent(new Event('input', {bubbles: true})); })()")

    # 3. A slow answer to an earlier project choice does not overwrite a later one.
    slow = api(url, "POST", "api/projects", {"name": f"Yavaş A {tag}"})
    fast = api(url, "POST", "api/projects", {"name": f"Hızlı B {tag}"})
    b.evaluate("import('/sites.js').then(m => m.loadProjectList())")
    b.run(f"window.__delays.push(['GET', '/api/projects/{slow['id']}$', 2000])")
    for pid in (slow["id"], fast["id"]):
        b.run(f"(() => {{ const s = document.getElementById('project-select'); s.value = '{pid}'; "
              "s.dispatchEvent(new Event('change')); })()")
        time.sleep(0.2)
    time.sleep(2.8)
    check("geç gelen proje yanıtı yok sayılıyor", b.evaluate("document.getElementById('project-name').value") == f"Hızlı B {tag}"
          and b.evaluate("document.getElementById('project-select').value") == str(fast["id"]),
          b.evaluate("document.getElementById('project-name').value"))

    # 4. While a project loads, the paste and drawing tools wait.
    b.run("window.__delays.length = 0")
    b.run(f"window.__delays.push(['GET', '/api/projects/{slow['id']}$', 2000])")
    b.run(f"(() => {{ const s = document.getElementById('project-select'); s.value = '{slow['id']}'; "
          "s.dispatchEvent(new Event('change')); })()")
    time.sleep(0.2)
    waiting = b.evaluate("document.getElementById('paste-button').disabled && document.getElementById('tool-draw').disabled")
    paste(HARRAN_SITE)
    time.sleep(2.5)
    check("proje yüklenirken araçlar bekliyor", waiting and b.evaluate("document.getElementById('site-section').hidden")
          and b.evaluate("document.getElementById('project-name').value") == f"Yavaş A {tag}")
    check("araçlar yüklemeden sonra geri geliyor", b.evaluate("!document.getElementById('paste-button').disabled && "
                                                             "!document.getElementById('tool-draw').disabled"))

    # 6. An edit of one site, then a switch to another within 300 ms: the other is not validated.
    b.run("window.__delays.length = 0")
    two = api(url, "POST", "api/projects", {"name": f"İki saha {tag}"})
    lat, lon = 36.95, 38.95
    square = lambda d: {"type": "Polygon", "coordinates": [[[lon, lat], [lon + d, lat], [lon + d, lat + d], [lon, lat + d], [lon, lat]]]}
    site_a = api(url, "POST", f"api/projects/{two['id']}/sites", {"name": "A", "geometry": square(0.004)})
    site_b = api(url, "POST", f"api/projects/{two['id']}/sites", {"name": "B", "geometry": square(0.006)})
    b.evaluate("import('/sites.js').then(m => m.loadProjectList())")
    b.run(f"(() => {{ const s = document.getElementById('project-select'); s.value = '{two['id']}'; "
          "s.dispatchEvent(new Event('change')); })()")
    b.wait_for(SITE_READY + " && document.getElementById('site-name').value === 'A'", 20)
    b.run("window.__calls.length = 0")
    b.run("window.confirm = () => true")  # leaving the edited site A
    b.evaluate("import('/sites.js').then(m => m.onEdited(%s))" % json.dumps(square(0.005)))
    b.run(f"(() => {{ const s = document.getElementById('site-select'); s.value = '{site_b['id']}'; "
          "s.dispatchEvent(new Event('change')); })()")
    time.sleep(1.2)
    validated = b.evaluate("window.__calls.filter(c => c.includes('/api/geometry/validate')).length")
    check("saha değişince bekleyen doğrulama iptal", validated == 0 and text(b, "#site-area").endswith(
        " · " + f"{site_b['area_m2']:,.0f}".replace(",", ".") + " m²"), f"doğrulama {validated}, alan {text(b, '#site-area')}")
    del site_a
    b.dialogs.clear()


def flow_project_delete(b: Browser, url: str, check: Check, screens: Path, tag: str) -> None:
    """Parça 5, ön iş 2: deleting the open project (a question; cancelling keeps it) gives a clean new project."""
    print(f"proje silme akışı ({tag})", flush=True)
    if not open_page(b, url, check):
        return
    b.wait_for("!document.getElementById('tool-draw').disabled", 30)
    check("kaydedilmemiş projede Projeyi sil kapalı", b.evaluate("document.getElementById('delete-project').disabled"))
    name = f"Silinecek {tag}"  # the sizes share one database
    keep = api(url, "POST", "api/projects", {"name": f"Kalacak {tag}"})

    # 1. Save a project with a site through the page, add a second site, reload and open the project.
    b.run("(() => { document.getElementById('paste').open = true; "
          f"document.getElementById('paste-input').value = {HARRAN_SITE!r}; "
          "document.getElementById('paste-button').click(); })()")
    try:
        b.wait_for(SITE_READY, 30)
        b.run("(() => { const p = document.getElementById('project-name'); "
              f"p.value = {name!r}; p.dispatchEvent(new Event('input', {{bubbles: true}})); "
              "document.getElementById('save-button').click(); })()")
        b.wait_for("document.getElementById('save-status').textContent === 'Kaydedildi.'", 20)
    except CdpError as exc:
        check("silinecek proje kaydedildi", False, str(exc) + " " + text(b, "#save-status"))
        return
    pid = b.evaluate("document.getElementById('project-select').value")
    lat, lon = 36.955, 38.955
    api(url, "POST", f"api/projects/{pid}/sites", {"name": "İkinci", "geometry": {"type": "Polygon", "coordinates": [
        [[lon, lat], [lon + 0.004, lat], [lon + 0.004, lat + 0.004], [lon, lat + 0.004], [lon, lat]]]}})
    b.navigate(url)
    b.wait_for("!document.getElementById('tool-draw').disabled && "
               f"document.getElementById('project-select').querySelector('option[value=\"{pid}\"]') !== null", 30)
    # The other (saved) project first, so the button is on before the slow switch to ours.
    b.run(f"(() => {{ const s = document.getElementById('project-select'); s.value = '{keep['id']}'; "
          "s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    b.wait_for(f"document.getElementById('project-name').value === {keep['name']!r} && "
               "!document.getElementById('delete-project').disabled", 20)
    b.run(DELAY_FETCH)
    b.run(f"window.__delays.push(['GET', '/api/projects/{pid}$', 1500])")
    b.run(f"(() => {{ const s = document.getElementById('project-select'); s.value = '{pid}'; "
          "s.dispatchEvent(new Event('change', {bubbles: true})); })()")
    time.sleep(0.3)
    check("proje yüklenirken Projeyi sil kapalı", b.evaluate("document.getElementById('delete-project').disabled"))
    try:
        # The site's location point is selected: "Seçilen nokta" has it but stays hidden (the summary shows it).
        b.wait_for(SITE_READY + " && !document.getElementById('coords').hidden && "
                   "document.getElementById('location').classList.contains('on-site') && " + visible("#site-location"), 30)
        settle(b)
    except CdpError as exc:
        check("silinecek proje açıldı", False, str(exc))
        return
    others = "import('/dom.js').then(m => m.state.map.getSource('project-sites').serialize().data.features.length)"
    check("silinecek proje açıldı", b.evaluate("!document.getElementById('delete-project').disabled")
          and b.evaluate(others) == 1, f"diğer sahalar {b.evaluate(others)}")

    # 2. Cancelling the question keeps the project.
    b.dialogs.clear()
    b.dialog_answer = False
    b.run("document.getElementById('delete-project').click()")
    time.sleep(1.0)
    b.dialog_answer = True
    asked = "; ".join(b.dialogs)
    check("silme sorusu (değişiklik yokken)", len(b.dialogs) == 1 and name in asked and "geri alınamaz" in asked
          and "Kaydedilmemiş" not in asked, asked)
    listed = [p["name"] for p in api(url, "GET", "api/projects")["projects"]]
    check("vazgeçince proje kalıyor", name in listed and b.evaluate("document.getElementById('project-select').value") == pid
          and b.evaluate(visible("#site-figures")), ", ".join(listed))
    b.dialogs.clear()

    # 2a. While a save is on its way the button is off.
    b.run("(() => { const s = document.getElementById('site-name'); s.value = 'Ana saha'; "
          "s.dispatchEvent(new Event('input', {bubbles: true})); })()")
    b.run("window.__delays.push(['PATCH', '/api/sites/\\d+$', 1500])")
    b.run("document.getElementById('save-button').click()")
    time.sleep(0.3)
    check("kayıt sürerken Projeyi sil kapalı", b.evaluate("document.getElementById('delete-project').disabled"))
    b.wait_for("document.getElementById('save-status').textContent === 'Kaydedildi.' && "
               "!document.getElementById('delete-project').disabled", 20)
    b.run("window.__delays.length = 0")

    # 2b. The server refuses: its message is shown and the project stays open.
    b.run("(() => { const orig = window.fetch; window.fetch = (u, o) => (o && o.method === 'DELETE') "
          "? Promise.resolve(new Response(JSON.stringify({error_code: 'store_unavailable', "
          "message: 'Proje kaydı şu an kullanılamıyor.'}), {status: 503, headers: {'Content-Type': 'application/json'}})) "
          ": orig(u, o); window.__restoreFetch = () => { window.fetch = orig; }; })()")
    b.run("document.getElementById('delete-project').click()")
    try:
        b.wait_for("document.getElementById('save-status').classList.contains('error')", 10)
        check("silme hatası gösteriliyor, proje açık kalıyor", text(b, "#save-status") == "Proje kaydı şu an kullanılamıyor."
              and b.evaluate("document.getElementById('project-select').value") == pid
              and b.evaluate("!document.getElementById('delete-project').disabled"), text(b, "#save-status"))
    except CdpError as exc:
        check("silme hatası gösteriliyor, proje açık kalıyor", False, str(exc))
    b.run("window.__restoreFetch()")
    b.dialogs.clear()

    # 3. An unsaved change: the question says so; accepting deletes the project and leaves a clean new project.
    b.run("(() => { const s = document.getElementById('site-name'); s.value = 'Değişti'; "
          "s.dispatchEvent(new Event('input', {bubbles: true})); })()")
    b.run("document.getElementById('delete-project').click()")
    try:
        b.wait_for("document.getElementById('save-status').textContent === 'Proje silindi.'", 20)
    except CdpError as exc:
        check("proje silindi", False, str(exc) + " " + text(b, "#save-status"))
        return
    asked = "; ".join(b.dialogs)
    check("silme sorusu kaydedilmemiş değişikliği söylüyor", "Kaydedilmemiş değişiklikler" in asked, asked)
    b.dialogs.clear()
    clean = b.evaluate(
        "Promise.all([import('/dom.js'), import('/draw.js'), import('/sites.js')]).then(([d, dr, s]) => ({"
        "select: document.getElementById('project-select').value, "
        "selectText: (document.querySelector('#project-select option:checked') || {}).textContent || '', "
        "name: document.getElementById('project-name').value, "
        "siteHidden: document.getElementById('site-section').hidden, "
        "unsaved: !document.getElementById('site-unsaved').hidden && !document.getElementById('site-section').hidden, "
        "siteSelectDisabled: document.getElementById('site-select').disabled, "
        "siteOptions: document.getElementById('site-select').options.length, "
        "others: d.state.map.getSource('project-sites').serialize().data.features.length, "
        "fixed: d.state.map.getSource('site-static').serialize().data.features.length, "
        "drawn: dr.hasFeature(), "
        "marker: document.querySelector('#map .maplibregl-marker') !== null, "
        "confirmed: d.state.confirmed, "
        "tabs: document.getElementById('tabs').hidden, "
        "coords: document.getElementById('coords').hidden, "
        "hint: !document.getElementById('hint').hidden, "
        "dirty: s.isDirty(), "
        "deleteDisabled: document.getElementById('delete-project').disabled, "
        "saveDisabled: document.getElementById('save-button').disabled, "
        "saveText: document.getElementById('save-button').textContent.trim() }))")
    check("seçici Yeni proje", clean["select"] == "" and clean["selectText"].startswith("Yeni proje"), clean["selectText"])
    check("proje adı Yeni proje", clean["name"] == "Yeni proje", clean["name"])
    check("haritada saha yok", clean["siteHidden"] and not clean["drawn"] and clean["others"] == 0 and clean["fixed"] == 0,
          f"diğer {clean['others']}, sabit {clean['fixed']}, çizim {clean['drawn']}")
    check("saha seçici boş ve kapalı", clean["siteSelectDisabled"] and clean["siteOptions"] == 1)
    check("nokta ve kartlar temiz", not clean["marker"] and clean["confirmed"] is None and clean["tabs"]
          and clean["coords"] and clean["hint"])
    check("kaydedilmedi işareti ve sayfa uyarısı yok", not clean["unsaved"] and not clean["dirty"] and clean["saveDisabled"])
    check("temiz projede Kaydet yazıyor", clean["saveText"] == "Kaydet", clean["saveText"])
    check("Projeyi sil yeniden kapalı", clean["deleteDisabled"])
    options = b.evaluate("[...document.getElementById('project-select').options].map(o => o.textContent)")
    check("listede silinen proje yok", not any(o.startswith(name) for o in options)
          and any(o.startswith(f"Kalacak {tag}") for o in options), ", ".join(options))
    listed = [p["name"] for p in api(url, "GET", "api/projects")["projects"]]
    check("sunucuda silinen proje yok, diğeri duruyor", name not in listed and keep["name"] in listed, ", ".join(listed))
    b.screenshot(screens / f"project_deleted_{tag}.png")


ANKARA_POINT = (39.92, 32.85)  # sloped and not the best energy: the components differ, so weights change the score
HARRAN_POINT = (36.95, 38.95)
SUIT_CALLS = "window.__calls.filter(c => c.startsWith('POST') && c.includes('/api/suitability')).length"


def flow_suitability(b: Browser, url: str, check: Check, screens: Path, tag: str) -> None:
    """V2-5: weights, a missing total score and a slow answer for an earlier point."""
    print(f"uygunluk puanı akışı ({tag})", flush=True)
    if not open_page(b, url, check):
        return
    b.run(DELAY_FETCH)

    def submit(lat: float, lon: float) -> None:
        b.run("(() => { const i = document.getElementById('search-input'); "
              f"i.value = '{lat}, {lon}'; document.getElementById('search-form').requestSubmit(); }})()")

    def set_weights(slope: str, aspect: str, energy: str) -> None:
        b.run("(() => { for (const [k, v] of Object.entries(%s)) { const i = document.getElementById('suit-w-' + k); "
              "i.value = v; i.dispatchEvent(new Event('input', {bubbles: true})); } })()"
              % json.dumps({"slope": slope, "aspect": aspect, "energy": energy}))

    lat, lon = ANKARA_POINT
    default = api(url, "POST", "api/suitability", {"lat": lat, "lon": lon})
    submit(lat, lon)
    try:
        b.wait_for(SUIT_READY + " && document.getElementById('suit-card').dataset.mode === 'point'", CARD_TIMEOUT_S)
    except CdpError:
        check("uygunluk kartı doldu (Ankara)", False, text(b, "#suit-status") or "zaman aşımı")
        return
    check("puan sunucuyla aynı (varsayılan ağırlıklar)", b.evaluate(SUIT_SCORE) == tr1(default["score"]) + " / 100",
          f"{b.evaluate(SUIT_SCORE)} / sunucu {default['score']}")
    inputs = b.evaluate("['slope','aspect','energy'].map(k => Number(document.getElementById('suit-w-' + k).value))")
    check("ağırlık girişleri varsayılan değerlerle", inputs == [default["weights_default"][k] for k in ("slope", "aspect", "energy")]
          and b.evaluate("document.getElementById('suit-w-reset').hidden"), str(inputs))

    # 1. A sum other than 1: a clear error (role=alert), and nothing goes to the server.
    before = b.evaluate(SUIT_CALLS)
    set_weights("0.5", "0.5", "0.5")
    live = text(b, "#suit-w-sum")
    b.run("document.getElementById('suit-w-apply').click()")
    time.sleep(1.0)
    error = text(b, "#suit-w-error")
    check("toplam 1 değilse açık hata", b.evaluate(visible("#suit-w-error")) and "toplamı 1 olmalı" in error and "1,5" in error
          and b.evaluate("document.getElementById('suit-w-error').getAttribute('role')") == "alert", error)
    check("toplam 1 değilse istek gönderilmiyor", b.evaluate(SUIT_CALLS) == before
          and b.evaluate(SUIT_SCORE) == tr1(default["score"]) + " / 100", f"istek {before} → {b.evaluate(SUIT_CALLS)}")
    check("toplam girerken görünüyor", "1,5" in live and "1 olmalı" in live, live)
    suit_shot(b, screens / f"suitability_weights_error_{tag}.png", "suit-weights")
    set_weights("0.5", "", "0.5")
    b.run("document.getElementById('suit-w-apply').click()")
    time.sleep(0.5)
    check("boş ağırlıkta hata, istek yok", "0 ile 1 arasında" in text(b, "#suit-w-error") and b.evaluate(SUIT_CALLS) == before
          and b.evaluate("document.getElementById('suit-w-aspect').getAttribute('aria-invalid')") == "true", text(b, "#suit-w-error"))

    # 2. New weights: one request, a new score (the server's), the weights in the table, a way back.
    weighted = api(url, "POST", "api/suitability", {"lat": lat, "lon": lon, "weights": {"slope": 1, "aspect": 0, "energy": 0}})
    set_weights("1", "0", "0")
    b.run("document.getElementById('suit-w-apply').click()")
    try:
        b.wait_for(f"{SUIT_SCORE} === {tr1(weighted['score']) + ' / 100'!r}", 30)
        weights = b.evaluate("[...document.getElementById('suit-components').rows].map(r => r.cells[3].textContent)")
        check("ağırlık değişince puan değişiyor", weighted["score"] != default["score"] and weights == ["1,00", "0,00", "0,00"]
              and b.evaluate(SUIT_CALLS) == before + 1 and not b.evaluate(visible("#suit-w-error")),
              f"{tr1(default['score'])} → {b.evaluate(SUIT_CALLS)} istek, {b.evaluate(SUIT_SCORE)}, ağırlık {weights}")
        check("yeni ağırlıkla Varsayılan ağırlıklar düğmesi", b.evaluate(visible("#suit-w-reset"))
              and "yeni ağırlıklarla hesaplandı" in text(b, "#suit-w-status"), text(b, "#suit-w-status"))
    except CdpError:
        check("ağırlık değişince puan değişiyor", False, f"{b.evaluate(SUIT_SCORE)} {text(b, '#suit-w-error')}")
    b.run("document.getElementById('suit-w-reset').click()")
    try:
        b.wait_for(f"{SUIT_SCORE} === {tr1(default['score']) + ' / 100'!r} && document.getElementById('suit-w-reset').hidden", 30)
        check("varsayılan ağırlıklara dönülüyor", b.evaluate(
            "['slope','aspect','energy'].map(k => Number(document.getElementById('suit-w-' + k).value)).join()")
            == ",".join(str(default["weights_default"][k]) for k in ("slope", "aspect", "energy")))
    except CdpError:
        check("varsayılan ağırlıklara dönülüyor", False, b.evaluate(SUIT_SCORE))

    # 3. No energy component (here the server's answer is changed in the browser the way the server reports it):
    #    no total score, its reason, slope and aspect still shown, confidence low with its reason.
    b.run("(() => { const orig = window.fetch; window.__restoreFetch = () => { window.fetch = orig; }; "
          "window.fetch = (u, o) => !String(u).includes('/api/suitability') ? orig(u, o) : orig(u, o).then(r => r.json()).then(d => { "
          "d.score = null; d.score_missing_reason = 'Enerji bileşeni hesaplanamadığı için toplam puan verilmedi; ağırlıklar yeniden dağıtılmaz.'; "
          "Object.assign(d.components.energy, {score: null, weighted: null, raw: {kwh_per_kwp: null}}); "
          "d.energy = {available: false, error_code: 'pv_unavailable', message: 'Üretim tahmini şu an hesaplanamıyor.', representative_points: 1}; "
          "d.confidence = Object.assign(d.confidence, {level: 'düşük', level_code: 'low', reasons: [{code: 'energy_missing', level: 'düşük', "
          "message: 'Enerji bileşeni hesaplanamadı: Üretim tahmini şu an hesaplanamıyor.'}]}); "
          "return new Response(JSON.stringify(d), {status: 200, headers: {'Content-Type': 'application/json'}}); }); })()")
    b.run("document.getElementById('suit-w-apply').click()")
    try:
        b.wait_for("!document.getElementById('suit-missing').hidden", 30)
        rows = b.evaluate("[...document.getElementById('suit-components').rows].map(r => r.cells[2].textContent)")
        check("enerji yoksa puan yok, nedeniyle", text(b, "#suit-score") == "Puan yok"
              and "Enerji bileşeni hesaplanamadığı" in text(b, "#suit-missing")
              and rows[0] != "yok" and rows[1] != "yok" and rows[2] == "yok", f"{text(b, '#suit-score')} | {rows}")
        check("enerji yoksa güven düşük, nedeniyle", text(b, "#suit-level") == "Düşük"
              and "Enerji bileşeni hesaplanamadı" in text(b, "#suit-reasons"), text(b, "#suit-reasons"))
        suit_shot(b, screens / f"suitability_no_score_{tag}.png")
    except CdpError:
        check("enerji yoksa puan yok, nedeniyle", False, text(b, "#suit-score"))
    b.run("window.__restoreFetch()")

    # 4. A slow answer for an earlier point is dropped: Harran's answer arrives after Ankara's and is ignored.
    b.run("window.__calls.length = 0")
    b.run("window.__delays.push(['POST', '/api/suitability$', 4000])")
    submit(*HARRAN_POINT)
    try:
        b.wait_for(SUIT_CALLS + " >= 1", 30)
    except CdpError:
        check("geç gelen puan yanıtı yok sayılıyor", False, "Harran isteği gitmedi")
        return
    b.run("window.__delays.length = 0")
    submit(lat, lon)
    try:
        b.wait_for(SUIT_READY + f" && {SUIT_CALLS} >= 2", CARD_TIMEOUT_S)
        time.sleep(4.5)  # Harran's delayed answer has arrived meanwhile
        check("geç gelen puan yanıtı yok sayılıyor", b.evaluate(SUIT_SCORE) == tr1(default["score"]) + " / 100"
              and "Ankara" in text(b, "#place-name")
              and f"{default['terrain']['samples']['pixel_count']} piksel" in b.evaluate("document.getElementById('suit-stats').innerText"),
              f"{b.evaluate(SUIT_SCORE)}, {text(b, '#place-name')}")
    except CdpError:
        check("geç gelen puan yanıtı yok sayılıyor", False, text(b, "#suit-status") or "zaman aşımı")
        return
    suitability_review_checks(b, check, default, lat, lon, set_weights, submit)


def suitability_review_checks(b: Browser, check: Check, default: dict, lat: float, lon: float, set_weights, submit) -> None:
    """V2-5 review fixes: a refused weight set is not kept, the inputs keep the exact weights, a decimal comma
    works in any browser locale, the defaults typed by hand are the defaults."""
    b.run("window.__calls.length = 0")
    # Every suitability request body is recorded; the next one is refused by the "server" (422) once.
    b.run("(() => { const orig = window.fetch; window.__suitBodies = []; window.__refuseNext = true; "
          "window.fetch = (u, o) => { if (!String(u).includes('/suitability')) return orig(u, o); "
          "window.__suitBodies.push((o && o.body) || ''); "
          "if (window.__refuseNext) { window.__refuseNext = false; return Promise.resolve(new Response(JSON.stringify("
          "{error_code: 'invalid_weights', message: 'Ağırlıklar reddedildi (deneme).'}), "
          "{status: 422, headers: {'Content-Type': 'application/json'}})); } return orig(u, o); }; })()")

    # 1. A refused weight set: the old score stays, the error shows; the next selection neither shows the old
    #    error nor sends the refused weights.
    set_weights("1", "0", "0")
    b.run("document.getElementById('suit-w-apply').click()")
    try:
        b.wait_for("!document.getElementById('suit-w-error').hidden", 20)
        check("reddedilen ağırlıkta hata, eski puan kalıyor", "reddedildi" in text(b, "#suit-w-error")
              and b.evaluate(SUIT_SCORE) == tr1(default["score"]) + " / 100", text(b, "#suit-w-error"))
    except CdpError:
        check("reddedilen ağırlıkta hata, eski puan kalıyor", False, text(b, "#suit-w-error"))
    n = b.evaluate("window.__suitBodies.length")
    submit(*HARRAN_POINT)
    try:
        b.wait_for(f"window.__suitBodies.length > {n}", 30)
        body = json.loads(b.evaluate(f"window.__suitBodies[{n}]") or "{}")
        check("reddedilen ağırlık sonraki seçimde gönderilmiyor", "weights" not in body
              and b.evaluate("document.getElementById('suit-w-error').hidden"), json.dumps(body))
        b.wait_for(SUIT_READY + " && document.getElementById('place-name').textContent.includes('Harran')", CARD_TIMEOUT_S)
    except CdpError:
        check("reddedilen ağırlık sonraki seçimde gönderilmiyor", False, text(b, "#suit-status") or "zaman aşımı")
        return
    check("yeni seçimde eski ağırlık hatası yok", b.evaluate("document.getElementById('suit-w-error').hidden"),
          text(b, "#suit-w-error"))

    # 2. Weights with a decimal comma (text inputs, so in any browser locale) and seven decimals: the server's
    #    answer, the inputs keep the exact values, the sum stays valid and the same set can be sent again.
    check("ağırlık girişleri metin kutusu (ondalık virgül her tarayıcı dilinde)", b.evaluate(
        "['slope','aspect','energy'].every(k => document.getElementById('suit-w-' + k).type === 'text')"))
    hlat, hlon = HARRAN_POINT
    thirds = {"slope": 0.3333333, "aspect": 0.3333333, "energy": 0.3333334}
    expected = api(b_url(b), "POST", "api/suitability", {"lat": hlat, "lon": hlon, "weights": thirds})
    n = b.evaluate("window.__suitBodies.length")
    set_weights("0,3333333", "0,3333333", "0,3333334")
    b.run("document.getElementById('suit-w-apply').click()")
    try:
        b.wait_for("document.getElementById('suit-w-status').textContent.includes('hesaplandı')", 30)
        sent = json.loads(b.evaluate(f"window.__suitBodies[{n}]") or "{}")
        values = b.evaluate("['slope','aspect','energy'].map(k => document.getElementById('suit-w-' + k).value)")
        table = b.evaluate("[...document.getElementById('suit-components').rows].map(r => r.cells[3].textContent)")
        check("ondalık virgüllü ağırlık gönderiliyor, puan sunucuyla aynı", sent.get("weights") == thirds
              and b.evaluate(SUIT_SCORE) == tr1(expected["score"]) + " / 100", f"{sent} {b.evaluate(SUIT_SCORE)}")
        check("yanıttan sonra girişler yuvarlanmıyor, toplam geçerli", values == ["0.3333333", "0.3333333", "0.3333334"]
              and not b.evaluate("document.getElementById('suit-w-sum').classList.contains('invalid')")
              and table == ["0,3333333", "0,3333333", "0,3333334"], f"{values} | {text(b, '#suit-w-sum')} | {table}")
        n = b.evaluate("window.__suitBodies.length")
        b.run("document.getElementById('suit-w-apply').click()")
        b.wait_for(f"window.__suitBodies.length > {n} && "
                   "document.getElementById('suit-w-status').textContent.includes('hesaplandı')", 30)
        check("aynı ağırlıklar yeniden gönderilebiliyor", b.evaluate("document.getElementById('suit-w-error').hidden"),
              text(b, "#suit-w-error"))
    except CdpError:
        check("ondalık virgüllü ağırlık gönderiliyor, puan sunucuyla aynı", False,
              f"{text(b, '#suit-w-error')} {text(b, '#suit-w-sum')}")

    # 3. The defaults typed by hand are the defaults: no custom weights sent, no reset button.
    d = default["weights_default"]
    n = b.evaluate("window.__suitBodies.length")
    set_weights(*(str(d[k]).replace(".", ",") for k in ("slope", "aspect", "energy")))
    b.run("document.getElementById('suit-w-apply').click()")
    try:
        b.wait_for(f"window.__suitBodies.length > {n} && "
                   "document.getElementById('suit-w-status').textContent.includes('hesaplandı')", 30)
        sent = json.loads(b.evaluate(f"window.__suitBodies[{n}]") or "{}")
        check("elle girilen varsayılanlar varsayılan sayılıyor", "weights" not in sent
              and b.evaluate("document.getElementById('suit-w-reset').hidden")
              and "varsayılan ağırlıklarla" in text(b, "#suit-w-status"), f"{sent} | {text(b, '#suit-w-status')}")
    except CdpError:
        check("elle girilen varsayılanlar varsayılan sayılıyor", False, text(b, "#suit-w-error"))
    check("ağırlık girişleri hata kutusuna bağlı", b.evaluate(
        "['slope','aspect','energy'].every(k => document.getElementById('suit-w-' + k)"
        ".getAttribute('aria-describedby').split(' ').includes('suit-w-error'))"))


def b_url(b: Browser) -> str:
    """The app's base URL, from the page the browser has open."""
    return b.evaluate("location.origin + '/'")


FLOWS = {"point": flow_point, "polygon": flow_polygon, "races": flow_races, "project_delete": flow_project_delete,
         "suitability": flow_suitability}
# Console lines a flow causes on purpose: an invalid polygon is a 400 from the validation endpoint, and
# Chrome logs every 4xx fetch as "Failed to load resource".
EXPECTED_ERRORS = {
    "polygon": [re.compile(r"status of 400 \(Bad Request\) \S+/api/geometry/validate$")],
    "races": [re.compile(r"status of 400 \(Bad Request\) \S+/api/projects/\d+/sites$")],  # the refused site name
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", help="çalışan bir uygulama (verilmezse geçici veritabanıyla açılır)")
    parser.add_argument("--flows", default=",".join(FLOWS), help=f"virgülle: {','.join(FLOWS)}")
    parser.add_argument("--sizes", default="desktop,phone", help="desktop,phone")
    parser.add_argument("--screens", help="ekran görüntüleri klasörü (varsayılan: geçici klasör)")
    args = parser.parse_args()

    flows = [f.strip() for f in args.flows.split(",") if f.strip()]
    unknown = [f for f in flows if f not in FLOWS]
    if unknown:
        parser.error(f"bilinmeyen akış: {', '.join(unknown)}")
    screens = Path(args.screens or tempfile.mkdtemp(prefix="gridlens-smoke-shots-"))
    screens.mkdir(parents=True, exist_ok=True)
    server = None if args.url else Server()
    url = args.url or server.url
    check = Check()
    started = time.monotonic()
    try:
        for size in [s.strip() for s in args.sizes.split(",") if s.strip()]:
            width, height = PHONE if size == "phone" else DESKTOP
            for flow in flows:
                with Browser(width, height) as b:
                    if size == "phone":
                        b.viewport(width, height, mobile=True)
                    FLOWS[flow](b, url, check, screens, size)
                    allowed = EXPECTED_ERRORS.get(flow, [])
                    errors = [e for e in b.console_errors if not any(p.search(e) for p in allowed)]
                    check(f"konsolda beklenmeyen hata yok ({flow}, {size})", not errors, "; ".join(errors[:5]))
                    check(f"beklenmeyen tarayıcı uyarısı yok ({flow}, {size})", not b.dialogs,
                          "; ".join(b.dialogs))
    finally:
        if server:
            server.stop()
    total = len(check.results)
    print(f"\n{total - check.failed}/{total} kontrol geçti, {time.monotonic() - started:.0f} s. "
          f"Ekran görüntüleri: {screens}")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
