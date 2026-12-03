"""Listing-only mode screenshots (landing + carrier load board). Server must be running in BOARD_MODE=listing_only
with SEED_DEMO=1. Usage: .venv/bin/python scripts/screenshots_listing.py [base_url]"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8762"
OUT = Path(__file__).resolve().parent.parent / "screenshots"

with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context(viewport={"width": 1280, "height": 900})
    pg = ctx.new_page()
    pg.goto(BASE + "/")
    pg.wait_for_load_state("networkidle")
    pg.screenshot(path=str(OUT / "27-listing-landing.png"), full_page=True)
    pg.goto(BASE + "/login")
    pg.fill("input[name=email]", "carrier1@hotshot-fake.example.test")
    pg.fill("input[name=password]", "demo1234")
    pg.click("button:has-text('Sign in')")
    pg.wait_for_load_state("networkidle")
    pg.goto(BASE + "/board")
    pg.wait_for_load_state("networkidle")
    pg.screenshot(path=str(OUT / "28-listing-carrier-board.png"), full_page=True)
    b.close()
print("saved", OUT / "27-listing-landing.png", OUT / "28-listing-carrier-board.png")
