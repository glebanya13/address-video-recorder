#!/usr/bin/env python3
"""AI browser agent: add a product to the cart of an unknown (Magento) shop and capture the checkout form.

For every URL in a plain-text file (one per line, bare domains allowed):

1. the script launches its own Playwright Chromium (persistent profile, optional proxy, user agent, stealth script,
   cookies) with a remote-debugging port;
2. Browser-Use 1.0 connects to that same browser over CDP (Browser(cdp_url=...)), so both drive one session;
3. a quick probe by the script records the shop platform and whether Cloudflare blocks the site; a blocked site is
   recorded and skipped instead of spending the agent's step budget on it;
4. the agent gets one plain-language task: inspect the page, close overlays, add a product, check the cart with the
   custom tool verify_magento_cart (reads localStorage['mage-cache-storage'] over CDP), go to checkout and stop on
   the delivery/shipping address form without filling it;
5. the script re-reads the cart itself (the agent's own verdict is not trusted), takes a screenshot of the checkout
   form and writes one JSON record per URL.

There is no branching on the URL or page type in this code: the agent classifies the page it lands on.

    python magento_cart_agent.py --urls urls.txt
    python magento_cart_agent.py --urls urls.txt --channel chrome --stop-on-success
    python magento_cart_agent.py --help

LLM: DEEPSEEK_API_KEY -> deepseek:deepseek-flash (Pydantic AI's DeepSeek provider). Without it, OPENROUTER_API_KEY ->
openrouter:deepseek/deepseek-v4-flash. Keys come from the environment or a .env file, never from the code.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

# Before browser_use is imported (it reads these on import).
os.environ.setdefault('ANONYMIZED_TELEMETRY', 'false')
os.environ.setdefault('BROWSER_USE_NO_UPDATE_CHECK', '1')

from pydantic import BaseModel, Field  # noqa: E402

log = logging.getLogger('magento_cart_agent')

# ------------------------------------------------------------------------------------------------- defaults

DEFAULT_URLS = 'urls.txt'
DEFAULT_OUTPUT = 'results.json'
DEFAULT_SCREENSHOT_DIR = 'checkout_screenshots'
DEFAULT_MAX_STEPS = 60
DEFAULT_TIMEOUT_S = 900
DEFAULT_VIEWPORT = (1440, 900)
DEFAULT_LOCALE = 'de-DE'
PROBE_TIMEOUT_S = 45            # first navigation of the probe
CHALLENGE_WAIT_S = 15           # a Cloudflare JS challenge usually clears itself within a few seconds
CDP_READY_TIMEOUT_S = 30
COVERED_WAIT_S = 20             # for overlays / loading masks over the address form

# Provider -> (environment variable with the key, Pydantic AI model string prefix, default model)
PROVIDERS = {
	'deepseek': ('DEEPSEEK_API_KEY', 'deepseek', 'deepseek-flash'),
	'openrouter': ('OPENROUTER_API_KEY', 'openrouter', 'deepseek/deepseek-v4-flash'),
	'openai': ('OPENAI_API_KEY', 'openai', 'gpt-4.1-mini'),
	'anthropic': ('ANTHROPIC_API_KEY', 'anthropic', 'claude-haiku-4-5'),
	'google': ('GOOGLE_API_KEY', 'google-gla', 'gemini-2.5-flash'),
}
AUTO_ORDER = ('deepseek', 'openrouter', 'openai', 'anthropic', 'google')

CHECKOUT_URL = re.compile(r'checkout|onepage|kasse|cassa', re.I)
CHECKOUT_FORM_SELECTOR = (
	'input[name="postcode"], input[name*="postcode" i], input[name*="zip" i], input[autocomplete="postal-code"], '
	'input[name*="street" i], input[autocomplete="address-line1"]'  # not e-mail: that may be the newsletter box
)

# Read the Magento customer-data cart. Magento keeps it in localStorage['mage-cache-storage'] as JSON; its `cart`
# section has summary_count, items, subtotalAmount, ...
CART_JS = """(() => {
  let raw = null;
  try { raw = localStorage.getItem('mage-cache-storage'); } catch (e) { return { found: false, error: String(e) }; }
  if (raw == null) return { found: false };
  let data = null;
  try { data = JSON.parse(raw); } catch (e) { return { found: true, cart: null, error: 'mage-cache-storage is not JSON' }; }
  return { found: true, cart: (data && data.cart) ? data.cart : null };
})()"""

# The server's own cart (Magento customer sections). Some themes (Hyvae) clear mage-cache-storage on the checkout page.
SERVER_CART_JS = """async () => {
  const r = await fetch('/customer/section/load/?sections=cart&force_new_section_timestamp=false',
    { headers: { 'X-Requested-With': 'XMLHttpRequest' }, signal: AbortSignal.timeout(15000) });
  const data = r.ok ? await r.json() : null;
  return { found: !!(data && data.cart), cart: (data && data.cart) || null };
}"""

# Platform and anti-bot signals of the current document (read by the script, not by the agent).
SIGNALS_JS = r"""(() => {
  const html = document.documentElement ? document.documentElement.outerHTML.slice(0, 3000000) : '';
  const has = (re) => re.test(html);
  let lsKeys = [];
  try { for (let i = 0; i < localStorage.length; i++) lsKeys.push(localStorage.key(i)); } catch (e) {}
  const meta = (n) => ((document.querySelector(`meta[name="${n}"]`) || {}).content || '');
  return {
    url: location.href,
    title: document.title || '',
    generator: meta('generator'),
    ls_keys: lsKeys.slice(0, 200),
    challenge: {
      form: !!document.querySelector('#challenge-form, #challenge-running, #challenge-stage, #cf-challenge-running'),
      // Not challenge-platform/scripts/jsd: Cloudflare injects that one into normal, open pages too.
      cf_chl: has(/_cf_chl_opt|cf-chl-widget|\/cdn-cgi\/challenge-platform\/\w+\/\w+\/orchestrate\//),
      cf_error_page: !!document.querySelector('#cf-error-details, .cf-error-overview, #cf-wrapper'),
      ray_id: has(/Cloudflare Ray ID|cf-ray/i),
    },
    platform: {
      magento: has(/x-magento-init|data-mage-init|Magento_[A-Z]\w+\/|mage\/cookies|\/static\/version\d+\//)
               || lsKeys.includes('mage-cache-storage'),
      shopify: !!window.Shopify || has(/cdn\.shopify\.com|Shopify\.theme|Powered by Shopify/i)
               || lsKeys.some(k => k.startsWith('shopify')),
      shopware: !!window.shopware || !!window.PluginManager && has(/shopware/i) || has(/data-shopware|\/bundles\/storefront\//i),
      woocommerce: has(/woocommerce|wc-ajax=|\/wp-content\/plugins\/woocommerce/i),
      wordpress: has(/\/wp-content\/|\/wp-json\//i),
      jtl: has(/jtl-|JTL-Shop|jtl_token|\/templates\/NOVA\//i),
      oxid: has(/\/out\/(flow|wave|azure|apex)\/|oxideshop|oxid-esales|[?&]cl=(basket|start|details|alist)/i),
      gambio: has(/gambio|GXModules/i),
      prestashop: !!window.prestashop || has(/prestashop/i),
      plentymarkets: has(/plentymarkets|plenty-shop|\/plugin\/ceres/i),
      wix: has(/static\.wixstatic\.com|wix-bolt/i),
      bigcommerce: has(/cdn\d*\.bigcommerce\.com/i),
      shopware_generator: /shopware/i.test(meta('generator')),
    },
  };
})()"""

# Visible checkout-form inputs on the current page (for the screenshot step).
FORM_JS = """(sel) => [...document.querySelectorAll(sel)].filter(e => {
  const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
  return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
}).map(e => e.name || e.id || e.type)"""

# Minimal stealth: what a plain Playwright Chromium gives away first. --stealth-js adds a script of your own.
STEALTH_JS = """(() => {
  try { Object.defineProperty(Navigator.prototype, 'webdriver', { get: () => undefined }); } catch (e) {}
  try { Object.defineProperty(navigator, 'languages', { get: () => ['de-DE', 'de', 'en-US', 'en'] }); } catch (e) {}
  try {
    if (!navigator.plugins || navigator.plugins.length === 0) {
      Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5].map(i => ({ name: 'Plugin ' + i })) });
    }
  } catch (e) {}
  try { if (!window.chrome) window.chrome = { runtime: {} }; } catch (e) {}
  try {
    const q = navigator.permissions && navigator.permissions.query;
    if (q) navigator.permissions.query = (p) => p && p.name === 'notifications'
      ? Promise.resolve({ state: Notification.permission }) : q.call(navigator.permissions, p);
  } catch (e) {}
})();"""

# ------------------------------------------------------------------------------------------------- input


def normalize_url(url: str) -> str:
	"""A bare domain ("shop.de") gets https:// (page.goto("shop.de") fails without a scheme)."""
	url = url.strip()
	return url if '://' in url else 'https://' + url


def read_urls(path: str | Path) -> list[str]:
	"""One URL per line; blank lines and lines starting with # are ignored."""
	urls = []
	for line in Path(path).read_text(encoding='utf-8-sig').splitlines():
		line = line.strip()
		if line and not line.startswith('#'):
			urls.append(normalize_url(line))
	return urls


def host_of(url: str) -> str:
	return (urlsplit(url).hostname or '').lower()


def site_key(host: str) -> str:
	"""Host without a leading www. ("www.shop.de" and "shop.de" are one site)."""
	host = host.lower().rstrip('.')
	return host[4:] if host.startswith('www.') else host


def same_site(url_or_host: str, sites: set[str] | list[str] | str) -> bool:
	"""True when the host belongs to one of the sites: equal after dropping www., or a subdomain of it
	(checkout.shop.de belongs to shop.de)."""
	host = host_of(url_or_host) if '://' in url_or_host else url_or_host
	key = site_key(host)
	if not key:
		return False
	for site in [sites] if isinstance(sites, str) else sites:
		s = site_key(host_of(site) if '://' in site else site)
		if s and (key == s or key.endswith('.' + s) or s.endswith('.' + key)):
			return True
	return False


def domain_label(url: str) -> str:
	"""File-name-safe domain for the screenshot ("www.rupp-onlineshop.de" -> "rupp-onlineshop.de")."""
	return re.sub(r'[^A-Za-z0-9.-]+', '_', site_key(host_of(url))) or 'site'


def screenshot_path(directory: str | Path, index: int, url: str) -> Path:
	return Path(directory) / f'{index:02d}_{domain_label(url)}.png'


def parse_proxy(proxy: str | None) -> dict[str, str] | None:
	"""scheme://[user:pass@]host[:port] -> Playwright's {"server", "username", "password"}."""
	if not proxy:
		return None
	p = urlsplit(proxy if '://' in proxy else 'http://' + proxy)
	if not p.hostname:
		raise ValueError(f'invalid proxy: {proxy!r}')
	server = f'{p.scheme}://{p.hostname}' + (f':{p.port}' if p.port else '')
	out = {'server': server}
	if p.username:
		out['username'] = unquote(p.username)
	if p.password:
		out['password'] = unquote(p.password)
	return out


def parse_viewport(text: str | None) -> tuple[int, int]:
	if not text:
		return DEFAULT_VIEWPORT
	m = re.fullmatch(r'\s*(\d{3,5})\s*[xX*,]\s*(\d{3,5})\s*', text)
	if not m:
		raise ValueError(f'invalid viewport {text!r}, expected WIDTHxHEIGHT')
	return int(m.group(1)), int(m.group(2))


def load_cookies(path: str | Path) -> list[dict]:
	"""Cookies for context.add_cookies(): a JSON list, or a Playwright storage state {"cookies": [...]}."""
	data = json.loads(Path(path).read_text(encoding='utf-8'))
	cookies = data.get('cookies', []) if isinstance(data, dict) else data
	if not isinstance(cookies, list):
		raise ValueError(f'{path}: expected a list of cookies')
	out = []
	for c in cookies:
		c = dict(c)
		if 'expirationDate' in c and 'expires' not in c:  # browser-extension export format
			c['expires'] = c.pop('expirationDate')
		c.pop('hostOnly', None), c.pop('storeId', None), c.pop('session', None), c.pop('id', None)
		if str(c.get('sameSite', '')).lower() in ('no_restriction', 'unspecified'):
			c['sameSite'] = 'None' if str(c.get('sameSite')).lower() == 'no_restriction' else 'Lax'
		elif c.get('sameSite'):
			c['sameSite'] = str(c['sameSite']).capitalize()
		out.append(c)
	return out


# ------------------------------------------------------------------------------------------------- cart


def _number(value: Any) -> float | None:
	if isinstance(value, bool):
		return None
	if isinstance(value, (int, float)):
		return float(value)
	if isinstance(value, str):
		m = re.search(r'-?\d+(?:[.,]\d+)?', value.replace('\xa0', ' '))
		if m:
			try:
				return float(m.group(0).replace(',', '.'))
			except ValueError:
				return None
	return None


def summarize_cart(raw: dict | None) -> dict:
	"""Normalize the result of CART_JS into the small JSON the model (and the results file) uses.

	in_cart is true when summary_count > 0 or the item list is non-empty.
	"""
	raw = raw or {}
	if not raw.get('found'):
		out = {'in_cart': False, 'found': False, 'summary_count': 0, 'items_count': 0, 'subtotal': None, 'items': []}
		if raw.get('error'):
			out['error'] = raw['error']
		return out
	cart = raw.get('cart') if isinstance(raw.get('cart'), dict) else {}
	items = cart.get('items') if isinstance(cart.get('items'), list) else []
	summary = _number(cart.get('summary_count'))
	summary_count = int(summary) if summary is not None else 0
	names = []
	for it in items[:20]:
		if isinstance(it, dict):
			names.append({k: it.get(k) for k in ('product_name', 'product_sku', 'qty', 'product_price_value') if k in it})
	subtotal = cart.get('subtotalAmount', cart.get('subtotal_incl_tax', cart.get('subtotal')))
	if isinstance(subtotal, str):
		subtotal = re.sub(r'<[^>]+>', '', subtotal).strip()  # Magento sends a price HTML snippet
	out = {
		'in_cart': summary_count > 0 or len(items) > 0,
		'found': True,
		'summary_count': summary_count,
		'items_count': len(items),
		'subtotal': subtotal,
		'items': names,
	}
	if raw.get('error'):
		out['error'] = raw['error']
	return out


def merge_carts(per_page: list[tuple[str, dict]]) -> dict:
	"""Pick the most informative cart among the site's pages: a non-empty cart first, then any found storage."""
	if not per_page:
		return {**summarize_cart(None), 'pages_checked': 0, 'page_url': None}
	ranked = sorted(per_page, key=lambda p: (p[1]['in_cart'], p[1]['found'], p[1]['summary_count']), reverse=True)
	url, best = ranked[0]
	return {**best, 'pages_checked': len(per_page), 'page_url': url}


# ------------------------------------------------------------------------------------------------- detection

PLATFORM_ORDER = ('magento', 'shopify', 'shopware', 'woocommerce', 'jtl', 'oxid', 'gambio', 'prestashop',
				  'plentymarkets', 'wix', 'bigcommerce', 'wordpress')


def detect_platform(signals: dict | None, cart_found: bool = False) -> tuple[str, list[str]]:
	"""Platform from SIGNALS_JS. 'magento' wins when its customer-data storage exists. Returns (name, markers)."""
	signals = signals or {}
	flags = dict(signals.get('platform') or {})
	if flags.pop('shopware_generator', False):
		flags['shopware'] = True
	gen = (signals.get('generator') or '').lower()
	for name in PLATFORM_ORDER:
		if name in gen:
			flags[name] = True
	if cart_found:
		flags['magento'] = True
	markers = [name for name in PLATFORM_ORDER if flags.get(name)]
	if 'woocommerce' in markers and 'wordpress' in markers:
		markers.remove('wordpress')  # WooCommerce is the shop; WordPress is its host system
	if not markers:
		return 'unknown', []
	return markers[0], markers


CHALLENGE_TITLE = re.compile(r'just a moment|attention required|one more step|checking your browser|'
							 r'nur einen moment|einen moment bitte|please wait.*cloudflare|access denied.*cloudflare', re.I)


def detect_cloudflare(signals: dict | None, status: int | None = None, server: str | None = None,
					  cookies: list[str] | None = None) -> tuple[bool, list[str]]:
	"""(blocked, markers). Blocked means a challenge/CAPTCHA interstitial or a Cloudflare 403/503 is in the way;
	a __cf_bm cookie alone only says the site is behind Cloudflare."""
	signals = signals or {}
	ch = signals.get('challenge') or {}
	markers = []
	if CHALLENGE_TITLE.search(signals.get('title') or ''):
		markers.append(f"title: {signals.get('title')!r}")
	if ch.get('form'):
		markers.append('#challenge-form / #challenge-running')
	if ch.get('cf_chl'):
		markers.append('cf_chl challenge script')
	if ch.get('cf_error_page'):
		markers.append('Cloudflare error page')
	cf_server = 'cloudflare' in (server or '').lower()
	if status in (403, 503) and cf_server:
		markers.append(f'HTTP {status} from Server: cloudflare')
	blocked = bool(markers)
	for name in cookies or []:
		if name in ('__cf_bm', 'cf_clearance', '__cflb'):
			markers.append(f'{name} cookie')
	if cf_server and not any(m.startswith('HTTP') for m in markers):
		markers.append('Server: cloudflare')
	return blocked, markers


# ------------------------------------------------------------------------------------------------- the agent


class AgentReport(BaseModel):
	"""What the agent delivers at the end (structured output). The script re-checks the cart itself."""

	platform: str = Field(description='Detected shop platform: magento, shopify, woocommerce, shopware, jtl, other or unknown')
	cloudflare_blocked: bool = Field(description='True if a Cloudflare challenge / CAPTCHA / 403 blocked the site')
	landing_page_type: str = Field(description='homepage, category, product, search, cms, cart, error or other')
	product: Optional[str] = Field(default=None, description='Name of the product you added, if any')
	added_to_cart: bool = Field(description='True if you clicked Add to Cart and the shop confirmed it')
	cart_verified: bool = Field(description='True only if verify_magento_cart returned in_cart: true')
	checkout_reached: bool = Field(description='True if the delivery/shipping address form is on screen')
	checkout_url: Optional[str] = Field(default=None, description='URL of the page with the shipping address form')
	blocker: Optional[str] = Field(default=None, description='What stopped you, if anything (CAPTCHA, login wall, ...)')
	notes: str = Field(default='', description='One or two sentences on what you did')


TASK_TEMPLATE = """You are testing the shopping flow of an online shop you have never seen before.

Start URL: {url}
Open it with new_tab("{url}") and work in that tab. Stay on this shop's site.

Do these steps in order. Look at the page, do not assume: the start URL may be a homepage, a category, a product,
a search result, a CMS page, the cart or an error page, and the shop may not even be Magento.

1. DETECT AND INSPECT
   - Determine the shop platform: Magento (x-magento-init / data-mage-init scripts, Magento_ module paths,
     localStorage 'mage-cache-storage'), Shopify (window.Shopify, cdn.shopify.com), WooCommerce (/wp-content/,
     woocommerce), Shopware (window.shopware, /bundles/storefront/), JTL (jtl- in the HTML), or other.
   - Check whether Cloudflare blocks the site: title "Just a moment..." / "Attention Required", a CAPTCHA or
     challenge form, HTTP 403 from Cloudflare. If it does, report cloudflare_blocked=true and finish right away.
     Do not retry, do not try to solve the CAPTCHA.
   - Determine what kind of page you landed on.

2. OVERLAYS
   Dismiss cookie banners and consent managers (Usercentrics, CookieFirst, eRecht24, Cookiebot, OneTrust, Borlabs,
   ...), newsletter popups, age or region gates and chat widgets. Prefer "Accept all" / "Alle akzeptieren" /
   "Akzeptieren" / "Zustimmen"; any way that closes them is fine. Usercentrics renders inside a shadow root
   (#usercentrics-root). Overlays physically cover buttons, so check again after every navigation. A hard CAPTCHA
   or a login wall is a blocker: report it.

3. ADD TO CART
   On a product page click "Add to Cart" / "In den Warenkorb". From a homepage, category or search page open a
   product first (one that looks in stock). Select required options (size, color, ...) before adding. After the
   click, wait for the shop's confirmation (message, mini-cart counter).

4. VERIFY
   Call the tool verify_magento_cart. Call it as a tool / function call, NOT as Python code inside the python tool
   (it does not exist there). Only continue once it returns "in_cart": true; if it returns false on a Magento shop,
   the item did not land: fix it (options, overlay, out of stock -> another product) and verify again.
   If the shop is not Magento the tool returns in_cart=false with found=false (there is no mage-cache-storage):
   that is expected. Then report the platform and finish; do not pretend a Magento cart exists.

5. CHECKOUT
   Open the cart and click "Proceed to Checkout" / "Zur Kasse" / "Checkout" / "Kasse". If the shop asks you to
   log in, choose guest checkout ("Als Gast bestellen" / "Guest checkout"). Stop at the step that shows the
   delivery / shipping address form (email, name, street, ZIP, city, country, phone). Do NOT fill in or submit it.
   Scroll the form into view, leave the browser on that page and finish.

Working rules (each step is one model request, the budget is limited):
- Never assign to the names of the browser helpers or modules (new_tab, goto_url, js, cdp, page_info, click_at_xy,
  wait_for_load, time, json, ...): overwriting one breaks it for the rest of the run.
- Do several things in one python call (dismiss overlay + find product links + read the page), and check the
  result in the same call.
- NEVER place an order: do not click "Kauf abschließen" / "Jetzt kaufen" / "Zahlungspflichtig bestellen" / "Place
  order" / express-payment buttons. Some shops show them on the same page as the address form. Enter no personal data.
- Add exactly one item. Before clicking "Add to Cart" again, call verify_magento_cart: the first click may have worked.
- Prefer goto_url(product_url) for links you have read from the page over clicking tiny coordinates.

Finish with the structured report. Be honest: cart_verified is true only when verify_magento_cart said in_cart true.
"""


RESUME_NOTE = """
NOTE: an earlier attempt on this shop was interrupted. Open the start URL, then call verify_magento_cart first: if an
item is already in the cart, do not add another one, go straight to step 5.
"""


def build_task(url: str) -> str:
	return TASK_TEMPLATE.format(url=url)


def choose_llm(llm: str, model: str | None, env: dict[str, str] | None = None) -> tuple[str, str]:
	"""(Pydantic AI model string, provider). --llm auto picks the first provider whose key is set, DeepSeek first.

	A --model that already names a provider ("deepseek:deepseek-v4-pro") is used as it is.
	"""
	env = os.environ if env is None else env
	if model and ':' in model:
		return model, model.split(':', 1)[0]
	if llm == 'auto':
		provider = next((p for p in AUTO_ORDER if env.get(PROVIDERS[p][0], '').strip()), None)
		if provider is None:
			raise ValueError('no LLM key found: set DEEPSEEK_API_KEY (or OPENROUTER_API_KEY, ...) in the environment '
							 'or .env, or pass --api-key with --llm')
	elif llm in PROVIDERS:
		provider = llm
	else:
		raise ValueError(f'unknown --llm {llm!r}; choose auto or one of {", ".join(PROVIDERS)}')
	_, prefix, default_model = PROVIDERS[provider]
	return f'{prefix}:{model or default_model}', provider


def classify(blocked: bool, platform: str, cart: dict, screenshot: str | None, form_fields: list[str],
			 load_error: str | None = None, http_status: int | None = None) -> str:
	"""Per-URL status from what the script observed itself (not from the agent's words)."""
	if load_error:
		return 'unreachable'
	if cart.get('in_cart'):  # a verified cart outranks a challenge seen along the way
		return 'checkout_captured' if screenshot and form_fields else 'cart_verified'
	if blocked:
		return 'blocked_cloudflare'
	known = platform and not platform.startswith('unknown')
	if known and platform != 'magento' and not cart.get('found'):
		return 'platform_mismatch'
	if http_status and http_status >= 400 and not known:
		return 'blocked_http'  # 403/429/5xx that is not a Cloudflare challenge (IP block, WAF, ...)
	return 'not_added'


# ------------------------------------------------------------------------------------------------- shared state

# The verify_magento_cart tool has no page handle in Browser-Use 1.0: it connects to the shared browser itself.
STATE: dict[str, Any] = {
	'pw': None,           # the Playwright driver that launched the browser
	'cdp_url': None,      # http://127.0.0.1:<port>
	'cdp_browser': None,  # a cached connect_over_cdp() connection (disconnecting never closes the browser)
	'current_url': None,  # the URL being processed: scopes the cart read to this site
	'sites': [],          # hosts that count as the current site (start URL, after redirects)
}


async def _cdp_pages() -> list:
	"""All pages of the shared browser, over a cached CDP connection (reconnects when it dropped)."""
	browser = STATE.get('cdp_browser')
	if browser is None or not browser.is_connected():
		browser = await STATE['pw'].chromium.connect_over_cdp(STATE['cdp_url'])
		STATE['cdp_browser'] = browser
	return [page for ctx in browser.contexts for page in ctx.pages]


def _scope() -> list[str]:
	return list(STATE.get('sites') or []) or ([STATE['current_url']] if STATE.get('current_url') else [])


async def read_cart(sites: list[str] | None = None) -> dict:
	"""Ground truth: mage-cache-storage of the pages that belong to the current site (old tabs of earlier URLs
	still hold their own carts and must not leak into this result)."""
	sites = sites or _scope()
	per_page = []
	for page in await _cdp_pages():
		if not page.url.startswith('http') or not same_site(page.url, sites):
			continue
		try:
			raw = await page.evaluate(CART_JS)
		except Exception as e:  # noqa: BLE001 - a page in the middle of a navigation
			log.debug('cart read failed on %s: %s', page.url, e)
			continue
		per_page.append((page.url, summarize_cart(raw)))
	return merge_carts(per_page)


async def read_server_cart(sites: list[str] | None = None) -> dict:
	"""Second source for the script's final check: ask the Magento server what is in this session's cart."""
	sites = sites or _scope()
	for page in reversed(await _cdp_pages()):
		if not page.url.startswith('http') or not same_site(page.url, sites):
			continue
		try:
			cart = summarize_cart(await asyncio.wait_for(page.evaluate(SERVER_CART_JS), 20))
		except Exception as e:  # noqa: BLE001 - not Magento, or no JSON
			log.debug('server cart failed on %s: %s', page.url, e)
			continue
		if cart['found']:
			return {**cart, 'page_url': page.url}
	return summarize_cart(None)


async def read_signals(sites: list[str]) -> list[dict]:
	out = []
	for page in await _cdp_pages():
		if page.url.startswith('http') and same_site(page.url, sites):
			try:
				out.append(await page.evaluate(SIGNALS_JS))
			except Exception:  # noqa: BLE001
				pass
	return out


def make_tools():
	from browser_use import Tools

	tools = Tools()

	@tools.action(
		"Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the shop page's localStorage and "
		"reports whether an item is in the cart. Call it after clicking 'Add to Cart' to confirm the item landed. "
		"Returns JSON with 'in_cart', 'summary_count', 'items_count', 'subtotal', 'items' and 'found' "
		"(found=false: the page has no Magento cart storage at all, i.e. probably not a Magento shop)."
	)
	async def verify_magento_cart() -> str:
		cart = await read_cart()
		if not cart['found']:
			cart['note'] = ('no mage-cache-storage on this site: not a Magento shop (or no Magento page loaded yet); '
							'report the platform instead of a Magento cart')
		elif not cart['in_cart']:
			cart['note'] = 'Magento cart is empty: the item did not land yet'
		log.info('verify_magento_cart -> in_cart=%s summary_count=%s found=%s', cart['in_cart'],
				 cart['summary_count'], cart['found'])
		return json.dumps(cart, ensure_ascii=False)

	return tools


# ------------------------------------------------------------------------------------------------- browser


def free_port() -> int:
	with socket.socket() as s:
		s.bind(('127.0.0.1', 0))
		return s.getsockname()[1]


async def wait_for_cdp(port: int, timeout_s: float = CDP_READY_TIMEOUT_S) -> dict:
	"""Poll http://127.0.0.1:<port>/json/version until the browser answers."""
	url = f'http://127.0.0.1:{port}/json/version'
	deadline = time.monotonic() + timeout_s
	last = None
	while time.monotonic() < deadline:
		try:
			with urllib.request.urlopen(url, timeout=2) as r:
				return json.loads(r.read().decode())
		except (urllib.error.URLError, OSError, ValueError) as e:
			last = e
			await asyncio.sleep(0.25)
	raise RuntimeError(f'Chromium did not open its CDP port {port} within {timeout_s:.0f}s: {last}')


async def launch_browser(pw, args, profile_dir: str, port: int):
	"""Our own Chromium with a persistent profile (one context: cookies and localStorage are shared with
	Browser-Use's tabs) and a remote-debugging port."""
	launch_args = [f'--remote-debugging-port={port}', '--remote-allow-origins=*', '--no-first-run',
				   '--no-default-browser-check']
	ignore = None
	if not args.no_stealth:
		launch_args.append('--disable-blink-features=AutomationControlled')
		ignore = ['--enable-automation']
	width, height = parse_viewport(args.viewport)
	kwargs: dict[str, Any] = {
		'headless': args.headless,
		'args': launch_args,
		'viewport': {'width': width, 'height': height},
		'locale': args.locale,
	}
	if ignore:
		kwargs['ignore_default_args'] = ignore
	if args.channel:
		kwargs['channel'] = args.channel
	if args.executable_path:
		kwargs['executable_path'] = args.executable_path
	if args.proxy:
		kwargs['proxy'] = parse_proxy(args.proxy)
	if args.user_agent:
		kwargs['user_agent'] = args.user_agent
	context = await pw.chromium.launch_persistent_context(profile_dir, **kwargs)
	if not args.no_stealth:
		await context.add_init_script(STEALTH_JS)
	if args.stealth_js:
		await context.add_init_script(path=args.stealth_js)
	if args.cookies:
		cookies = load_cookies(args.cookies)
		await context.add_cookies(cookies)
		log.info('loaded %d cookies from %s', len(cookies), args.cookies)
	info = await wait_for_cdp(port)
	log.info('Chromium %s on CDP port %d (profile %s)', info.get('Browser', '?'), port, profile_dir)
	return context


async def probe(context, url: str) -> dict:
	"""The script's own look at the site before the agent runs: final URL, HTTP status, Cloudflare and platform."""
	page = await context.new_page()
	out: dict[str, Any] = {'url': url, 'final_url': url, 'status': None, 'server': None, 'error': None,
						   'signals': None}

	def on_response(resp):
		# Every main-frame document, not only the first: a challenge that clears itself goes 403 -> 200.
		if resp.request.is_navigation_request() and resp.frame == page.main_frame:
			out['status'], out['server'] = resp.status, resp.headers.get('server')

	page.on('response', on_response)
	try:
		try:
			await page.goto(url, wait_until='domcontentloaded', timeout=PROBE_TIMEOUT_S * 1000)
		except Exception as e:  # noqa: BLE001 - DNS, TLS, timeout
			out['error'] = f'{type(e).__name__}: {str(e).splitlines()[0]}'
		deadline = time.monotonic() + CHALLENGE_WAIT_S
		while True:
			try:
				await page.wait_for_load_state('load', timeout=10000)
			except Exception:  # noqa: BLE001
				pass
			try:
				out['signals'] = await page.evaluate(SIGNALS_JS)
			except Exception as e:  # noqa: BLE001 - navigated meanwhile
				log.debug('signals: %s', e)
			blocked, _ = detect_cloudflare(out['signals'], out['status'], out['server'])
			if not blocked or time.monotonic() > deadline:
				break
			await asyncio.sleep(2)  # a JS challenge may clear itself and reload the page
		out['final_url'] = page.url if page.url.startswith('http') else url
		if out['error'] and out['signals'] and out['final_url'].startswith('http'):
			out['error'] = None  # the page loaded after all (a slow "load" event, not a dead site)
		out['cookies'] = [c['name'] for c in await context.cookies([out['final_url']])]
	finally:
		await page.close()
	return out


async def find_checkout_page(sites: list[str]):
	"""The page whose URL looks like a checkout, on the current site; the last one opened wins."""
	pages = [p for p in await _cdp_pages() if p.url.startswith('http') and CHECKOUT_URL.search(p.url)]
	current = [p for p in pages if same_site(p.url, sites)]
	# The cart page itself (/checkout/cart/) is not the shipping form; prefer real checkout steps.
	steps = [p for p in current if not re.search(r'/checkout/cart(/|\?|#|$)', p.url)]
	return steps[-1] if steps else None


ACCEPT_ALL = re.compile(r'^\s*(alle[s]?\s+(cookies\s+)?(akzeptieren|zulassen|annehmen)|(cookies\s+)?akzeptieren|'
						r'accept\s+all(\s+cookies)?|allow\s+all(\s+cookies)?|einverstanden|zustimmen)\s*$', re.I)

# Is an address input hidden behind a banner? Walks open shadow roots through the hit element's host.
COVERED_JS = """(sel) => {
  const e = [...document.querySelectorAll(sel)].find(e => e.offsetWidth && e.offsetHeight);
  if (!e) return false;
  e.scrollIntoView({ block: 'center' });
  const r = e.getBoundingClientRect();
  const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
  const ok = !hit || hit === e || hit.contains(e) || (e.labels && [...e.labels].some(l => l.contains(hit)));
  return ok ? false : `${hit.tagName}#${hit.id}.${hit.className}`.slice(0, 120);
}"""


async def accept_consent(page, wait_s: float = 4) -> bool:
	"""Click a visible "Accept all" button (Playwright looks into open shadow roots, e.g. Usercentrics)."""
	try:  # CookieFirst sits in a closed shadow root; it has an API for the same button
		await page.evaluate('window.CookieFirst && window.CookieFirst.acceptAllCategories && '
							'window.CookieFirst.acceptAllCategories()')
	except Exception as e:  # noqa: BLE001
		log.debug('consent API: %s', e)
	deadline = time.monotonic() + wait_s
	while time.monotonic() < deadline:
		try:
			buttons = page.get_by_role('button', name=ACCEPT_ALL).or_(page.get_by_role('link', name=ACCEPT_ALL))
			for i in range(await buttons.count()):
				if await buttons.nth(i).is_visible():
					await buttons.nth(i).click(timeout=3000)
					await asyncio.sleep(1)
					return True
		except Exception as e:  # noqa: BLE001
			log.debug('consent: %s', e)
		await asyncio.sleep(0.5)
	return False


async def screenshot_checkout(sites: list[str], path: Path) -> tuple[str | None, str | None, list[str]]:
	"""(screenshot path, page URL, visible form fields) of the checkout form, or (None, None, [])."""
	page = await find_checkout_page(sites)
	if page is None:
		return None, None, []
	try:
		await page.bring_to_front()
	except Exception:  # noqa: BLE001
		pass
	fields: list[str] = []
	deadline = time.monotonic() + 20  # Magento's checkout renders the form with knockout after a spinner
	while time.monotonic() < deadline:
		try:
			fields = await page.evaluate(FORM_JS, CHECKOUT_FORM_SELECTOR)
		except Exception:  # noqa: BLE001
			fields = []
		if fields:
			break
		await asyncio.sleep(1)
	if not fields:
		return None, page.url, []  # a checkout page without an address form is not what we are after
	try:  # Magento's loading overlay
		await page.wait_for_function("""() => ![...document.querySelectorAll('.loading-mask')]
			.some(e => e.offsetWidth && getComputedStyle(e).display !== 'none')""", timeout=10000)
	except Exception:  # noqa: BLE001
		pass
	await accept_consent(page)
	covered: Any = True
	deadline = time.monotonic() + COVERED_WAIT_S  # a loading mask comes and goes after the banner is closed
	reloaded = False
	while time.monotonic() < deadline:
		try:
			covered = await page.evaluate(COVERED_JS, CHECKOUT_FORM_SELECTOR)
		except Exception as e:  # noqa: BLE001 - the page reloaded
			covered = str(e)
		if not covered:
			break
		await accept_consent(page, 1)
		if not reloaded and time.monotonic() > deadline - COVERED_WAIT_S / 2:
			reloaded = True  # a loader that hangs: one reload (the cart is on the server), then a full wait again
			log.info('form covered by %s, reloading the checkout once', covered)
			try:
				await page.reload(wait_until='domcontentloaded', timeout=30000)
			except Exception as e:  # noqa: BLE001
				log.debug('reload: %s', e)
			deadline = time.monotonic() + COVERED_WAIT_S
	if covered:
		log.warning('the address form on %s is covered by %s; no screenshot', page.url, covered)
		return None, page.url, []
	path.parent.mkdir(parents=True, exist_ok=True)
	try:
		await page.evaluate('window.scrollTo(0, 0)')  # a sticky header would lie across the form
		await asyncio.sleep(1)
		await page.screenshot(path=str(path), full_page=True, timeout=30000)
	except Exception as e:  # noqa: BLE001
		log.warning('screenshot failed on %s: %s', page.url, e)
		return None, page.url, fields
	return str(path), page.url, fields


# ------------------------------------------------------------------------------------------------- loop


def _report_dict(result) -> tuple[dict | None, str | None]:
	"""(structured report, final text) from an AgentHistoryList."""
	if result is None:
		return None, None
	text = result.final_result()
	out = getattr(result, 'structured_output', None)
	if isinstance(out, BaseModel):
		return out.model_dump(), text
	if isinstance(out, dict):
		return out, text
	if text:
		try:
			parsed = json.loads(text)
			return (parsed if isinstance(parsed, dict) else None), text
		except ValueError:
			pass
	return None, text


async def process_url(index: int, url: str, context, browser, tools, llm: str, args) -> dict:
	from browser_use import Agent

	started = time.monotonic()
	record: dict[str, Any] = {
		'index': index, 'url': url, 'platform': None, 'platform_markers': [], 'cloudflare': False,
		'cloudflare_markers': [], 'status': None, 'agent_success': None, 'agent_status': None, 'error': None,
		'final_result': None, 'agent_report': None, 'cart': None, 'checkout_url': None, 'checkout_form_fields': [],
		'screenshot': None, 'steps': None, 'cost_usd': None, 'duration_s': None,
	}
	STATE['current_url'] = url
	STATE['sites'] = [url]

	info = await probe(context, url)
	STATE['sites'] = sorted({url, info['final_url']})
	cf_blocked, cf_markers = detect_cloudflare(info['signals'], info['status'], info['server'], info.get('cookies'))
	platform, p_markers = detect_platform(info['signals'], cart_found='mage-cache-storage' in
										  ((info['signals'] or {}).get('ls_keys') or []))
	record.update(final_url=info['final_url'], http_status=info['status'], cloudflare=cf_blocked,
				  cloudflare_markers=cf_markers, platform=platform, platform_markers=p_markers)
	log.info('[%d] %s -> %s, HTTP %s, platform %s%s', index, url, info['final_url'], info['status'], platform,
			 ', CLOUDFLARE BLOCKED' if cf_blocked else '')

	if info['error']:  # the probe clears it when the page loaded after all
		record.update(status='unreachable', error=info['error'], cart=summarize_cart(None))
	elif cf_blocked:
		# Recorded, not fought: the agent would only burn its step budget on a CAPTCHA it cannot solve.
		record.update(status='blocked_cloudflare', cart=summarize_cart(None),
					  error='Cloudflare challenge: ' + '; '.join(cf_markers))
	else:
		result = None
		steps, cost = 0, 0.0
		try:
			for attempt in (1, 2):
				task = build_task(info['final_url']) + (RESUME_NOTE if attempt == 2 else '')
				agent = Agent(task=task, llm=llm, browser=browser, tools=tools,
							  output_model_schema=AgentReport, use_vision=False, judge=False)
				result = await agent.run(max_steps=args.max_steps, timeout=args.timeout)
				steps, cost = steps + (result.steps or 0), cost + (result.cost_usd or 0)
				if result.status != 'error':
					break
				log.warning('[%d] agent run %d ended with an error: %s', index, attempt, result.error)
		except Exception as e:  # noqa: BLE001 - one URL's failure must not stop the batch
			record['error'] = f'{type(e).__name__}: {str(e).splitlines()[0] if str(e) else e!r}'
			log.error('[%d] agent failed: %s', index, record['error'])
		if result is not None:
			report, text = _report_dict(result)
			record.update(agent_status=result.status, agent_success=result.is_successful(), final_result=text,
						  agent_report=report, steps=steps, cost_usd=round(cost, 6),
						  error=record['error'] or result.error)

		# Ground truth, independent of what the agent said.
		pages = [p.url for p in await _cdp_pages() if p.url.startswith('http')]
		STATE['sites'] = sorted(set(STATE['sites']) | {p for p in pages if same_site(p, STATE['sites'])})
		cart = {**await read_cart(), 'source': 'mage-cache-storage'}
		if cart['found'] and not cart['in_cart']:
			server = await read_server_cart()
			if server['in_cart']:
				cart = {**cart, **server, 'source': '/customer/section/load'}
		signals = await read_signals(STATE['sites'])
		if signals:
			found_any = cart['found']
			names = {m for s in signals for m in detect_platform(s, found_any)[1]}
			names.update(p_markers)
			ordered = [n for n in PLATFORM_ORDER if n in names]
			if ordered:
				record.update(platform=ordered[0], platform_markers=ordered)
			for s in signals:  # a challenge that appeared during the run
				b, m = detect_cloudflare(s)
				if b:
					record['cloudflare'] = True
					record['cloudflare_markers'] = sorted(set(record['cloudflare_markers']) | set(m))
		agent_platform = ((record['agent_report'] or {}).get('platform') or '').strip().lower()
		if record['platform'] == 'unknown' and agent_platform and agent_platform not in ('unknown', 'other', 'none'):
			record['platform'] = f'{agent_platform} (agent)'  # only the agent saw it; marked as such
		record['cart'] = cart

		if cart['in_cart']:
			shot, page_url, fields = await screenshot_checkout(STATE['sites'],
																screenshot_path(args.screenshot_dir, index, url))
			record.update(screenshot=shot, checkout_url=page_url, checkout_form_fields=fields)
		record['status'] = classify(record['cloudflare'], record['platform'], cart, record['screenshot'],
									record['checkout_form_fields'], http_status=record.get('http_status'))
	record['duration_s'] = round(time.monotonic() - started, 1)
	log.info('[%d] %s: status=%s in_cart=%s screenshot=%s (%.0fs)', index, url, record['status'],
			 (record['cart'] or {}).get('in_cart'), record['screenshot'], record['duration_s'])
	return record


def write_results(path: str | Path, records: list[dict], meta: dict) -> None:
	path = Path(path)
	path.parent.mkdir(parents=True, exist_ok=True)
	tmp = path.with_suffix(path.suffix + '.part')
	summary: dict[str, int] = {}
	for r in records:
		summary[r['status']] = summary.get(r['status'], 0) + 1
	tmp.write_text(json.dumps({**meta, 'summary': summary, 'results': records}, indent=2, ensure_ascii=False,
							  default=str), encoding='utf-8')
	os.replace(tmp, path)


class BrowserSession:
	"""Our Chromium + the Browser-Use handle on it. restart() brings both back when the browser died or its window
	was closed mid-run, so the remaining URLs still run (same profile: cookies survive)."""

	def __init__(self, args):
		self.args = args
		self.temp_profile = None
		self.profile_dir = args.profile_dir
		if not self.profile_dir:
			self.temp_profile = self.profile_dir = tempfile.mkdtemp(prefix='magento-agent-profile-')
		self.pw = self.context = self.browser = None
		self.closed = False

	async def start(self):
		from browser_use import Browser
		from playwright.async_api import async_playwright

		if self.pw is None:
			self.pw = await async_playwright().start()
		port = self.args.cdp_port or free_port()
		self.closed = False
		self.context = await launch_browser(self.pw, self.args, self.profile_dir, port)
		self.context.on('close', lambda *_: setattr(self, 'closed', True))
		STATE.update(pw=self.pw, cdp_url=f'http://127.0.0.1:{port}', cdp_browser=None)
		self.browser = Browser(cdp_url=STATE['cdp_url'], keep_alive=True)  # one browser across the agents

	async def alive(self) -> bool:
		if self.context is None or self.closed:
			return False
		try:
			await asyncio.to_thread(urllib.request.urlopen, STATE['cdp_url'] + '/json/version', None, 3)
			return True
		except (urllib.error.URLError, OSError):
			return False

	async def _stop_browser(self):
		if self.browser is not None:
			try:
				await self.browser.stop()
			except Exception as e:  # noqa: BLE001
				log.debug('browser-use stop: %s', e)
			self.browser = None
		if STATE.get('cdp_browser') is not None:
			try:
				await STATE['cdp_browser'].close()  # only disconnects
			except Exception:  # noqa: BLE001
				pass
			STATE['cdp_browser'] = None
		if self.context is not None:
			try:
				await self.context.close()  # this closes the Chromium we launched
			except Exception:  # noqa: BLE001
				pass
			self.context = None

	async def restart(self):
		await self._stop_browser()
		for name in ('SingletonLock', 'SingletonSocket', 'SingletonCookie'):  # left behind by a killed Chromium
			try:
				os.remove(os.path.join(self.profile_dir, name))
			except OSError:
				pass
		await self.start()

	async def close(self):
		await self._stop_browser()
		if self.pw is not None:
			await self.pw.stop()
		if self.temp_profile:
			shutil.rmtree(self.temp_profile, ignore_errors=True)
		STATE.update(pw=None, cdp_url=None, cdp_browser=None)


async def run(args) -> int:
	urls = read_urls(args.urls)
	if not urls:
		log.error('%s has no URLs', args.urls)
		return 2
	llm, provider = choose_llm(args.llm, args.model)
	if args.api_key:
		os.environ[PROVIDERS[provider][0] if provider in PROVIDERS else 'OPENAI_API_KEY'] = args.api_key
	log.info('LLM %s; %d URL(s) from %s', llm, len(urls), args.urls)

	records: list[dict] = []
	meta = {'started_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'llm': llm, 'urls_file': str(args.urls)}
	session = BrowserSession(args)
	try:
		await session.start()
		tools = make_tools()
		for i, url in enumerate(urls, 1):
			if not await session.alive():
				# The window was closed or Chromium died: a fresh one (same profile) for the remaining URLs.
				log.warning('[%d] the browser is gone; launching it again', i)
				await session.restart()
			try:
				record = await process_url(i, url, session.context, session.browser, tools, llm, args)
			except Exception as e:  # noqa: BLE001
				gone = not await session.alive()
				log.error('[%d] %s failed: %s', i, url, 'the browser was closed' if gone else e,
						  exc_info=not gone)
				record = {'index': i, 'url': url, 'status': 'browser_closed' if gone else 'error',
						  'error': ('the browser was closed or crashed during this URL' if gone
									else f'{type(e).__name__}: {e}'),
						  'platform': None, 'cloudflare': False, 'agent_success': None, 'final_result': None,
						  'cart': None, 'screenshot': None}
			records.append(record)
			write_results(args.output, records, meta)  # after every URL: a crash keeps what is done
			if args.stop_on_success and (record.get('cart') or {}).get('in_cart'):
				log.info('--stop-on-success: verified cart on %s, stopping', url)
				break
	finally:
		await session.close()

	meta['finished_at'] = time.strftime('%Y-%m-%dT%H:%M:%S%z')
	write_results(args.output, records, meta)
	counts = {}
	for r in records:
		counts[r['status']] = counts.get(r['status'], 0) + 1
	log.info('done: %s -> %s', ', '.join(f'{k} {v}' for k, v in sorted(counts.items())), args.output)
	return 0


# ------------------------------------------------------------------------------------------------- CLI


def _env_bool(name: str) -> bool:
	return os.environ.get(name, '').strip().lower() in ('1', 'true', 'yes', 'on')


def build_parser() -> argparse.ArgumentParser:
	e = os.environ.get
	p = argparse.ArgumentParser(description='AI browser agent: add a product to the cart and capture the checkout '
											'form. Options also read MAGENTO_* environment variables.')
	p.add_argument('--env-file', default='.env', help='dotenv file with the API key (default: .env)')
	p.add_argument('--urls', default=e('MAGENTO_URLS', DEFAULT_URLS), help='text file, one URL or domain per line')
	p.add_argument('--llm', default=e('MAGENTO_LLM', 'auto'), choices=['auto', *PROVIDERS],
				   help='LLM provider; auto: DEEPSEEK_API_KEY first, then OPENROUTER_API_KEY, OPENAI_API_KEY, ...')
	p.add_argument('--model', default=e('MAGENTO_MODEL'),
				   help='model name (deepseek-flash, deepseek/deepseek-v4-flash, ...) or a full "provider:model"')
	p.add_argument('--api-key', default=e('MAGENTO_API_KEY'), help='API key for the chosen --llm (prefer .env)')
	p.add_argument('--cdp-port', type=int, default=int(e('MAGENTO_CDP_PORT', '0')),
				   help='remote-debugging port (default: a free one)')
	p.add_argument('--profile-dir', default=e('MAGENTO_PROFILE_DIR'),
				   help='persistent Chromium profile (default: a temporary one, removed afterwards)')
	p.add_argument('--channel', default=e('MAGENTO_CHANNEL'), choices=[None, 'chrome', 'msedge', 'chrome-beta',
																		'msedge-beta', 'chromium'],
				   help="use an installed browser instead of Playwright's Chromium")
	p.add_argument('--executable-path', default=e('MAGENTO_EXECUTABLE_PATH'), help='path to a Chrome/Chromium binary')
	p.add_argument('--headless', action='store_true', default=_env_bool('MAGENTO_HEADLESS'),
				   help='no window (shops and Cloudflare block headless browsers more often)')
	p.add_argument('--proxy', default=e('MAGENTO_PROXY'), help='scheme://[user:pass@]host[:port]')
	p.add_argument('--user-agent', default=e('MAGENTO_USER_AGENT'), help='user agent string')
	p.add_argument('--viewport', default=e('MAGENTO_VIEWPORT'), help='WIDTHxHEIGHT (default: 1440x900)')
	p.add_argument('--locale', default=e('MAGENTO_LOCALE', DEFAULT_LOCALE), help='browser locale (default: de-DE)')
	p.add_argument('--cookies', default=e('MAGENTO_COOKIES'), help='JSON file with cookies to load')
	p.add_argument('--stealth-js', default=e('MAGENTO_STEALTH_JS'), help='extra init script to inject')
	p.add_argument('--no-stealth', action='store_true', default=_env_bool('MAGENTO_NO_STEALTH'),
				   help='do not hide navigator.webdriver & co.')
	p.add_argument('--max-steps', type=int, default=int(e('MAGENTO_MAX_STEPS', str(DEFAULT_MAX_STEPS))),
				   help=f'agent steps (model requests) per URL (default: {DEFAULT_MAX_STEPS})')
	p.add_argument('--timeout', type=float, default=float(e('MAGENTO_TIMEOUT', str(DEFAULT_TIMEOUT_S))),
				   help=f'seconds per URL (default: {DEFAULT_TIMEOUT_S})')
	p.add_argument('--stop-on-success', action='store_true', default=_env_bool('MAGENTO_STOP_ON_SUCCESS'),
				   help='stop after the first verified cart (default: process all URLs)')
	p.add_argument('--screenshot-dir', default=e('MAGENTO_SCREENSHOT_DIR', DEFAULT_SCREENSHOT_DIR))
	p.add_argument('--output', default=e('MAGENTO_OUTPUT', DEFAULT_OUTPUT), help='results JSON file')
	p.add_argument('-v', '--verbose', action='store_true', help='debug logging')
	return p


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
	"""Load the .env file first (a small pre-parse of --env-file), so env-var defaults see it."""
	from dotenv import load_dotenv

	pre = argparse.ArgumentParser(add_help=False)
	pre.add_argument('--env-file', default='.env')
	pre_args, _ = pre.parse_known_args(argv)
	if pre_args.env_file and Path(pre_args.env_file).is_file():
		load_dotenv(pre_args.env_file, override=False)
	return build_parser().parse_args(argv)


def main(argv: list[str] | None = None) -> int:
	args = parse_args(argv)
	logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
						format='%(asctime)s %(levelname)-7s %(name)s: %(message)s', datefmt='%H:%M:%S')
	for noisy in ('httpx', 'httpcore', 'openai', 'asyncio'):
		logging.getLogger(noisy).setLevel(logging.WARNING)
	try:
		return asyncio.run(run(args))
	except (ValueError, FileNotFoundError) as e:
		log.error('%s', e)
		return 2
	except KeyboardInterrupt:
		log.warning('interrupted')
		return 130


if __name__ == '__main__':
	sys.exit(main())
