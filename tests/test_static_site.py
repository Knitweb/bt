from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def read_doc(path: str) -> str:
    return (ROOT / "docs" / path).read_text(encoding="utf-8")


def test_homepage_links_exchange_memorials() -> None:
    html = read_doc("index.html")

    assert './memorials/' in html
    assert "Exchange memorials" in html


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
