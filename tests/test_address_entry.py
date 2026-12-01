"""The scenario on a local form that imitates the extension (autofill after the postcode, a list on mousedown)."""
import asyncio

import pytest

import address_entry as a

ADDRESS = {"postcode": "80687", "city": "München", "street": "Agnes-Bernauer-Straße", "house_no": "151"}
FORM = """<body><form class="form-shipping-address" onsubmit="window.submitted=1;return false">
<input name="firstname"><select name="country_id"><option value="AT">Österreich</option><option value="DE">Deutschland</option></select>
<input name="postcode" value="%(prefilled)s"><input name="city"><input name="street[0]" id="s0">%(extra)s
<div id="sc" style="position:absolute;left:0;top:300px"></div><button>Weiter</button></form><script>
const DATA = %(data)s, sc = document.getElementById('sc'); window.events = [];
for (const n of ['postcode','city','street[0]']) { const e = document.querySelector(`[name="${n}"]`);
  e.addEventListener('keyup', () => { setTimeout(() => {
    if (n === 'postcode') { if (e.value.length === 5 && DATA.autofill) document.querySelector('[name=city]').value = DATA.autofill; return; }
    sc.innerHTML = ''; if (e.value.endsWith(' ')) return;
    const c = (DATA[n] || []).filter(v => v.toLowerCase().startsWith(e.value.toLowerCase()) && v !== e.value);
    if (DATA.auto && c.length === 1) { e.value = c[0]; return; }
    for (const v of c) { const d = document.createElement('div'); d.className = DATA.cls || 'q-autocomplete-suggestion';
      if (DATA.cls) d.setAttribute('role', 'option'); else d.setAttribute('val', v); d.textContent = v;
      d.addEventListener('mousedown', ev => { e.value = v + (DATA.blank ? ' ' : ''); sc.innerHTML = ''; events.push('pick:' + v); ev.preventDefault(); });
      sc.appendChild(d); } }, 20); }); }
</script></body>"""
STREETS = ["Agnes-Bernauer-Platz", "Agnes-Bernauer-Str.", "Agricolaplatz"]


def run(data, address=ADDRESS, extra="", prefilled=""):
    import json
    from playwright.async_api import async_playwright

    async def go():
        async with async_playwright() as pw:
            b = await pw.chromium.launch()
            page = await b.new_page()
            await page.set_content(FORM % {"data": json.dumps(data), "extra": extra, "prefilled": prefilled})
            try:
                out = await a.enter_address(page, address, pause=(0.08, 0.1), autofill_wait=0.9)
            finally:
                state = await page.evaluate("() => ({y: scrollY, s: window.submitted, e: events, v: Object.fromEntries("
                                            "[...document.querySelectorAll('input')].map(i => [i.name, i.value]))})")
                await b.close()
            return out, state
    return asyncio.run(go())


@pytest.mark.parametrize("x, y, same", [
    ("Agnes-Bernauer-Straße", "Agnes-Bernauer-Str.", True), (" MÜNCHEN ", "München", True),
    ("Muenchen", "München", True), ("Hauptstraße", "Hauptstr.", True), ("Lange Strasse", "Lange Straße", True),
    ("Agnes-Bernauer-Straße", "Agnes-Bernauer-Platz", False), ("Neustadt", "Neustadt an der Weinstraße", False)])
def test_norm(x, y, same):
    assert (a.norm(x) == a.norm(y)) is same


def test_match_option():
    opts = [{"text": t} for t in STREETS]
    assert a.match_option(opts, "Agnes-Bernauer-Straße")["text"] == "Agnes-Bernauer-Str."
    assert a.match_option(opts, "Agnes") is None and a.match_option([], "x") is None


def test_letter_pause_is_what_the_task_requires():
    assert a.LETTER_PAUSE == (0.5, 0.7)


def test_autofilled_city_and_street_picked_by_mouse():
    out, st = run({"autofill": "München", "street[0]": STREETS})
    assert out["country"] == "Deutschland" and out["city_autofilled"] and out["street_suggested"]
    assert out["street_letters"] == 1 and st["e"] == ["pick:Agnes-Bernauer-Str."]
    assert st["v"]["street[0]"] == "Agnes-Bernauer-Str. 151" and out["house_no_field"] == "street"
    assert st["v"]["firstname"] == "" and not st["s"]


def test_city_by_letters_when_not_autofilled():
    out, st = run({"city": ["Mühldorf", "München"], "street[0]": STREETS})
    assert not out["city_autofilled"] and out["city_method"] == "click" and st["e"][0] == "pick:München"


def test_a_wrong_autofilled_city_is_replaced():
    out, st = run({"autofill": "Unterföhring", "city": ["München"], "street[0]": STREETS})
    assert not out["city_autofilled"] and st["v"]["city"] == "München"


def test_prefilled_postcode_is_replaced():
    assert run({"autofill": "München", "street[0]": STREETS}, prefilled="72108")[1]["v"]["postcode"] == "80687"


def test_single_candidate_completed_by_the_extension():
    out, st = run({"autofill": "München", "street[0]": ["Agnes-Bernauer-Str."], "auto": True})
    assert out["street_method"] == "auto" and not out["street_suggested"]
    assert st["v"]["street[0]"] == "Agnes-Bernauer-Str. 151"


def test_list_that_vanishes_after_a_blank():
    addr = dict(ADDRESS, street="Am Mittelhafen", house_no="56")
    out, st = run({"autofill": "München", "street[0]": ["Am Mooresch", "Am Mittelhafen"]}, addr)
    assert out["street_method"] == "click" and st["v"]["street[0]"] == "Am Mittelhafen 56"


def test_never_suggested_is_typed_and_reported():
    out, st = run({"autofill": "München"})
    assert out["street_method"] == "typed" and not out["street_suggested"]
    assert st["v"]["street[0]"] == "Agnes-Bernauer-Straße 151"


@pytest.mark.parametrize("label, separate", [("Hausnummer", True), ("Haus-Nr.", True), ("Adresse: Zeile 2", False)])
def test_house_number_field(label, separate):
    out, st = run({"autofill": "München", "street[0]": STREETS},
                  extra=f'<label for="s1">{label}</label><input name="street[1]" id="s1">')
    assert out["house_no_field"] == ("separate" if separate else "street")
    assert st["v"]["street[1]"] == ("151" if separate else "")


def test_generic_option_role_fallback():
    assert run({"autofill": "München", "street[0]": STREETS, "cls": "other"})[0]["street_method"] == "click"


def test_blank_left_by_the_extension_is_not_doubled():
    out, st = run({"autofill": "München", "street[0]": STREETS, "blank": True})
    assert st["v"]["street[0]"] == "Agnes-Bernauer-Str. 151"


def test_the_page_does_not_jump_before_the_house_number():
    """The End key scrolls on macOS; the caret is set instead."""
    out, st = run({"autofill": "München", "street[0]": STREETS}, extra='<div style="height:3000px"></div>')
    assert st["y"] == 0 and st["v"]["street[0]"].endswith(" 151")
