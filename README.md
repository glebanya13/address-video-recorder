# Address-Entry Videos on Magento Checkouts (QWFV extension)

**Internship Task 5.** For every company without a video: complete the postal address (Impressum, Task 3), put a
product into the cart and open the checkout (Task 4), record the address entry with the QWFV extension helping, upload
the video (Task 1) and update the database. The order is never placed.

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
cp .env.example .env                    # DB_PASSWORD; DEEPSEEK_API_KEY for missing addresses
```

**Extension:** download <https://download.qaddress.com/test/qwfv-integration-chrome-extension-1.0.0.zip> and unzip it to
`extensions/qwfv-integration-chrome-extension-1.0.0/` (the folder that contains `manifest.json`). It is not part of this
repository.

```bash
docker compose up --build -d            # web + PostgreSQL (or point DB_* and QWFV_SERVER at an existing Task 1 server)
curl -F "file=@companies.csv" http://127.0.0.1:8000/upload_companies
python capture_address_video.py
```

A Chromium window opens; leave it alone while it records. Port 5432 taken? Set `DB_PORT` in `.env`.

## Files

| File | Contents |
|---|---|
| `capture_address_video.py` | Selection, Impressum fallback, cart, checkout, recording, upload, results |
| `address_entry.py` | The recorded scenario and the suggestion detector |
| `magento_cart_agent.py` | Task 4: consent banners, probe, cart check, optional agent |
| `impressum.py`, `enrich_companies.py`, `web_service.py`, Docker files | Tasks 1 and 3 (db port published, `requirements-web.txt`) |
| `video_client.py` | `UploadVideo` |
| `sample_run/results.json` | Results of the sample run below |
| `requirements.txt` / `-agent` / `-dev` / `-web` | the tool / plus Browser-Use (3.11+) / plus pytest / the Docker image |

## The browser

Playwright's own Chromium, headed, `launch_persistent_context(profile, --load-extension=...)`. The profile is
`.chrome-profile` (`--profile-dir`); delete it for a clean start. Chrome and Edge no longer side-load extensions.

What the extension (1.0.0) turned out to do, read from its code and seen live:

- **It has no service worker**, only a content script, so "a `chrome-extension://` service worker is present" cannot hold
  for this version. The tool checks for a worker and otherwise takes the id from the `chrome-extension://` stylesheets the
  extension puts into the page (`extension_id` in the results).
- It handles Magento's `form.form-shipping-address` on any site, and a few demo shops. Other platforms are
  `platform_mismatch`.
- It looks for the form five times in 10 s, then gives up. Where the checkout renders later, the tool runs **the
  extension's own unchanged script** again in its isolated world (`extension_rerun: true`).
- It sends country, region, postcode, city, street and a random session id to `apps.qaddress.com`.
- It writes "Str." for "Straße", and may leave a blank after the street.

## The recording

Starts when the form is visible, uncovered and taken over by the extension: `page.screencast` (VP9, 1280x720) with
`show_actions(cursor="pointer")`, outlines, and a ripple on every real mouse click.

1. Country = Deutschland, read back.
2. Postcode: click, type. A value left by the shop is replaced.
3. City: wait up to 5 s for the autofill. A city other than the one in the DB does not count.
4. Otherwise the city letter by letter, 500-700 ms after each, and a mouse click on the suggestion.
5. Street the same way. Names are compared without case, with ß = ss, ü = ue and Straße = Strasse = Str.
6. House number: its own field when the label says so, otherwise after the street with exactly one blank.

The fields are read back; a wrong value is an error and nothing is uploaded. The REST call that places a Magento order is
blocked in the browser as well. `SUGGESTION_SELECTORS` in `address_entry.py` configures the list.

## Address and database

A company is selected when it has no `videos` row with a `video_url`. Only empty address columns are written. An address
that stays incomplete sets `status = 3`. After the upload `status = 0`.

| Result status | Meaning |
|---|---|
| `recorded` | recorded and uploaded |
| `address_incomplete` | no complete address, also not from the Impressum |
| `platform_mismatch`, `blocked_cloudflare`, `unreachable`, `no_website` | this shop cannot be recorded |
| `not_added`, `no_checkout_form`, `form_covered` | cart or checkout not reached |
| `extension_not_loaded`, `extension_not_attached`, `no_suggestions` | the extension did not help; not uploaded |
| `error` | unexpected; the batch continues |

## Options

`--company`, `--limit`, `--extension-dir`, `--profile-dir`, `--server`, `--video-dir`, `--width`, `--height`,
`--stop-on-first`, `--agent-fallback`, `--env-file`, `--output`. Environment: `DB_*`, `QWFV_*`, `DEEPSEEK_*`.

The cart is filled by plain Playwright. `--agent-fallback` lets Task 4's agent try when that fails
(`requirements-agent.txt`, Python 3.11+); this option has not been run live.

## Sample run (1 Dec 2026, macOS, slow VPN)

| Company | Address | Result | City | Street | House number |
|---|---|---|---|---|---|
| nutrimmun GmbH | Impressum | `recorded`, 18.5 s | autofilled | picked after 4 letters | separate field |
| Rupp Landhandel GmbH | Impressum | `recorded`, 21.7 s | **not autofilled**: by letters, picked | after 1 letter | after the street |
| schmuckshopping.de | Impressum | `recorded`, 15.5 s | autofilled | after 2 letters | after the street |
| raumluft-shop.de | Impressum | `recorded`, 16.1 s | autofilled | after 2 letters | after the street |
| Lampenwelt GmbH | Impressum | run 1 `no_checkout_form`, run 2 `recorded` | autofilled | after 1 letter | after the street |
| Barolo & Champagne GbR | Impressum | `platform_mismatch` (Shopware) | | | |
| Semilac | Impressum page: HTTP 403 | `address_incomplete`, status 3 | | | |

- The addresses were read from the Impressum in an earlier run, so `address_source` in `sample_run/results.json` is `DB`.
- All five recordings needed the extension's script to be run again, because every checkout took longer than its 10 s.
- Lampenwelt's checkout is slow and sometimes stays empty; the next run takes only companies without a video.
- The frames of all five videos were looked at: cursor, click rings, suggestion list, name and e-mail empty. No order was
  placed. Checked on macOS only; DeepSeek was reached through OpenRouter, not api.deepseek.com.
- Company names of the shops without a known legal name are their domains.

## Tests

```bash
pip install -r requirements-dev.txt && pytest
```

31 tests.

The scenario on a local form that imitates the extension, the address rules, the SQL (rolled back; skipped without
PostgreSQL) and the re-run of an extension script. No shop, no LLM.
