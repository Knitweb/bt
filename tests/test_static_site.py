from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def read_doc(path: str) -> str:
    return (ROOT / "docs" / path).read_text(encoding="utf-8")


def test_homepage_links_exchange_memorials() -> None:
    html = read_doc("index.html")

    assert './memorials/' in html
    assert "Exchange memorials" in html
    assert './legacy/' in html
    assert "EURBT legacy" in html


def test_exchange_memorial_index_lists_all_exchanges() -> None:
    html = read_doc("memorials/index.html")

    for exchange in ("Intersango", "Cryptsy", "Mt. Gox"):
        assert exchange in html

    for page in ("intersango.html", "cryptsy.html", "mt-gox.html"):
        assert f'./{page}' in html

    assert '<a href="https://web.archive.org/">web.archive.org</a>' in html
    assert "custody must not be" in html


def test_exchange_memorial_pages_embed_wayback_front_pages() -> None:
    expected = {
        "memorials/intersango.html": "https://web.archive.org/web/20120919062939/https://intersango.com/",
        "memorials/cryptsy.html": "https://web.archive.org/web/20131230092121/https://www.cryptsy.com/",
        "memorials/mt-gox.html": "https://web.archive.org/web/20140104155743/https://www.mtgox.com/",
    }

    for page, archive_url in expected.items():
        html = read_doc(page)
        assert archive_url in html
        assert f'src="{archive_url}"' in html
        assert "Wayback front page" in html
        assert "BT lesson" in html
        assert "custod" in html.lower()
        assert "innerHTML" not in html
        assert 'onclick="' not in html
        assert "onclick='" not in html


def test_readme_mentions_exchange_memorials() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "docs/memorials/" in readme
    assert "Intersango, Cryptsy" in readme
    assert "Mt. Gox" in readme
    assert "docs/legacy/" in readme
    assert "EURBT exchange design" in readme


def test_eurbt_legacy_reconstruction_is_evidence_based() -> None:
    html = read_doc("legacy/index.html")

    for phrase in (
        "Original code not found in Git",
        "febuz/EURBT",
        "evidence-based reconstruction",
        "not production source",
        "Start Deal",
        "EUR sent",
        "EUR received",
        "BTC sent",
        "BTC received",
        "AngularJS",
        "PHP server",
        "REST API",
        "OAuth / JWT",
        "ISO-8601 timestamps",
        "translations.xlsx",
    ):
        assert phrase in html

    for table_name in (
        "user",
        "customs",
        "guard",
        "promotor",
        "ip",
        "darth",
        "accountant",
        "wallet",
        "banker",
        "creditor",
        "dealer",
        "exchange",
        "subscription",
        "slut",
        "messenger",
    ):
        assert f"<code>{table_name}</code>" in html

    assert "signed portable orders" in html
    assert "hosted-wallet" in html
    assert "innerHTML" not in html
    assert 'onclick="' not in html
    assert "onclick='" not in html


def test_trade_ui_has_a_plain_language_mesh_status_badge() -> None:
    html = read_doc("index.html")

    assert '<details class="mesh-status" id="meshStatus">' in html
    assert '<span id="meshBadge" class="mesh-line" role="status" aria-live="polite">' in html
    assert '<span class="mesh-icon" aria-hidden="true">' in html
    assert 'id="meshDetails"' in html
    assert 'id="ticketStatus"' in html
    assert html.index('src="./mesh-status.js"') < html.index('src="./app.js"')
    assert "BTMeshStatus.describe" in read_doc("app.js")
