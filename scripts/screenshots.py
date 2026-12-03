"""Take screenshots of each main screen with headless Chrome via Playwright.
Usage: .venv/bin/python scripts/screenshots.py [base_url]   (server must be running; read-only GETs only)"""
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8750"
OUT = Path(__file__).resolve().parent.parent / "screenshots"
OUT.mkdir(exist_ok=True)


def login(ctx, email):
    p = ctx.new_page()
    p.goto(BASE + "/login")
    p.fill("input[name=email]", email)
    p.fill("input[name=password]", "demo1234")
    p.click("button:has-text('Sign in')")
    p.wait_for_load_state("networkidle")
    return p


def snap(page, path, name, full=True):
    page.goto(BASE + path)
    page.wait_for_load_state("networkidle")
    f = OUT / name
    page.screenshot(path=str(f), full_page=full)
    print("saved", f)


with sync_playwright() as pw:
    browser = pw.chromium.launch(channel="chrome", headless=True)
    # public
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    pg = ctx.new_page()
    snap(pg, "/", "01-landing.png")
    snap(pg, "/signup", "02-shipper-signup.png", full=False)
    ctx.close()
    # shipper
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    pg = login(ctx, "dispatch@acme-fake.example.test")
    snap(pg, "/shipper", "03-shipper-loads.png")
    snap(pg, "/shipper/loads/new", "04-shipper-new-load.png")
    pg.goto(BASE + "/shipper"); html = pg.content()
    ids = {n: i for i, n in re.findall(r'/shipper/loads/(\d+)">(EL-\d+)', html)}
    # EL-1001 = booked local load; EL-1004 (Denver->Cheyenne) is left OFFERED
    for num, name in [("EL-1004", "05-shipper-quote-offered.png"), ("EL-1001", "06-shipper-load-booked.png")]:
        snap(pg, f"/shipper/loads/{ids[num]}", name)
    # rate con html (as shipper) + pdf downloads for reference
    lid = ids["EL-1001"]
    pg.goto(BASE + f"/shipper/loads/{lid}")
    rc = re.search(r"/shipper/ratecons/(\d+)\.html", pg.content()).group(1)
    snap(pg, f"/shipper/ratecons/{rc}.html", "07-ratecon-html.png")
    pdf = ctx.request.get(BASE + f"/shipper/ratecons/{rc}.pdf")
    (OUT / "08-ratecon.pdf").write_bytes(pdf.body()); print("saved", OUT / "08-ratecon.pdf")
    ctx.close()
    # staff
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    pg = login(ctx, "jeremy@eagle.local")
    snap(pg, "/staff", "09-staff-dashboard.png")
    snap(pg, "/staff/approvals", "10-staff-approvals.png")
    snap(pg, "/staff/loads", "11-staff-loads.png")
    pg.goto(BASE + "/staff/loads"); sl = re.findall(r'/staff/loads/(\d+)">(EL-\d+)', pg.content())
    d = {n: i for i, n in sl}
    snap(pg, f"/staff/loads/{d["EL-1009"]}", "12-staff-load-detail-delivered.png")
    snap(pg, "/staff/dispatch", "13-staff-dispatch-board.png")
    snap(pg, "/staff/fleet", "14-staff-fleet-eld.png")
    snap(pg, "/staff/rates", "15-staff-rate-model.png")
    snap(pg, "/staff/payments", "16-staff-payments.png")
    snap(pg, "/staff/audit", "17-staff-audit-log.png")
    browser.close()
