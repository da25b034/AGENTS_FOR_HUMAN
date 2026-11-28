"""Browser acceptance against an isolated real API and built client, without external services."""
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen
from playwright.sync_api import sync_playwright, expect

root=Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as temp:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
    base=f"http://127.0.0.1:{port}"
    server=subprocess.Popen([sys.executable,"-m","uvicorn","backend.main:app","--port",str(port)],
        cwd=root,env={**os.environ,"APP_MODE":"demo","RESCUE_STORE":"sqlite","RESCUE_DB":temp+"/db"},
        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                if urlopen(base+"/health",timeout=1).status==200:break
            except OSError:time.sleep(.05)
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.getenv("CHROMIUM_BIN") or None,args=["--no-sandbox"])
            for width in (320,390,768,1440):
                page=browser.new_page(viewport={"width":width,"height":900})
                errors=[]
                page.on("pageerror",lambda e:errors.append(str(e)))
                page.goto(base);expect(page.locator('#metrics')).to_contain_text('0 confirmed')
                page.get_by_label('Meal quantity, category and pickup window').fill("45 non-vegetarian meals in 60 minutes")
                page.get_by_role('button',name='Submit report').click()
                expect(page.locator('#title')).to_contain_text('ASSIGNED')
                for label,status in [('Accept offer','ACCEPTED'),('Confirm pickup','PICKED_UP'),('Start transit','IN_TRANSIT'),('Confirm receipt','DELIVERED')]:
                    page.get_by_role('button',name=label,exact=True).click();expect(page.locator('#title')).to_contain_text(status)
                expect(page.locator('#metrics')).to_contain_text('45 confirmed')
                page.get_by_text('Guided simulations',exact=True).click()
                for name,status in [('Normal rescue','ASSIGNED'),('Rider failure','ASSIGNED'),('Safety block','SAFETY_BLOCKED'),('Missing details','NEEDS_CLARIFICATION')]:
                    page.get_by_role('button',name=name,exact=True).click();expect(page.locator('#title')).to_contain_text(status)
                    if name=='Safety block':
                        page.get_by_role('button',name='Cancel rescue').click();expect(page.locator('#title')).to_contain_text('CANCELLED')
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'),width
                assert 'Invalid Date' not in page.locator('body').inner_text()
                page.get_by_role('button',name='Return to intake workspace').click()
                expect(page.locator('#metrics')).to_contain_text('45 confirmed')
                assert not errors,errors
                print(f'{width}px: intake, handoff, 4 scenarios, rejection, history, workspace isolation and viewport fit passed',flush=True)
                page.close()
            browser.close()
    finally:
        server.terminate();server.wait(timeout=10)
