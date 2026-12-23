"""Optional developer check with Playwright, Chromium and a local Streamlit process."""

import sys, json, csv, os
from pathlib import Path
from playwright.sync_api import sync_playwright

with sync_playwright() as tool:
    b = tool.chromium.launch(executable_path=os.getenv("CHROMIUM", "/usr/bin/chromium"))
    page = b.new_page(viewport={"width": 1440, "height": 920})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    for u in [Path("Jawad_SDN_Dashboard.html").resolve().as_uri(), *sys.argv[1:]]:
        page.goto(u)
        f = page if u.startswith("file") else page.frame_locator("iframe").first
        f.locator("nav button").first.wait_for(timeout=15000)
        print(u, "loaded")
        for i in range(6):
            f.locator("nav button").nth(i).click()
            if u.startswith("file"):
                page.screenshot(path=f"../screen{i}.png", full_page=True)
            if i == 1:
                for key in ["moving_average", "persistence", "random_forest"]:
                    f.locator("#model").select_option(key)
                assert "325 s" in f.locator("#read").inner_text()
            if i == 2:
                assert len(f.locator("tbody").last.locator("tr").all()) == 119
            if i == 3:
                f.locator("#period").select_option(index=1)
                assert f.locator("tbody").first.locator("tr").count() == 6
        for scenario in ["stable", "shifted"]:
            f.locator("#scenario").select_option(scenario)
            for seed in ["1001", "1002", "1003"]:
                f.locator("#seed").select_option(seed)
                for policy in [
                    "ordinary",
                    "drift_only",
                    "point",
                    "interval_only",
                    "reactive",
                    "proposed",
                ]:
                    f.locator("#policy").select_option(policy)
                    assert (
                        f"final_{scenario}_{seed}_{policy}_"
                        in f.locator("#content").inner_text()
                    )
        for i, n in enumerate([0, 120, 6, 36, 3, 3]):
            with page.expect_download(timeout=4000) as dl:
                f.locator(".links button").nth(i).click()
            file = dl.value.path()
            if i:
                assert len(list(csv.DictReader(open(file)))) == n
            else:
                assert len(json.load(open(file))["series"]) == 120
        print("36 selections and 6 downloads passed")
        f.locator("nav button").nth(6).click()
        expected=json.loads(Path("burst_plan.json").read_text())
        for i,s in enumerate(expected["schedules"]):
            f.locator("#seeds button").nth(i).click()
            assert "Peak schedule · seed "+str(s["seed"]) in f.locator("#content").inner_text()
            assert f.locator("tbody tr").count()==len(s["bursts"])
        for i in range(2):
            with page.expect_download(timeout=4000) as dl:
                f.locator("#content article").last.locator("button").nth(i).click()
            file=dl.value.path()
            if i:
                assert json.load(open(file))==expected
            else:
                assert list(csv.DictReader(open(file)))==[{k:str(v) for k,v in r.items()} for r in expected["registry"]]
        print("All schedules and both plan exports verified")
    page.goto(Path("Jawad_SDN_Dashboard.html").resolve().as_uri())
    for width in (360, 768, 1440):
        page.set_viewport_size(dict(width=width, height=840))
        for i in range(7):
            page.locator("nav button").nth(i).click()
            assert page.evaluate(
                "document.documentElement.scrollWidth <= innerWidth"
            ), (width, i)
            assert page.locator("nav button[aria-pressed=true]").count() == 1
            if i == 1:
                page.locator("#scrub").press("Home")
                assert "Forecast unavailable" in page.locator("#read").inner_text()
                page.locator("#scrub").press("End")
                assert "600 s" in page.locator("#read").inner_text()
            if width==1440 and i==6: page.screenshot(path="../plan.png",full_page=True)
            if width == 360 and i == 0:
                page.screenshot(path="../mobile.png", full_page=True)
    print("Responsive layout and keyboard checks passed")
    b.close()
    assert not errors, errors
