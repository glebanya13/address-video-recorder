"""Company selection and the Impressum fallback. DB tests need PostgreSQL (docker compose up) and roll everything back."""
import argparse

import pytest

import capture_address_video as c

ROW = {"id": 1, "company_name": "X", "postcode": "1", "city": "a", "street": "b", "house_no": "2"}


def test_missing():
    assert c.missing(ROW) == [] and c.missing(dict(ROW, city=None, house_no=" ")) == ["city", "house_no"]


def test_address_from_raw_splits_the_house_number():
    raw = {"postal_address": {"street": "Am Mittelhafen 56", "house_no": None, "postcode": "48155", "city": "Münster"}}
    assert c.address_from_raw(raw) == {"postcode": "48155", "city": "Münster", "street": "Am Mittelhafen",
                                       "house_no": "56"}
    assert c.address_from_raw(None)["street"] is None


def test_complete_address_needs_no_impressum():
    assert c.ensure_address(ROW) == (ROW, "DB")


def test_incomplete_address_is_marked_3(monkeypatch):
    import enrich_companies
    import impressum
    calls = []
    monkeypatch.setattr(enrich_companies, "process_row", lambda *a: impressum.Status.NO_IMPRESSUM_LINK_FOUND)
    monkeypatch.setattr(c, "db", lambda sql, params=(), one=False: calls.append((sql, params)))
    with pytest.raises(c.Skip) as e:
        c.ensure_address(dict(ROW, city=""))
    assert e.value.status == "address_incomplete" and calls == [(c.SET_STATUS, (3, 1))]


def test_env_file_before_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("QWFV_SERVER", raising=False)
    f = tmp_path / "e"
    f.write_text("QWFV_SERVER=http://x:1\n")
    assert c.parse_args(["--env-file", str(f)]).server == "http://x:1"
    monkeypatch.delenv("QWFV_SERVER", raising=False)


def test_missing_extension_is_a_clear_error(tmp_path):
    import asyncio
    with pytest.raises(FileNotFoundError, match="manifest.json"):
        asyncio.run(c.launch(None, argparse.Namespace(extension_dir=str(tmp_path))))


@pytest.fixture
def cur():
    import psycopg2
    import web_service as ws
    try:
        conn = ws._connect(ws.db_settings())
    except psycopg2.OperationalError:
        pytest.skip("PostgreSQL is not running")
    with conn.cursor() as cursor:
        cursor.execute(ws.SCHEMA)
        cursor.execute("INSERT INTO companies (company_name, city) VALUES ('T5 a', 'Alt'), ('T5 b', NULL), ('T5 c', '') "
                       "RETURNING id")
        yield cursor
    conn.rollback()
    conn.close()


def test_select_skips_companies_with_a_video(cur):
    cur.execute("INSERT INTO videos (company_name, file_path, video_url) VALUES ('T5 a', 'f', 'http://v'), "
                "('T5 b', 'f', '')")
    cur.execute(c.SELECT, {"company": None, "limit": None})
    names = [r["company_name"] for r in cur.fetchall() if r["company_name"].startswith("T5")]
    assert names == ["T5 b", "T5 c"]                        # an empty video_url is no video
    cur.execute(c.SELECT, {"company": "T5 a", "limit": None})
    assert cur.fetchall() == []


def test_fill_never_overwrites(cur):
    for name, city in (("T5 a", "Alt"), ("T5 b", "Neu"), ("T5 c", "Neu")):
        cur.execute("SELECT id FROM companies WHERE company_name = %s", (name,))
        cur.execute(c.FILL_ADDRESS, {"postcode": "1", "city": "Neu", "street": "s", "house_no": "2",
                                     "id": cur.fetchone()["id"]})
        row = cur.fetchone()
        assert row["city"] == city and row["street"] == "s"


def test_extension_script_is_rerun_on_a_form_that_came_late(tmp_path):
    """A stand-in extension that looks once and gives up, like QWFV after 10 s. Headed Chromium."""
    import asyncio
    ext = tmp_path / "ext"
    ext.mkdir()
    (ext / "manifest.json").write_text('{"manifest_version":3,"name":"t","version":"1","content_scripts":'
                                       '[{"matches":["<all_urls>"],"js":["c.js"]}]}')
    (ext / "c.js").write_text("{const e=document.querySelector('#late');"
                              "if(e&&chrome.runtime.id)e.setAttribute('qautocomplete','on');}")
    args = c.parse_args(["--extension-dir", str(ext), "--profile-dir", str(tmp_path / "p")])

    async def go():
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<body></body>")

            def log_message(self, *a):
                pass
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            ctx = await c.launch(pw, args)
            page = await ctx.new_page()
            await page.goto(f"http://127.0.0.1:{srv.server_port}/")
            await asyncio.sleep(1)
            await page.evaluate("document.body.innerHTML = '<input id=late>'")
            before = await page.get_attribute("#late", "qautocomplete")
            ok = await c.rerun_extension(ctx, page, args)
            after = await page.get_attribute("#late", "qautocomplete")
            await ctx.close()
        srv.shutdown()
        return before, ok, after
    assert asyncio.run(go()) == (None, True, "on")
