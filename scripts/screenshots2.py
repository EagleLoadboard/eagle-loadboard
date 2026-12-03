"""Round-2 screenshots (maps, documents, outbox, driver phone view). Read-only GETs; server must be running.
Usage: .venv/bin/python scripts/screenshots2.py [base_url]"""
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8750"
OUT = Path(__file__).resolve().parent.parent / "screenshots"


def login(ctx, email):
    p = ctx.new_page()
    p.goto(BASE + "/login")
    p.fill("input[name=email]", email)
    p.fill("input[name=password]", "demo1234")
    p.click("button:has-text('Sign in')")
    p.wait_for_load_state("networkidle")
    return p


def snap(page, path, name, map_id=None):
    page.goto(BASE + path)
    page.wait_for_load_state("networkidle")
    if map_id:
        try:
            page.wait_for_selector(f"#{map_id}[data-tiles=loaded]", timeout=12000)
        except Exception:
            print("  (tiles did not finish loading for", name, ")")
        page.wait_for_timeout(600)
    page.screenshot(path=str(OUT / name), full_page=True)
    print("saved", OUT / name)


def load_ids(page, prefix):
    page.goto(BASE + prefix)
    return {n: i for i, n in re.findall(r'/(?:staff|shipper)/loads/(\d+)">(EL-\d+)', page.content())}


with sync_playwright() as pw:
    browser = pw.chromium.launch(channel="chrome", headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    pg = login(ctx, "jeremy@eagle.local")
    ids = load_ids(pg, "/staff/loads")
    snap(pg, f"/staff/loads/{ids['EL-1001']}", "18-staff-load-map-dispatched.png", "lmap")
    snap(pg, f"/staff/loads/{ids['EL-1009']}", "19-staff-load-bol-pod-thumbnails.png", "lmap")
    snap(pg, "/staff/dispatch", "20-staff-dispatch-board-map.png", "dmap")
    snap(pg, "/staff/outbox", "21-staff-outbox.png")
    ctx.close()
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    pg = login(ctx, "orders@notreal-ranch.example.test")
    ids = load_ids(pg, "/shipper")
    snap(pg, f"/shipper/loads/{ids['EL-1009']}", "22-shipper-load-docs-map.png", "lmap")
    ctx.close()
    # phone: iPhone-ish 390x844
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True)
    pg = login(ctx, "driver1@eagle.local")
    snap(pg, "/driver", "23-driver-mobile-390x844-full.png", "dmap")
    pg.goto(BASE + "/driver"); pg.wait_for_selector("#dmap[data-tiles=loaded]", timeout=12000); pg.wait_for_timeout(600)
    pg.screenshot(path=str(OUT / "24-driver-mobile-390x844-viewport.png"))
    print("saved", OUT / "24-driver-mobile-390x844-viewport.png")
    browser.close()
