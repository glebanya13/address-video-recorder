"""Record the postal-address entry on the checkout of every company that has no video yet.

    python capture_address_video.py                       # all companies without a video
    python capture_address_video.py --company "nutrimmun GmbH"

address (DB, else Impressum, Task 3) -> cart and checkout (Task 4) -> recording with the QWFV extension ->
upload (Task 1) -> companies row and results JSON.
"""

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from collections import deque
from pathlib import Path

log = logging.getLogger("capture_address_video")
HERE = Path(__file__).resolve().parent
ATTACH_WAIT = 12                   # the extension's own retries last 10 s
FORM_WAIT = 120                    # seconds for the checkout form, with one reload halfway
ADDRESS = ("postcode", "city", "street", "house_no")

SELECT = """
SELECT c.* FROM companies c
LEFT JOIN videos v ON v.company_name = c.company_name
WHERE COALESCE(v.video_url, '') = '' AND (%(company)s::text IS NULL OR c.company_name = %(company)s)
ORDER BY c.id LIMIT %(limit)s
"""
# Only empty address columns are written.
FILL_ADDRESS = """
UPDATE companies SET postcode = COALESCE(NULLIF(TRIM(postcode), ''), %(postcode)s),
    city = COALESCE(NULLIF(TRIM(city), ''), %(city)s), street = COALESCE(NULLIF(TRIM(street), ''), %(street)s),
    house_no = COALESCE(NULLIF(TRIM(house_no), ''), %(house_no)s), updated_at = NOW()
WHERE id = %(id)s RETURNING *
"""
SET_STATUS = "UPDATE companies SET status = %s, updated_at = NOW() WHERE id = %s"


# show_actions() draws the pointer, but its click mark is hardly visible in the video: a ripple on every real
# mousedown (as in qscript.py). pointer-events: none, so it never takes a click.
RIPPLE_JS = """() => { if (window.__ripple) return; window.__ripple = 1;
  addEventListener('mousedown', e => { if (!e.isTrusted) return; const d = document.createElement('div');
    Object.assign(d.style, {position: 'fixed', left: e.clientX + 'px', top: e.clientY + 'px', width: '56px',
      height: '56px', margin: '-28px 0 0 -28px', borderRadius: '50%', border: '5px solid rgb(255,110,0)',
      background: 'rgba(255,221,0,.45)', boxSizing: 'border-box', pointerEvents: 'none', zIndex: 2147483647});
    document.documentElement.appendChild(d);
    d.animate([{transform: 'scale(.3)', opacity: 1}, {transform: 'scale(1)', opacity: 1, offset: .6},
               {transform: 'scale(1.2)', opacity: 0}], {duration: 800, fill: 'forwards'});
    setTimeout(() => d.remove(), 900); }, true); }"""

# Magento keeps a typed address in the profile and would show it on the next run; the cart stays.
FORGET_ADDRESS_JS = """() => { try { const d = JSON.parse(localStorage.getItem('mage-cache-storage') || '{}');
  delete d['checkout-data']; localStorage.setItem('mage-cache-storage', JSON.stringify(d)); } catch (e) {} }"""

# Scroll so that every address field is on screen and clear of a sticky header.
FRAME_JS = """(els) => { const t = Math.min(...els.map(e => e.getBoundingClientRect().top));
  const b = Math.max(...els.map(e => e.getBoundingClientRect().bottom));
  scrollBy({top: b - t > innerHeight - 200 ? t - 160 : (t + b) / 2 - innerHeight / 2 - 20, behavior: 'instant'}); }"""


class Skip(Exception):
    """This company cannot be recorded; status is the reason."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ database and address


def db(sql, params=(), one=False):
    import web_service as ws
    conn = ws._connect(ws.db_settings())
    try:
        with conn, conn.cursor() as cur:
            cur.execute(sql, params)
            if cur.description is None:
                return None
            return cur.fetchone() if one else cur.fetchall()
    finally:
        conn.close()


def missing(row):
    return [k for k in ADDRESS if not (row.get(k) or "").strip()]


def address_from_raw(raw):
    """The four columns from Task 3's raw_json (the model may leave the number inside the street)."""
    import impressum
    a = (raw or {}).get("postal_address") or {}
    street, house = impressum._split_house_no(a.get("street"), a.get("house_no"))
    return {"postcode": a.get("postcode"), "city": a.get("city"), "street": street, "house_no": house}


def ensure_address(row):
    """(row, address_source). Runs the Task 3 extraction when a column is empty; raises Skip if it stays empty."""
    import impressum
    if not missing(row):
        return row, "DB"
    import requests
    import enrich_companies as enrich
    log.info("%s: %s missing, reading the Impressum", row["company_name"], ", ".join(missing(row)))
    s = enrich.api_settings()
    session = requests.Session()
    session.headers["User-Agent"] = impressum.USER_AGENT
    status = enrich.process_row(session, row, s["api_key"], s["model"], s["base_url"], 0.4, False)
    if status in (impressum.Status.OK, impressum.Status.ADDRESS_INCOMPLETE):
        fresh = db("SELECT raw_json FROM companies WHERE id = %s", (row["id"],), one=True)
        row = db(FILL_ADDRESS, {**address_from_raw(fresh["raw_json"]), "id": row["id"]}, one=True)
    if missing(row):
        db(SET_STATUS, (int(impressum.Status.ADDRESS_INCOMPLETE), row["id"]))
        raise Skip("address_incomplete", f"{', '.join(missing(row))} missing (Impressum: {status.name})")
    return row, "Impressum"


# ------------------------------------------------------------------ browser, cart, checkout


async def launch(pw, args):
    """Bundled Chromium, headed, persistent profile: the only combination that loads an unpacked extension."""
    import magento_cart_agent as task4
    ext = str(Path(args.extension_dir).resolve())
    if not (Path(ext) / "manifest.json").is_file():
        raise FileNotFoundError(f"{ext}/manifest.json not found: download and unzip the extension (README)")
    port = task4.free_port()
    ctx = await pw.chromium.launch_persistent_context(
        str(Path(args.profile_dir).resolve()), headless=False, locale="de-DE",
        viewport={"width": args.width, "height": args.height},
        ignore_default_args=["--enable-automation"],
        args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}",
              "--disable-blink-features=AutomationControlled", f"--remote-debugging-port={port}",
              "--remote-allow-origins=*"])
    await ctx.add_init_script(task4.STEALTH_JS)
    # Last line of defence: Magento's "place order" call never leaves the browser.
    await ctx.route(re.compile(r"/rest/.*/payment-information(\?|$)"),
                    lambda r: r.abort() if r.request.method == "POST" else r.continue_())
    task4.STATE.update(pw=pw, cdp_url=f"http://127.0.0.1:{port}", cdp_browser=None)
    return ctx


async def extension_id(ctx, page):
    """QWFV 1.0.0 has no service worker (content script only); its stylesheets in the page carry the id."""
    for w in ctx.service_workers:
        if w.url.startswith("chrome-extension://"):
            return w.url.split("/")[2]
    try:
        link = page.locator('link[href^="chrome-extension://"]').first
        await link.wait_for(state="attached", timeout=15000)
        return (await link.get_attribute("href")).split("/")[2]
    except Exception:  # noqa: BLE001
        return None


async def goto(page, url):
    """DOM is enough: slow third-party scripts may hold back the load event for minutes."""
    await page.goto(url, wait_until="domcontentloaded", timeout=90000)
    try:
        await page.wait_for_load_state("load", timeout=15000)
    except Exception:  # noqa: BLE001
        pass


async def rerun_extension(ctx, page, args):
    """The extension looks for the form 5 times, 2 s apart, then gives up; a slow checkout renders later than that.
    Run its own unchanged content script again, in its own isolated world, now that the form is there."""
    cdp = await ctx.new_cdp_session(page)
    try:
        worlds = []
        cdp.on("Runtime.executionContextCreated", lambda e: worlds.append(e["context"]))
        await cdp.send("Runtime.enable")
        await asyncio.sleep(0.3)
        world = [w for w in worlds if w.get("origin", "").startswith("chrome-extension://")
                 and (w.get("auxData") or {}).get("type") == "isolated"]
        if not world:
            return False
        ext = Path(args.extension_dir)
        manifest = json.loads((ext / "manifest.json").read_text(encoding="utf-8"))
        for js in manifest["content_scripts"][0]["js"]:
            r = await cdp.send("Runtime.evaluate", {"expression": (ext / js).read_text(encoding="utf-8"),
                                                    "contextId": world[0]["id"]})
            if r.get("exceptionDetails"):
                log.warning("extension re-run: %s", r["exceptionDetails"].get("text"))
                return False
        return True
    finally:
        await cdp.detach()


async def server_cart(page):
    import magento_cart_agent as task4
    try:
        return task4.summarize_cart(await page.evaluate(task4.SERVER_CART_JS))
    except Exception:  # noqa: BLE001
        return task4.summarize_cart(None)


async def product_urls(ctx, page, limit=70, want=5):
    """Product pages reachable from the home page; simple products first (no required options)."""
    import magento_cart_agent as task4
    home, js = page.url, ("[...new Set([...document.querySelectorAll('a[href]')]"
                          ".map(a => a.href.split('#')[0]))]")
    queue, seen, simple, other, gets = deque(await page.evaluate(js)), set(), [], [], 0
    while queue and gets < limit and len(simple) < want:
        url = queue.popleft()
        if url in seen or not url.startswith("http") or not task4.same_site(url, [home]) or re.search(
                r"/(customer|checkout|wishlist|impressum|datenschutz|agb|blog)\b|\.(pdf|jpe?g|png|webp)|[?]", url):
            continue
        seen.add(url)
        gets += 1
        try:
            r = await ctx.request.get(url, timeout=15000)
            html = await r.text()
        except Exception:  # noqa: BLE001
            continue
        if "product-addtocart-button" in html:
            configurable = re.search(r"super_attribute|bundle_option|swatch-opt|product-custom-option", html)
            (other if configurable else simple).append(url)
        else:  # a category: its product links go to the front
            links = re.findall(r'href="(https?://[^"#?]+)"[^>]*class="[^"]*product-item|'
                               r'class="[^"]*product-item[^"]*"[^>]*href="(https?://[^"#?]+)"', html)
            queue.extendleft(u for pair in links[:8] for u in pair if u)
    return simple + other


async def choose_options(page):
    selects = page.locator("#product_addtocart_form select:visible")
    for i in range(await selects.count()):
        if not await selects.nth(i).input_value():
            await selects.nth(i).select_option(index=1)
            await asyncio.sleep(0.5)
    for group in await page.locator(".swatch-attribute").all():
        option = group.locator(".swatch-option:not(.disabled)").first
        if await option.is_visible() and not await group.locator(".swatch-option.selected").count():
            await option.click()


async def add_product(ctx, page):
    import magento_cart_agent as task4
    cart = await server_cart(page)
    if cart["in_cart"]:
        return cart                    # kept in the persistent profile from an earlier run
    for url in (await product_urls(ctx, page))[:6]:
        try:
            await goto(page, url)
            await task4.accept_consent(page, 3)
            button = page.locator("#product-addtocart-button:visible").first
            await button.wait_for(timeout=8000)
            await choose_options(page)
            await button.click(timeout=8000)
            for _ in range(8):
                await asyncio.sleep(1)
                cart = await server_cart(page)
                if cart["in_cart"]:
                    log.info("in the cart: %s", cart["items"][:1])
                    return cart
        except Exception as e:  # noqa: BLE001 - out of stock, odd options: next product
            log.info("%s: %s", url, str(e).splitlines()[0])
    raise Skip("not_added", "no product could be added to the cart")


async def agent_cart(page, args):
    """Optional: Task 4's Browser-Use agent on the same browser when the deterministic way failed."""
    import magento_cart_agent as task4
    from browser_use import Agent, Browser
    llm, _ = task4.choose_llm("auto", None)
    task4.STATE.update(current_url=page.url, sites=[page.url])
    browser = Browser(cdp_url=task4.STATE["cdp_url"], keep_alive=True)
    try:
        await Agent(task=task4.build_task(page.url), llm=llm, browser=browser, tools=task4.make_tools(),
                    use_vision=False, judge=False).run(max_steps=60, timeout=900)
    finally:
        await browser.stop()
    cart = await server_cart(page)
    if not cart["in_cart"]:
        raise Skip("not_added", "neither the script nor the agent could add a product")
    return cart


async def reach_form(ctx, page, args):
    """Open the checkout and wait until its address form is visible, uncovered and taken over by the extension."""
    import address_entry as entry
    import magento_cart_agent as task4
    origin = re.match(r"https?://[^/]+", page.url).group(0)
    await page.evaluate(FORGET_ADDRESS_JS)
    await goto(page, origin + "/checkout/")
    if re.search(r"/checkout/cart", page.url):
        await page.get_by_role("button", name=re.compile(r"zur kasse|checkout", re.I)).first.click()
    fields = await entry.find_fields(page)
    started, reloaded, rerun, seen = time.monotonic(), False, False, None
    while time.monotonic() - started < FORM_WAIT:
        if not reloaded and seen is None and time.monotonic() - started > FORM_WAIT / 2:
            reloaded = True            # a script that never arrived keeps Magento's checkout empty
            log.info("no usable form yet, reloading the checkout once")
            try:
                await goto(page, page.url)
            except Exception as e:  # noqa: BLE001 - a dropped connection: keep waiting
                log.info("reload: %s", str(e).splitlines()[0])
        await task4.accept_consent(page, 1)
        fields = await entry.find_fields(page)
        if await fields["postcode"].count() and await fields["street"].count():
            seen = seen or time.monotonic()
            covered = await page.evaluate(task4.COVERED_JS, entry.FIELDS["postcode"])
            attached = await fields["postcode"].get_attribute("qautocomplete") == "on"
            if not attached and not rerun and time.monotonic() - seen > ATTACH_WAIT:
                rerun = await rerun_extension(ctx, page, args)
                log.info("the extension had given up on this form; its script was run again: %s", rerun)
            if not covered and attached and all(
                    [await fields[k].get_attribute("qautocomplete") == "on" for k in ("city", "street")]):
                handles = [await f.element_handle() for f in fields.values()]
                await page.evaluate(FRAME_JS, handles)
                await asyncio.sleep(1)
                return rerun
        await asyncio.sleep(1)
    if seen and await fields["postcode"].get_attribute("qautocomplete") == "on":
        raise Skip("form_covered", f"the address form is covered by {covered}")
    if seen:
        raise Skip("extension_not_attached", "the extension did not take over this address form")
    raise Skip("no_checkout_form", f"no address form on {page.url}")


EMPTY_JS = """() => [...document.querySelectorAll('form.form-shipping-address input')].every(e =>
  !e.offsetWidth || !/^(street|postcode|city)/.test(e.name) || !e.value)"""
UNRELATED_JS = """() => [...document.querySelectorAll('input')].filter(e => e.offsetWidth &&
  /^(username|email|firstname|lastname|telephone|company|fax)$/.test(e.name) && e.value).map(e => e.name)"""


async def record(ctx, page, row, args):
    import address_entry as entry
    path = Path(args.video_dir).resolve() / (re.sub(r"[^\w.-]+", "_", row["company_name"]).strip("_") + ".webm")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part.webm")
    size = {"width": args.width, "height": args.height}
    await page.screencast.start(path=str(tmp), size=size)
    try:
        await page.evaluate(RIPPLE_JS)
        await page.screencast.show_actions(cursor="pointer", duration=700, style={
            "title": "display: none", "highlight": "outline: 3px solid rgb(255,110,0); outline-offset: 1px"})
        await asyncio.sleep(0.7)
        outcome = await entry.enter_address(page, {k: row[k].strip() for k in ADDRESS})
        outcome["unrelated_filled"] = await page.evaluate(UNRELATED_JS)
    finally:
        await page.screencast.stop()
    if not tmp.exists() or tmp.stat().st_size < 10000:
        raise ValueError("the recording is empty")
    os.replace(tmp, path)
    return str(path), outcome


async def process(ctx, row, args):
    import impressum
    import magento_cart_agent as task4
    import video_client
    started = time.monotonic()
    result = {"company_name": row["company_name"], "status": None, "video_path": None, "video_url": None,
              "address_source": None, "address": None, "country": None, "city_autofilled": None,
              "street_suggested": None, "error": None}
    page = None
    try:
        row, result["address_source"] = await asyncio.to_thread(ensure_address, row)
        result["address"] = {k: row[k] for k in ADDRESS}
        url = impressum.normalize_url(row["web"])
        if not url:
            raise Skip("no_website", "web is empty")
        info = await task4.probe(ctx, url)
        if info["error"]:
            raise Skip("unreachable", info["error"])
        if task4.detect_cloudflare(info["signals"], info["status"], info["server"])[0]:
            raise Skip("blocked_cloudflare", "Cloudflare challenge")
        result["platform"], _ = task4.detect_platform(info["signals"])
        if result["platform"] not in ("magento", "unknown"):
            raise Skip("platform_mismatch", f"{result['platform']}: the extension only supports Magento forms")
        page = await ctx.new_page()
        await goto(page, info["final_url"])
        result["extension_id"] = await extension_id(ctx, page)
        if not result["extension_id"]:
            raise Skip("extension_not_loaded", "no trace of the extension in the page")
        log.info("%s: extension %s loaded", row["company_name"], result["extension_id"])
        await task4.accept_consent(page, 4)
        try:
            await add_product(ctx, page)
        except Skip:
            if not args.agent_fallback:
                raise
            await agent_cart(page, args)
        result["extension_rerun"] = await reach_form(ctx, page, args)
        result["form_empty_at_start"] = await page.evaluate(EMPTY_JS)
        result["video_path"], outcome = await record(ctx, page, row, args)
        result.update(outcome)
        if not (outcome["city_autofilled"] or outcome["street_suggested"] or "auto" in (
                outcome["city_method"], outcome["street_method"])):
            raise Skip("no_suggestions", "the extension suggested nothing; not uploaded, will be retried")
        result["video_url"] = await asyncio.to_thread(video_client.UploadVideo, args.server,
                                                      result["video_path"], row["company_name"])
        db(SET_STATUS, (int(impressum.Status.OK), row["id"]))
        result["status"] = "recorded"
    except Skip as e:
        result.update(status=e.status, error=str(e))
    except Exception as e:  # noqa: BLE001 - one company must not stop the batch
        log.exception("%s failed", row["company_name"])
        result.update(status="error", error=f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}")
    finally:
        if page is not None:
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass
    result["seconds"] = round(time.monotonic() - started, 1)
    log.info("%s: %s%s", row["company_name"], result["status"], f" ({result['error']})" if result["error"] else "")
    return result


async def run(args):
    import web_service as ws
    from playwright.async_api import async_playwright
    ws.init_db(ws.db_settings())
    rows = db(SELECT, {"company": args.company, "limit": args.limit})
    log.info("%d company(ies) without a video", len(rows))
    results, ctx = [], None
    if rows:
        async with async_playwright() as pw:
            ctx = await launch(pw, args)
            try:
                for row in rows:
                    results.append(await process(ctx, row, args))
                    write_results(args.output, results)
                    if args.stop_on_first and results[-1]["status"] == "recorded":
                        break
            finally:
                await ctx.close()
    write_results(args.output, results)
    log.info("done -> %s", args.output)
    return 0 if all(r["status"] != "error" for r in results) else 1


def write_results(path, results):
    tmp = f"{path}.part"
    Path(tmp).write_text(json.dumps(results, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, path)


def parse_args(argv=None):
    from dotenv import load_dotenv
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=str(HERE / ".env"))
    known, _ = pre.parse_known_args(argv)
    load_dotenv(known.env_file)        # before the defaults below are read; the environment wins
    e = os.environ.get
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--env-file", default=known.env_file)
    p.add_argument("--company", help="only this company_name")
    p.add_argument("--limit", type=int, help="at most N companies")
    p.add_argument("--extension-dir",
                   default=e("QWFV_EXTENSION_DIR", str(HERE / "extensions/qwfv-integration-chrome-extension-1.0.0")))
    p.add_argument("--profile-dir", default=e("QWFV_PROFILE_DIR", str(HERE / ".chrome-profile")))
    p.add_argument("--server", default=e("QWFV_SERVER") or f"http://127.0.0.1:{e('WEB_PORT', '8000')}")
    p.add_argument("--video-dir", default=e("QWFV_VIDEO_DIR", "video"))
    p.add_argument("--width", type=int, default=int(e("QWFV_WIDTH", "1280")))
    p.add_argument("--height", type=int, default=int(e("QWFV_HEIGHT", "720")))
    p.add_argument("--output", default=e("QWFV_OUTPUT", "results.json"))
    p.add_argument("--stop-on-first", action="store_true", help="stop after the first recorded video")
    p.add_argument("--agent-fallback", action="store_true", help="use Task 4's agent when no product could be added")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    try:
        return asyncio.run(run(args))
    except (FileNotFoundError, RuntimeError) as e:
        log.error("%s", e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
