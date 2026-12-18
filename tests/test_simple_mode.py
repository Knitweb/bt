"""Simple view and live node feed on the trade page (#84)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from .test_mesh_status import JARGON

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
APP = (ROOT / "docs" / "app.js").read_text(encoding="utf-8")
SIMPLE = (ROOT / "docs" / "simple-mode.js").read_text(encoding="utf-8")


def _texts() -> dict[str, dict[str, str]]:
    script = f"require({json.dumps(str(ROOT / 'docs' / 'simple-mode.js'))}); console.log(JSON.stringify(globalThis.BTSimpleMode.TEXT));"
    return json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)


def test_page_polls_a_same_origin_node_and_falls_back_to_its_own_counts():
    assert 'fetch("status", {' in APP and 'cache: "no-store"' in APP
    assert "const NODE_POLL_MS = 3000;" in APP
    assert 'const LOCAL_HOSTS = ["127.0.0.1", "localhost", "[::1]"];' in APP
    assert "if (LOCAL_HOSTS.includes(location.hostname))" in APP
    assert "Object.entries(BTMeshStatus.FIELDS)" in APP  # only known fields, typed
    assert "const lines = state.node ? BTMeshStatus.describe(state.node, lang) : own;" in APP
    assert "http://" not in APP  # no fixed node address: same origin only


def test_simple_view_is_a_stored_toggle_and_expert_is_the_default():
    assert '<input id="simpleToggle" type="checkbox" />' in HTML
    assert '<select id="langSelect"' in HTML
    assert 'const PREFS = { lang: "bt.lang", simple: "bt.simple" };' in APP
    assert 'readPref(PREFS.simple) === "1" ? "simple" : "expert"' in APP
    assert HTML.index('src="./mesh-status.js"') < HTML.index('src="./simple-mode.js"') < HTML.index('src="./app.js"')
    for panel in ('class="proof-panel expert-only"', 'class="sovereign-panel expert-only"'):
        assert panel in HTML
    assert '<button type="submit" data-plain="confirm_order">Sign Order</button>' in HTML


def test_every_plain_label_used_by_the_page_exists():
    keys = set(re.findall(r'data-plain="(\w+)"', HTML)) | set(re.findall(r'plain\("(\w+)"', APP))
    assert {"confirm_order", "device", "you", "deal", "practice"} <= keys
    for key in keys:
        assert re.search(rf"\b{key}: \"", SIMPLE), key


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_plain_labels_exist_in_both_languages_without_jargon():
    texts = _texts()
    assert set(texts) == {"en", "nl"} and set(texts["en"]) == set(texts["nl"])
    assert (texts["en"]["confirm_order"], texts["nl"]["confirm_order"]) == ("Confirm order", "Order bevestigen")
    for lang, strings in texts.items():
        for key, text in strings.items():
            assert not [word for word in (*JARGON, "peer", "dry-run", "escrow") if word in text.lower()], (lang, key, text)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_device_names_replace_ids_and_unknown_languages_fall_back_to_english():
    script = (
        f"require({json.dumps(str(ROOT / 'docs' / 'simple-mode.js'))});"
        "const t = globalThis.BTSimpleMode.text;"
        "console.log(JSON.stringify([t('device', 'nl', {n: 1}), t('device', 'en', {n: 2}), t('confirm_order', 'xx'), t('you', 'nl')]));"
    )
    output = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
    assert json.loads(output) == ["Apparaat 1", "Device 2", "Confirm order", "Jij"]
