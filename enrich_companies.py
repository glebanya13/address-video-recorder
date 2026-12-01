"""Read companies from PostgreSQL, open each website, extract the Impressum.

    python enrich_companies.py [--company "nutrimmun GmbH"] [--limit N] [--status 0]
    python enrich_companies.py --url https://nutrimmun.de --company "nutrimmun GmbH"

The database is the same one as Internship Task 1 (DB_HOST, DB_PORT, DB_NAME, DB_USER,
DB_PASSWORD). The DeepSeek key is read from DEEPSEEK_API_KEY or from ./.env and is
never written to the database or the logs.

By default only rows that are not yet OK are processed (status IS NULL OR status <> 0).
--status N processes exactly that status, so --status 0 re-runs the successful ones.
--dry-run fetches and prints the text that would be sent, and does not call the API
and does not write the row. --url does the same for a single page and does not need
the database.
"""

import argparse
import json
import logging
import os
import sys
import time

import psycopg2.extras
import requests

import impressum
from web_service import _connect, db_settings, init_db

log = logging.getLogger("enrich_companies")

SELECT = """
SELECT id, company_name, web
FROM companies
WHERE {where}
ORDER BY id
{limit}
"""

UPDATE_OK = """
UPDATE companies SET
    status             = %s,
    impressum_url      = %s,
    legal_name         = %s,
    postal_address     = %s,
    handelsregister    = %s,
    vat_number         = %s,
    phone              = %s,
    email              = %s,
    responsible_person = %s,
    raw_json           = %s,
    updated_at         = NOW()
WHERE id = %s
"""

UPDATE_STATUS = """
UPDATE companies SET
    status        = %s,
    impressum_url = COALESCE(%s, impressum_url),
    updated_at    = NOW()
WHERE id = %s
"""


def load_env_file(path):
    """Fill in variables that are not already set. Existing environment wins."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def fetch(session, url):
    """GET with two retries. A single dropped TLS handshake should not become status 4."""
    last = None
    for attempt in range(3):
        try:
            response = session.get(url, timeout=impressum.REQUEST_TIMEOUT, allow_redirects=True)
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            last = exc
            if attempt < 2:
                time.sleep(1 + attempt)
    raise last


def select_companies(cur, company, status, limit):
    where = []
    params = []
    if company:
        where.append("company_name = %s")
        params.append(company)
    if status is None:
        where.append("(status IS NULL OR status <> 0)")
    else:
        where.append("status IS NOT DISTINCT FROM %s")
        params.append(status)
    limit_sql = ""
    if limit is not None:
        limit_sql = "LIMIT %s"
        params.append(limit)
    cur.execute(SELECT.format(where=" AND ".join(where), limit=limit_sql), params)
    return cur.fetchall()


def write_status(company_id, status, impressum_url=None):
    conn = _connect(db_settings())
    try:
        with conn, conn.cursor() as cur:
            cur.execute(UPDATE_STATUS, (int(status), impressum_url, company_id))
    finally:
        conn.close()


def write_extraction(company_id, impressum_url, extracted):
    conn = _connect(db_settings())
    try:
        with conn, conn.cursor() as cur:
            cur.execute(UPDATE_OK, (
                extracted["status"], impressum_url, extracted["legal_name"],
                extracted["postal_address"], extracted["handelsregister"],
                extracted["vat_number"], extracted["phone"], extracted["email"],
                extracted["responsible_person"],
                psycopg2.extras.Json(extracted["raw_json"]), company_id,
            ))
    finally:
        conn.close()


def prepare_page(session, web, company_name, pause):
    """Fetch the home page and the Impressum. Returns a result dict.

    On a transport failure the dict has status ERROR. When the link is missing,
    status is NO_IMPRESSUM_LINK_FOUND. Otherwise it carries the optimized text.
    """
    url = impressum.normalize_url(web)
    if not url:
        log.info("%s: no website", company_name)
        return {"status": impressum.Status.NO_WEBSITE, "impressum_url": None}
    try:
        home = fetch(session, url)
    except requests.RequestException as exc:
        log.warning("%s: home page failed (%s): %s", company_name, url, exc)
        return {"status": impressum.Status.ERROR, "impressum_url": None}
    impressum_url = impressum.find_impressum_url(home.text, home.url)
    if not impressum_url:
        log.info("%s: no Impressum/Imprint link on %s", company_name, home.url)
        return {"status": impressum.Status.NO_IMPRESSUM_LINK_FOUND, "impressum_url": None,
                "home_url": home.url}
    time.sleep(pause)
    try:
        page = fetch(session, impressum_url)
    except requests.RequestException as exc:
        log.warning("%s: Impressum page failed (%s): %s", company_name, impressum_url, exc)
        return {"status": impressum.Status.ERROR, "impressum_url": impressum_url}
    text = impressum.visible_text(page.text)
    optimized, info = impressum.optimize_text(text)
    log.info("%s: %d chars (~%d tokens) -> %d chars (~%d tokens) via %s  %s",
             company_name, info["before_chars"], info["before_tokens"],
             info["after_chars"], info["after_tokens"], info["strategy"], page.url)
    return {"status": None, "impressum_url": page.url, "text": optimized, "info": info,
            "home_url": home.url}


def api_settings():
    return {
        "api_key": os.environ.get("DEEPSEEK_API_KEY", ""),
        "model": os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"),
        "base_url": os.environ.get("DEEPSEEK_BASE_URL", impressum.DEEPSEEK_URL),
    }


def process_row(session, row, api_key, model, base_url, pause, dry_run):
    prepared = prepare_page(session, row["web"], row["company_name"], pause)
    if prepared["status"] is not None:
        if not dry_run:
            write_status(row["id"], prepared["status"], prepared.get("impressum_url"))
        return prepared["status"]
    if dry_run:
        print(f"\n----- {row['company_name']}  {prepared['impressum_url']} -----")
        print(prepared["text"])
        return None
    try:
        payload = impressum.deepseek_extract(prepared["text"], api_key=api_key, model=model,
                                              session=session, base_url=base_url)
    except impressum.DeepSeekError as exc:
        log.warning("%s: DeepSeek failed: %s", row["company_name"], exc)
        write_status(row["id"], impressum.Status.ERROR, prepared["impressum_url"])
        return impressum.Status.ERROR
    extracted = impressum.normalize_extraction(payload, row["company_name"])
    write_extraction(row["id"], prepared["impressum_url"], extracted)
    log.info("%s: %s  %s", row["company_name"],
             impressum.Status(extracted["status"]).name, extracted["postal_address"])
    return impressum.Status(extracted["status"])


def run_url(url, company_name, pause, dry_run):
    """Fetch one home page. With a key and without --dry-run, also call the model."""
    session = requests.Session()
    session.headers["User-Agent"] = impressum.USER_AGENT
    prepared = prepare_page(session, url, company_name or url, pause)
    if not prepared.get("text"):
        log.error("nothing to print: %s", prepared["status"].name)
        return 1
    settings = api_settings()
    if dry_run or not settings["api_key"]:
        print(f"\n----- {company_name or url}  {prepared['impressum_url']} -----")
        print(prepared["text"])
        if not settings["api_key"]:
            log.info("DEEPSEEK_API_KEY is not set; printed the text only")
        return 0
    try:
        payload = impressum.deepseek_extract(
            prepared["text"], api_key=settings["api_key"], model=settings["model"],
            session=session, base_url=settings["base_url"])
    except impressum.DeepSeekError as exc:
        log.error("%s: %s", company_name or url, exc)
        return 1
    extracted = impressum.normalize_extraction(payload, company_name or url)
    extracted["impressum_url"] = prepared["impressum_url"]
    print(json.dumps(extracted, ensure_ascii=False, indent=2))
    log.info("%s: %s  %s", company_name or url,
             impressum.Status(extracted["status"]).name, extracted["postal_address"])
    return 0


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Extract Impressum data into PostgreSQL.")
    parser.add_argument("--company", help="only this company_name")
    parser.add_argument("--limit", type=int, help="process at most N rows")
    parser.add_argument("--status", type=int,
                        help="only rows with this status (default: not yet OK)")
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch and print the optimized text; do not call DeepSeek")
    parser.add_argument("--url", help="fetch this one home page and print the text; no database")
    parser.add_argument("--pause", type=float, default=0.4,
                        help="seconds to wait between the home page and the Impressum (default 0.4)")
    return parser.parse_args(argv)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args(sys.argv[1:] if argv is None else argv)
    here = os.path.dirname(os.path.abspath(__file__))
    load_env_file(os.path.join(here, ".env"))
    if args.url:
        return run_url(args.url, args.company, args.pause, args.dry_run)

    settings = api_settings()
    api_key, model, base_url = settings["api_key"], settings["model"], settings["base_url"]
    if not args.dry_run and not api_key:
        log.error("DEEPSEEK_API_KEY is not set (.env or the environment)")
        return 2
    try:
        init_db(db_settings())
    except RuntimeError as exc:
        log.error("%s", exc)
        return 1

    conn = _connect(db_settings())
    try:
        with conn.cursor() as cur:
            rows = select_companies(cur, args.company, args.status, args.limit)
    finally:
        conn.close()
    if not rows:
        log.info("no companies to process")
        return 0
    session = requests.Session()
    session.headers["User-Agent"] = impressum.USER_AGENT
    counts = {}
    for index, row in enumerate(rows):
        if index:
            time.sleep(args.pause)
        try:
            status = process_row(session, row, api_key, model, base_url, args.pause, args.dry_run)
        except Exception as exc:  # a bug in one row must not stop the batch
            log.exception("%s: %s", row["company_name"], exc)
            if not args.dry_run:
                write_status(row["id"], impressum.Status.ERROR)
            status = impressum.Status.ERROR
        name = status.name if status is not None else "DRY_RUN"
        counts[name] = counts.get(name, 0) + 1
    log.info("done: %s", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
