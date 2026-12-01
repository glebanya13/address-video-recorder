"""The recorded scenario: enter a postal address on a Magento checkout, helped by the QWFV extension.

Order: country -> postcode -> city autofill? -> city by letters -> street by letters -> house number.
The order is never submitted and no other field is touched.
"""

import asyncio
import logging
import random
import re

log = logging.getLogger("address_entry")

# The extension's list (seen in DevTools), then generic fallbacks for another suggestion widget.
SUGGESTION_SELECTORS = [".q-autocomplete-suggestion", '[role="option"]', '[role="listbox"] li']
FORM_SCOPES = ["form.form-shipping-address", "#co-shipping-form", ".form-shipping-address", "#shipping"]
FIELDS = {
    "country": 'select[name="country_id"], select[name$="[country_id]"], select[id$="country_id"]',
    "postcode": 'input[name="postcode"], input[name$="[postcode]"], input[id$="-postcode"]',
    "city": 'input[name="city"], input[name$="[city]"], input[id$="-city"]',
    "street": 'input[name="street[0]"], input[name="street[]"], input[id$="street-0"]',
}
LETTER_PAUSE = (0.5, 0.7)   # seconds after every letter, as the task requires
AUTOFILL_WAIT = 5.0
HOUSE_RE = re.compile(r"haus\s*-?\s*(nummer|nr)|house\s*-?\s*(number|no)", re.I)

OPTIONS_JS = """(sel) => [...document.querySelectorAll(sel)].map((e, i) => {
  const r = e.getBoundingClientRect(), s = getComputedStyle(e);
  return {i, text: (e.getAttribute('val') || e.innerText || '').trim(),
          visible: r.width > 0 && r.height > 0 && s.visibility !== 'hidden'};
}).filter(o => o.visible)"""


# Not the End key: on macOS it scrolls the page instead of moving the caret.
CARET_END_JS = "e => { e.focus({preventScroll: true}); e.setSelectionRange(e.value.length, e.value.length); }"


def norm(text):
    """Compare names the way people write them: Straße = Strasse = Str., ü = ue, case and spaces ignored."""
    t = " ".join((text or "").casefold().split())
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        t = t.replace(a, b)
    return t.replace("strasse", "str").replace("str.", "str").strip()


def match_option(options, target):
    """The option equal to target, or None. "Agnes-Bernauer-Platz" never matches "Agnes-Bernauer-Straße"."""
    return next((o for o in options if norm(o["text"]) == norm(target)), None)


def with_house_no(street, house_no):
    return f"{street.strip()} {house_no.strip()}"


async def scope(page):
    for sel in FORM_SCOPES:
        loc = page.locator(sel)
        for i in range(await loc.count()):
            if await loc.nth(i).locator(FIELDS["postcode"]).locator("visible=true").count():
                return loc.nth(i)
    return page.locator("body")


async def find_fields(page):
    root = await scope(page)
    return {k: root.locator(sel).locator("visible=true").first for k, sel in FIELDS.items()}


async def suggestions(page):
    """(selector, visible options) of the first selector that shows anything."""
    for sel in SUGGESTION_SELECTORS:
        options = await page.evaluate(OPTIONS_JS, sel)
        if options:
            return sel, options
    return None, []


async def clear(page, field):
    await field.click()
    if await field.input_value():
        await page.keyboard.press("ControlOrMeta+A")
        await page.keyboard.press("Backspace")


async def type_and_pick(page, field, target, pause=LETTER_PAUSE):
    """Type letter by letter; pick `target` from the list with the mouse as soon as it is offered.

    Returns {"method", "letters", "list_seen"}: "click" (picked with the mouse), "auto" (the extension completed
    the field itself, as it does for a single candidate) or "typed" (never offered).
    """
    await clear(page, field)
    seen = False
    for n, letter in enumerate(target, 1):
        await page.keyboard.type(letter)
        await asyncio.sleep(random.uniform(*pause))
        sel, options = await suggestions(page)
        seen = seen or bool(options)
        hit = match_option(options, target)
        if hit:
            await page.locator(sel).nth(hit["i"]).click()
            await asyncio.sleep(0.9)   # the click stays visible in the video
            if norm(await field.input_value()) == norm(target):
                return {"method": "click", "letters": n, "list_seen": True}
            log.warning("clicked %r but the field holds %r", hit["text"], await field.input_value())
            await field.evaluate(CARET_END_JS)
            continue
        value = await field.input_value()
        if len(value) > n and norm(value) == norm(target):
            return {"method": "auto", "letters": n, "list_seen": seen}
    return {"method": "typed", "letters": len(target), "list_seen": seen}


async def house_number_field(page):
    """A separate house-number input, told by its label/name/placeholder ("Adresse: Zeile 2" is not one)."""
    root = await scope(page)
    inputs = root.locator("input").locator("visible=true")
    for i in range(await inputs.count()):
        text = await inputs.nth(i).evaluate(
            "e => [e.name, e.placeholder, e.getAttribute('aria-label'), ...[...(e.labels || [])]"
            ".map(l => l.innerText)].filter(Boolean).join(' | ')")
        # "Straße, Hausnummer" is one combined street field.
        if HOUSE_RE.search(text) and not re.search(r"stra(ß|ss)e|street", text.replace("street[", ""), re.I):
            return inputs.nth(i)
    return None


async def enter_address(page, address, pause=LETTER_PAUSE, autofill_wait=AUTOFILL_WAIT):
    """Run the scenario. Returns the per-company outcome; raises ValueError when a step could not be confirmed."""
    f = await find_fields(page)
    out = {"country": None, "city_autofilled": False, "city_method": None, "street_suggested": False,
           "street_method": None, "street_letters": None, "house_no_field": None}

    await f["country"].select_option(value="DE")
    await asyncio.sleep(1.0)          # Magento re-renders region and postcode after a country change
    f = await find_fields(page)
    out["country"] = (await f["country"].locator("option:checked").inner_text()).strip()
    if await f["country"].input_value() != "DE":
        raise ValueError(f"country is {out['country']!r}, not Deutschland")

    if await f["city"].input_value():  # a value left by the shop must not pass for an autofill
        await clear(page, f["city"])
    await clear(page, f["postcode"])
    await page.keyboard.type(address["postcode"], delay=150)

    value, waited = "", 0.0
    while waited < autofill_wait:
        await asyncio.sleep(0.3)
        waited += 0.3
        value = (await f["city"].input_value()).strip()
        if value:
            break
    if norm(value) == norm(address["city"]):
        out.update(city_autofilled=True, city_method="autofill")
        await asyncio.sleep(0.8)
    else:
        if value:
            log.info("autofilled city %r is not %r: typing it", value, address["city"])
        out["city_method"] = (await type_and_pick(page, f["city"], address["city"], pause))["method"]

    picked = await type_and_pick(page, f["street"], address["street"], pause)
    out.update(street_method=picked["method"], street_letters=picked["letters"],
               street_suggested=picked["method"] == "click")
    street = (await f["street"].input_value()).strip()

    house = await house_number_field(page)
    if house is not None:
        await clear(page, house)
        await page.keyboard.type(address["house_no"], delay=200)
        got, want = await house.input_value(), address["house_no"]
        out["house_no_field"] = "separate"
    else:
        await f["street"].evaluate(CARET_END_JS)
        # The extension may leave a blank behind the street: exactly one is wanted.
        blank = "" if (await f["street"].input_value()).endswith(" ") else " "
        await page.keyboard.type(blank + address["house_no"], delay=200)
        await asyncio.sleep(0.7)
        got, want = await f["street"].input_value(), with_house_no(street, address["house_no"])
        out["house_no_field"] = "street"
    await asyncio.sleep(1.5)
    out["entered"] = {"postcode": await f["postcode"].input_value(), "city": await f["city"].input_value(),
                      "street": await f["street"].input_value(), "house_no": address["house_no"]}
    if got.strip() != want.strip():
        raise ValueError(f"house number: the field holds {got!r}, expected {want!r}")
    if norm(out["entered"]["city"]) != norm(address["city"]) or out["entered"]["postcode"] != address["postcode"]:
        raise ValueError(f"the form holds {out['entered']}, expected {address}")
    return out
