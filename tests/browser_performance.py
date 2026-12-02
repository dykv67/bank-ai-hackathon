"""Measure the same mobile Chromium interactions against one or two revisions."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from statistics import median

from playwright.sync_api import expect, sync_playwright

from service_support import ROOT, cleanup_temporary, start_service


METRICS = ("LayoutCount", "RecalcStyleCount", "LayoutDuration", "ScriptDuration", "TaskDuration")


def measure(browser, url, assets=None):
    context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    try:
        page = context.new_page()
        if assets:
            def use_asset(route):
                name = route.request.url.rsplit("/", 1)[-1]
                kind = "text/css" if name.endswith(".css") else "application/javascript"
                route.fulfill(body=assets[name], content_type=kind)

            def use_document(route):
                route.fulfill(response=route.fetch(), body=assets["index.html"])

            page.route(url + "/", use_document)
            for name in ("chat.js", "styles.css"):
                page.route("**/static/" + name, use_asset)

        cdp = context.new_cdp_session(page)
        cdp.send("Performance.enable")
        cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})

        def counters():
            return {item["name"]: item["value"] for item in cdp.send("Performance.getMetrics")["metrics"]}

        reads = []

        def observe(request):
            if "/api/operations?" in request.url:
                reads.append(request.url)

        page.on("request", observe)
        page.goto(url)
        expect(page.locator("#recent .transaction")).to_have_count(4)
        counts = counters()
        reads.clear()
        for _ in range(4):
            page.get_by_role("link", name="Операции", exact=True).click()
            expect(page.locator("#history .transaction").first).to_be_visible()
            page.mouse.move(160, 400)
            page.mouse.wheel(0, 330)
            page.get_by_role("link", name="Помощник", exact=True).click()
            page.get_by_role("link", name="Главная", exact=True).click()
            expect(page.locator("#recent .transaction").first).to_be_visible()
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        navigation = difference(counters(), counts)
        navigation["operations_reads"] = len(reads)

        page.get_by_role("link", name="Помощник", exact=True).click()
        page.locator("#message").fill("Хватит ли денег до конца месяца?")
        page.locator("#message").press("Enter")
        expect(page.locator(".forecast-chart")).to_be_visible()
        counts = counters()
        page.evaluate("""async () => {
            const slider = document.querySelector('.forecast-chart input');
            const nextFrame = () => new Promise(resolve => requestAnimationFrame(resolve));
            for (let frame = 0; frame < 5; frame++) {
                await nextFrame();
                for (let tick = 0; tick < 12; tick++) {
                    slider.value = (tick + frame) % (1 + Number(slider.max));
                    slider.dispatchEvent(new Event('input'));
                }
            }
            await nextFrame();
            await nextFrame();
        }""")
        return {"navigation": navigation, "slider": difference(counters(), counts)}
    finally:
        context.close()


def difference(after, before):
    return {key: round((after[key] - before[key]) * (1000 if key.endswith("Duration") else 1), 2)
            for key in METRICS}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", help="Git revision with a compatible API to compare the frontend against")
    options = parser.parse_args()
    assets = {}
    if options.baseline:
        assets[options.baseline] = {
            name: subprocess.check_output(["git", "show", options.baseline + ":static/" + name], cwd=ROOT)
            for name in ("index.html", "chat.js", "styles.css")
        }
    assets["working-tree"] = {name: (ROOT / "static" / name).read_bytes() for name in ("index.html", "chat.js", "styles.css")}
    with ExitStack() as cleanup:
        temp = tempfile.TemporaryDirectory()
        cleanup.callback(cleanup_temporary, temp)
        folder = Path(temp.name)
        subprocess.run([sys.executable, "-B", "-m", "generate_demo", "--directory", str(folder),
                        "--seed", "8271", "--as-of", "2026-12-01"], cwd=ROOT, check=True,
                       stdout=subprocess.DEVNULL)
        env = dict(os.environ, BANK_DEMO_DIR=str(folder))
        env["MOCK_API_URL"] = start_service("mock_api", folder, env, cleanup.callback)
        url = start_service("app", folder, env, cleanup.callback)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH"))
            try:
                samples = {revision: [] for revision in assets}
                for _ in range(3):
                    for revision, files in assets.items():
                        samples[revision].append(measure(browser, url, files))
            finally:
                browser.close()
    for revision, runs in samples.items():
        summary = {group: {field: median(row[group][field] for row in runs) for field in metrics}
                   for group, metrics in runs[0].items()}
        print(json.dumps({"revision": revision, "median": summary, "runs": runs}))


if __name__ == "__main__":
    main()
