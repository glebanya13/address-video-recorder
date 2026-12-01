"""Find an Impressum / Imprint page and keep only the legal block for the LLM.

The page fetch lives in enrich_companies.py. This module is the part worth unit-testing
without PostgreSQL or the DeepSeek API:

  * locate the Impressum link
  * turn HTML into visible text (Cloudflare-obfuscated e-mails included)
  * cut that text down to the legally relevant block so we do not pay for the menu,
    the cookie banner and the copyright essay
  * turn the model's JSON into the columns the companies table stores
"""

import json
import logging
import re
import time
from enum import IntEnum
from urllib.parse import unquote, urljoin

import requests
from bs4 import BeautifulSoup

log = logging.getLogger("impressum")

# Rough heuristic from the task: tokens ≈ len(text) // 4.
MAX_TEXT_CHARS = 8000
# Keep this many characters after the last legal signal. The register line is often
# followed by one short sentence ("Inhaltlich verantwortlich: …") and then the essay.
TAIL_MARGIN = 400
# The line above the chosen heading is kept when it is a short label ("Impressum"),
# not a menu entry. Longer than this, it is navigation and stays out.
# Signals further apart than this belong to another block (the footer hotline).
CLUSTER_GAP = 900
# How far after a heading we still look for legal signals when scoring that heading.
HEAD_WINDOW = 1800

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
REQUEST_TIMEOUT = (5, 25)
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_ATTEMPTS = 3

# Status codes from the task. NULL (not in this enum) means "imported, not processed".
class Status(IntEnum):
    OK = 0
    NO_IMPRESSUM_LINK_FOUND = 1
    PARSING_FAILED = 2
    ADDRESS_INCOMPLETE = 3
    ERROR = 4
    NO_WEBSITE = 5


HEAD_RE = re.compile(
    r"Angaben gemäß §\s*5\s*(?:TMG|DDG)"
    r"|Anbieterkennzeichnung"
    r"|Anbieterkennung"
    r"|Diensteanbieter"
    r"|\bAnbieter\b"
    r"|Impressum"
    r"|\bImprint\b",
    re.IGNORECASE,
)

# Patterns that mark real legal data. A phone number alone is included, but a heading is
# only trusted when several of these sit just after it (a hotline in the menu is one hit,
# the Impressum block is four or five).
SIGNAL_RES = [
    re.compile(r"DE(?:\s*\d){9}(?!\d)", re.IGNORECASE),
    re.compile(r"\bHR[AB]\s*\d+", re.IGNORECASE),
    re.compile(r"Registergericht|Amtsgericht", re.IGNORECASE),
    re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.IGNORECASE),
    re.compile(r"Inhaltlich verantwortlich|Vertreten durch|Geschäftsführ\w*"
               r"|Geschaeftsfuehr\w*|\bGesellschafter\b", re.IGNORECASE),
    re.compile(r"(?<!\d)(?:\+|00)\s?49[\s/()\-]*\d"),
    re.compile(r"\b(?:Telefon|Tel\.?|Mobil|Fax)\b[:\s]*0\d{2,4}", re.IGNORECASE),
    re.compile(r"(?:^|\n)T\s+0\d{2,4}\b"),
]

# Lines that are navigation, not facts. Dropped only when the whole line is one of these,
# so "Kontakt: office@example.de" stays.
# casefold so "Schließen" and "schließen" (ß → ss) hit the same entry.
BOILERPLATE_LINES = {line.casefold() for line in (
    "datenschutz", "datenschutzerklärung", "datenschutzrichtlinie", "agb",
    "menü", "menü schließen", "menu", "suche", "search", "einloggen", "login",
    "registrieren", "anmelden", "newsletter", "shop", "blog",
    "home", "start", "kontakt", "rechtliches", "cookie-einstellung",
    "alle cookies akzeptieren", "nur technisch notwendige", "konfigurieren",
    "deutsch", "english", "englisch", "français", "französisch",
    "zum hauptinhalt springen", "zur suche springen", "zur hauptnavigation springen",
    "impressum anzeigen", "zurück",
)}

FOOTER_LINE_RE = re.compile(
    r"^(?:datenschutz|agb\b|cookie|©|\(c\)|allgemeine geschäftsbedingungen)",
    re.IGNORECASE,
)

EMAIL_RE = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.IGNORECASE)
HOUSE_NO_RE = re.compile(r"^(.*\D)\s+(\d+\s*[a-zA-Z]?)$")

SYSTEM_PROMPT = """\
You extract legally required company information ("Impressum" / "Imprint") from
German-language website text.

Return ONLY a valid JSON object (no markdown fences, no commentary) that parses
with json.loads. The JSON must have exactly these keys:

{
  "company_name": "<string or null>",
  "postal_address": {
    "street": "<string or null>",
    "house_no": "<string or null>",
    "postcode": "<string or null>",
    "city": "<string or null>",
    "country": "<string or null>"
  },
  "handelsregister": "<string or null>",
  "vat_number": "<string or null>",
  "phone": "<string or null>",
  "email": "<string or null>",
  "responsible_person": "<string or null>"
}

Rules:
- Extract ONLY information actually present in the text; use null when absent.
- Do not invent or guess values.
- phone: keep the international format when possible (e.g. +49 ...).
- vat_number: German VAT ids look like DE followed by 9 digits.
- email: lowercase.
- responsible_person: the named person or role legally responsible for the
  content (e.g. Geschaeftsfuehrer, Vorstand, "inhaltlich verantwortlich").
- Output valid JSON only.

Precision for the two fields the status depends on, still only from the text:
- vat_number: remove spaces (DE217733235).
- If several people are named, join them with ", ".
- postal_address.house_no is only the building number ("56"); street is the
  name without it ("Am Mittelhafen", not "Am Mittelhafen 56").
"""


class DeepSeekError(RuntimeError):
    """The DeepSeek call failed or never returned JSON. The company is status ERROR."""


def normalize_url(web):
    """https:// added when the CSV omitted the scheme. Empty stays empty."""
    web = (web or "").strip()
    if not web:
        return ""
    if "://" not in web:
        return "https://" + web
    return web


def find_impressum_url(html, base_url):
    """Visible text 'impressum' / 'imprint' wins; the href is only the fallback.

    Returns an absolute URL, or None. Matching is case-insensitive and ignores
    surrounding whitespace, so ' Impressum ' counts and 'Datenschutz' does not.
    """
    soup = BeautifulSoup(html, "lxml")
    anchors = []
    for a in soup.find_all("a", href=True):
        label = " ".join(a.get_text(" ", strip=True).split()).casefold()
        anchors.append((label, a["href"].strip()))
    for label, href in anchors:
        if label in {"impressum", "imprint"}:
            return urljoin(base_url, href)
    for _label, href in anchors:
        haystack = href.casefold()
        if "impressum" in haystack or "imprint" in haystack:
            return urljoin(base_url, href)
    return None


def decode_cfemail(hex_str):
    """Cloudflare's e-mail obfuscation: XOR every byte with the first byte."""
    hex_str = (hex_str or "").strip()
    if len(hex_str) < 4 or len(hex_str) % 2:
        return None
    try:
        data = bytes.fromhex(hex_str)
    except ValueError:
        return None
    key = data[0]
    # The href form on nutrimmun.de decodes to "%20info@…". Unquote, then check.
    text = unquote("".join(chr(b ^ key) for b in data[1:])).strip()
    return text if EMAIL_RE.fullmatch(text) else None


def _reveal_emails(soup):
    """Replace Cloudflare's [email protected] placeholders with the real address.

    nutrimmun.de hides info@nutrimmun.de this way. Without the decode the model
    never sees an address it is allowed to copy.
    """
    for span in soup.select("span.__cf_email__[data-cfemail], [data-cfemail]"):
        decoded = decode_cfemail(span.get("data-cfemail"))
        if decoded:
            span.replace_with(decoded)
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "email-protection#" not in href:
            continue
        decoded = decode_cfemail(href.split("email-protection#", 1)[1].split("&", 1)[0])
        if decoded:
            a.replace_with(decoded)


def _html_to_text(html, drop_chrome):
    soup = BeautifulSoup(html, "lxml")
    _reveal_emails(soup)
    drop = ["script", "style", "noscript", "svg"]
    if drop_chrome:
        # The task's list. The legal block on the two target sites is not in these.
        drop += ["nav", "header", "footer", "form"]
    for tag in soup.find_all(drop):
        tag.decompose()
    lines = []
    for raw in soup.get_text("\n").splitlines():
        line = " ".join(raw.split())
        if line:
            lines.append(line)
    return "\n".join(lines)


def visible_text(html):
    """Visible text, scripts removed. Chrome (nav/header/footer/form) is removed too,
    unless that throws away every legal signal — then the full text is kept and the
    cutter below has to find the block itself."""
    trimmed = _html_to_text(html, drop_chrome=True)
    if _signal_spans(trimmed):
        return trimmed
    return _html_to_text(html, drop_chrome=False)


def _signal_spans(text):
    spans = []
    for rx in SIGNAL_RES:
        for match in rx.finditer(text):
            spans.append((match.start(), match.end()))
    spans.sort()
    return spans


def strip_boilerplate(text):
    """Drop lines that are only a menu label, a language name or a cookie button."""
    kept = []
    for line in text.split("\n"):
        low = line.casefold().strip()
        if low in BOILERPLATE_LINES:
            continue
        if low.startswith("©") or low.startswith("(c)"):
            continue
        if "cookie" in low and len(low) < 200:
            continue
        kept.append(line)
    return "\n".join(kept)


def _choose_head(text, spans):
    """The heading with the most legal signals in the next HEAD_WINDOW characters.

    The first 'Impressum' on these pages is the <title> or a menu item. The heading
    that actually opens the legal block is the one followed by the VAT id, the
    register line and the address, so that is the one we keep.
    """
    heads = list(HEAD_RE.finditer(text))
    best = None
    best_score = 0
    for head in heads:
        window_end = head.end() + HEAD_WINDOW
        score = sum(1 for start, _end in spans if head.start() <= start <= window_end)
        later = best is not None and head.start() > best.start()
        if score > best_score or (score == best_score and score > 0 and later):
            best = head
            best_score = score
    if best is None:
        return None
    return best.start()


def _cluster_end(spans, head_start):
    """End offset of the contiguous legal block after `head_start`.

    The next signal is included while it sits within CLUSTER_GAP of the previous
    one. A footer hotline several thousand characters later is a new block and is
    not allowed to drag the whole disclaimer into the prompt.
    """
    in_block = [(start, end) for start, end in spans if start >= head_start]
    if not in_block:
        return None
    last_end = in_block[0][1]
    for start, end in in_block[1:]:
        if start <= last_end + CLUSTER_GAP:
            last_end = max(last_end, end)
        else:
            break
    return last_end


def _window(text):
    """Last resort: the start and the end of the page, under the character budget."""
    if len(text) <= MAX_TEXT_CHARS:
        return text
    marker = "\n...\n"
    tail = 2500
    head = MAX_TEXT_CHARS - tail - len(marker)
    return text[:head] + marker + text[-tail:]


def _has_anchor_and_signal(text):
    return HEAD_RE.search(text) is not None and bool(_signal_spans(text))


def _sandwich(text):
    """The legal block, or None when the heading and a strong signal do not both survive."""
    spans = _signal_spans(text)
    head_start = _choose_head(text, spans)
    if head_start is None:
        return None
    cluster_end = _cluster_end(spans, head_start)
    if cluster_end is None:
        return None
    end = _end_on_line(text, cluster_end, TAIL_MARGIN)
    # A footer link list that starts inside the margin is not legal data.
    for line_start, line in _line_offsets(text, cluster_end, end):
        if FOOTER_LINE_RE.match(line) and line_start > cluster_end + 40:
            end = line_start
            break
    cut = text[_start_on_heading(text, head_start):end].strip()
    if not _has_anchor_and_signal(cut):
        return None
    return cut


def optimize_text(text):
    """Decide what is sent to the model.

    The task's rule: at or under MAX_TEXT_CHARS the visible text is sent unchanged.
    Over the budget, boilerplate lines are dropped and the legal block is cut out
    (heading through 400 characters after the last signal in that block). The cut
    is kept only when the heading and a strong signal are still in it. If that
    check fails, the whole page is sent. If the cut itself is still over the
    budget, the last resort is the head and the tail of the cut.

    A footer hotline thousands of characters later is not treated as the last
    legal signal: it would pull the disclaimer back in. Signals count as one
    block only while they stay within CLUSTER_GAP of each other.
    """
    original = text or ""
    info = {
        "before_chars": len(original),
        "before_tokens": len(original) // 4,
        "strategy": "unchanged",
    }
    if len(original) <= MAX_TEXT_CHARS:
        chosen = original
    else:
        cut = _sandwich(strip_boilerplate(original))
        if cut is None:
            # The check failed: the task says to send the whole text.
            chosen = original
            info["strategy"] = "unchanged"
        elif len(cut) > MAX_TEXT_CHARS:
            chosen = _window(cut)
            info["strategy"] = "window"
        else:
            chosen = cut
            info["strategy"] = "sandwich"
    info["after_chars"] = len(chosen)
    info["after_tokens"] = len(chosen) // 4
    return chosen, info


def _start_on_heading(text, head_start):
    """The heading's own line, plus the previous line when that line is a short label."""
    line_start = text.rfind("\n", 0, head_start) + 1
    prev = text.rfind("\n", 0, max(line_start - 1, 0)) + 1
    previous = text[prev:line_start].strip()
    if previous and len(previous) <= 24 and "http" not in previous.casefold():
        return prev
    return line_start


def _end_on_line(text, cluster_end, margin):
    """`margin` characters after the last signal, stopped on a line break.

    Stopping on the break keeps a half-written word out of the prompt. The signal's
    own line is never cut: the search starts at the signal.
    """
    limit = min(len(text), cluster_end + margin)
    line_break = text.rfind("\n", cluster_end, limit)
    if line_break == -1:
        return limit
    return line_break


def _line_offsets(text, start, end):
    """(offset, line) for each line that begins in [start, end)."""
    pos = start
    while pos < end:
        nxt = text.find("\n", pos, end)
        if nxt == -1:
            yield pos, text[pos:end]
            break
        yield pos, text[pos:nxt]
        pos = nxt + 1


def estimate_tokens(text):
    return len(text or "") // 4


def _as_text(value):
    if value is None:
        return None
    if isinstance(value, str):
        text = " ".join(value.split())
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        text = str(value)
    else:
        return None
    return text or None


def _split_house_no(street, house_no):
    """If the model left 'Am Mittelhafen 56' entirely in street, peel off the number."""
    if house_no or not street:
        return street, house_no
    match = HOUSE_NO_RE.match(street.strip())
    if not match:
        return street, house_no
    name, number = match.group(1).strip(" ,"), match.group(2).strip()
    if len(name) < 3:
        return street, house_no
    return name, number


def _international_phone(value):
    """German numbers written nationally ('0151…', '0251…') become +49.

    The prompt asks for the international form when it can be known. A leading 0
    on a long digit string is Germany's trunk prefix. Numbers that already start
    with + or 00 are left as printed.
    """
    text = _as_text(value)
    if not text:
        return None
    stripped = text.lstrip()
    if stripped.startswith("+") or stripped.startswith("00"):
        return text
    digits = re.sub(r"\D", "", stripped)
    if stripped.startswith("0") and len(digits) >= 6:
        return "+49 " + re.sub(r"^0\s*", "", stripped)
    return text


def _normalize_vat(value):
    text = _as_text(value)
    if not text:
        return None
    match = re.search(r"DE(?:\s*\d){9}(?!\d)", text, re.IGNORECASE)
    if not match:
        return text
    digits = re.sub(r"\D", "", match.group(0))
    return "DE" + digits


def _model_record(data):
    """The parsed object, with the schema keys present and nothing invented.

    This is what raw_json stores. Missing keys become null. Values stay as the
    model wrote them, apart from collapsed whitespace.
    """
    data = data if isinstance(data, dict) else {}
    address = data.get("postal_address")
    if not isinstance(address, dict):
        address = {}
    return {
        "company_name": _as_text(data.get("company_name")),
        "postal_address": {
            "street": _as_text(address.get("street")),
            "house_no": _as_text(address.get("house_no")),
            "postcode": _as_text(address.get("postcode")),
            "city": _as_text(address.get("city")),
            "country": _as_text(address.get("country")),
        },
        "handelsregister": _as_text(data.get("handelsregister")),
        "vat_number": _as_text(data.get("vat_number")),
        "phone": _as_text(data.get("phone")),
        "email": _as_text(data.get("email")),
        "responsible_person": _as_text(data.get("responsible_person")),
    }


def normalize_extraction(payload, fallback_name):
    """JSON from the model -> columns, status, and raw_json.

    raw_json is the parsed object. The columns apply the prompt's formatting:
    lowercase e-mail, VAT id without spaces, a German trunk 0 rewritten as +49,
    a house number peeled off the street when the model left it there, and a
    person named twice kept once. Status uses those columns. The CSV company
    name fills legal_name when the model returned null, and that stand-in does
    not count as a detected field.
    """
    raw = _model_record(payload)
    address = raw["postal_address"]
    street, house_no = _split_house_no(address["street"], address["house_no"])
    postcode, city, country = address["postcode"], address["city"], address["country"]
    email = raw["email"].casefold() if raw["email"] else None
    fields = {
        "company_name": raw["company_name"],
        "postal_address": {
            "street": street,
            "house_no": house_no,
            "postcode": postcode,
            "city": city,
            "country": country,
        },
        "handelsregister": raw["handelsregister"],
        "vat_number": _normalize_vat(raw["vat_number"]),
        "phone": _international_phone(raw["phone"]),
        "email": email,
        "responsible_person": _unique_names(raw["responsible_person"]),
    }
    detected = _any_detected(fields)
    address_complete = all(fields["postal_address"][key]
                           for key in ("street", "house_no", "postcode", "city"))
    if not detected:
        status = Status.PARSING_FAILED
    elif not address_complete:
        status = Status.ADDRESS_INCOMPLETE
    else:
        status = Status.OK
    legal_name = fields["company_name"] or _as_text(fallback_name)
    locality = " ".join(part for part in (postcode, city) if part)
    line = " ".join(part for part in (street, house_no) if part)
    postal = ", ".join(part for part in (line, locality, country) if part)
    return {
        "status": int(status),
        "legal_name": legal_name,
        "postal_address": postal or None,
        "handelsregister": fields["handelsregister"],
        "vat_number": fields["vat_number"],
        "phone": fields["phone"],
        "email": fields["email"],
        "responsible_person": fields["responsible_person"],
        "raw_json": raw,
    }


def _unique_names(value):
    """'Sabine Harders, Tobias Eiling, Sabine Harders' -> each person once.

    The Geschäftsführung line and the 'inhaltlich verantwortlich' line often name
    the same person. The model copies both, and the column should not repeat them.
    """
    if not value:
        return None
    seen = set()
    names = []
    for part in re.split(r"\s*,\s*", value):
        key = part.casefold()
        if not part or key in seen:
            continue
        seen.add(key)
        names.append(part)
    return ", ".join(names) or None


def _any_detected(fields):
    if any(fields[key] for key in ("company_name", "handelsregister", "vat_number",
                                   "phone", "email", "responsible_person")):
        return True
    return any(fields["postal_address"].values())


def parse_model_json(content):
    """json.loads on the model output, or None when it is blank or not an object."""
    if not content or not str(content).strip():
        return None
    text = str(content).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def deepseek_extract(text, api_key, model="deepseek-chat", session=None,
                     base_url=DEEPSEEK_URL, sleep=time.sleep, attempts=DEEPSEEK_ATTEMPTS):
    """POST one Impressum text to DeepSeek and return the parsed JSON object.

    Blank or non-JSON bodies are retried with back-off: in JSON mode the API
    replaces an unparseable answer with spaces. HTTP 4xx (other than 429) is not
    retried. Raises DeepSeekError when nothing usable comes back.
    """
    if not api_key:
        raise DeepSeekError("DEEPSEEK_API_KEY is not set")
    session = session or requests.Session()
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content":
                "Extract the Impressum data from the text below and return JSON:\n\n"
                + text},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1024,
        "temperature": 0,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    # OpenRouter is the OpenAI-compatible front used when the official key should not be spent.
    # The default URL stays https://api.deepseek.com/chat/completions.
    if "openrouter.ai" in base_url:
        headers["HTTP-Referer"] = "http://localhost"
        headers["X-Title"] = "company-impressum"
    last_error = "no response"
    for attempt in range(attempts):
        try:
            response = session.post(base_url, headers=headers, json=payload, timeout=60)
        except requests.RequestException as exc:
            last_error = str(exc)
            _backoff(sleep, attempt)
            continue
        if response.status_code == 429 or response.status_code >= 500:
            last_error = f"HTTP {response.status_code}"
            _backoff(sleep, attempt)
            continue
        if response.status_code >= 400:
            # Some OpenAI-compatible gateways reject JSON mode. Drop it and try again;
            # the prompt still demands a JSON object and parse_model_json checks it.
            if (response.status_code == 400 and "response_format" in payload
                    and "response_format" in response.text.casefold()):
                payload = {k: v for k, v in payload.items() if k != "response_format"}
                last_error = "response_format rejected"
                _backoff(sleep, attempt)
                continue
            raise DeepSeekError(f"HTTP {response.status_code}: {response.text[:300]}")
        try:
            body = response.json()
            content = body["choices"][0]["message"]["content"]
            usage = body.get("usage") or {}
            if usage:
                log.info("tokens: prompt=%s completion=%s",
                         usage.get("prompt_tokens"), usage.get("completion_tokens"))
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            last_error = f"unexpected response shape: {exc}"
            _backoff(sleep, attempt)
            continue
        parsed = parse_model_json(content)
        if parsed is not None:
            return parsed
        last_error = "blank or non-JSON content"
        _backoff(sleep, attempt)
    raise DeepSeekError(f"no JSON after {attempts} attempts ({last_error})")


def _backoff(sleep, attempt):
    sleep(min(8, 2 ** attempt))
