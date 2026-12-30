from pathlib import Path

import pytest
import requests

from scraper import main
from scraper.models import Board

FIX = Path(__file__).parent / "fixtures"
CFG = {"http": {}, "output": {"top_n": 50, "keep_raw": False, "archive_dir": "x"}}
SRC = {"name": "富邦", "mirrors": [{"name": "甲", "host": "a.test"}, {"name": "乙", "host": "b.test"}]}
B = {"url": "https://f.test/Z/x.djhtm?A=D&B=1"}


def _run(monkeypatch, sites, b=B, down=None):
    calls = []

    def fetch(_s, url, _h):
        host = url.split("/")[2]
        calls.append(url)
        r = sites[host]
        if isinstance(r, Exception):
            raise r
        return url.encode()

    def parse(html, _n):
        d = sites[html.split("/")[2]]
        d = d["sell" if "sell" in html else "buy"] if isinstance(d, dict) else d
        return ([] if d == "empty" else ["row"]), [], d

    monkeypatch.setattr(main.fubon, "fetch", fetch)
    monkeypatch.setattr(main.fubon, "parse", parse)
    monkeypatch.setattr(main, "polite_sleep", lambda _c: None)
    board = Board(source="fubon", source_name="富邦", category="foreign", category_name="外資",
                  market="twse", market_name="上市", url=b["url"])
    down = set() if down is None else down
    main._fetch_fubon(None, CFG, SRC, b, board, "2026-12-30", down)
    return board, calls, down


GONE = requests.HTTPError("410")


def test_primary_first(monkeypatch):
    board, calls, _ = _run(monkeypatch, {"f.test": "2026-12-30"})
    assert board.source_name == "富邦" and len(calls) == 1


def test_fallback_keeps_path_and_query(monkeypatch):
    board, _, down = _run(monkeypatch, {"f.test": GONE, "a.test": "2026-12-30"})
    assert (board.source_name, board.url) == ("甲", "https://a.test/Z/x.djhtm?A=D&B=1")
    assert board.source == "fubon" and down == {"f.test"}


def test_down_host_skipped(monkeypatch):
    _, calls, _ = _run(monkeypatch, {"a.test": "2026-12-30"}, down={"f.test"})
    assert len(calls) == 1


def test_stale_site_skipped_but_used_on_holiday(monkeypatch):
    s = {"f.test": GONE, "a.test": "2026-12-29", "b.test": "2026-12-30"}
    assert _run(monkeypatch, s)[0].source_name == "乙"
    s["b.test"] = "2026-12-29"
    board = _run(monkeypatch, s)[0]
    assert (board.source_name, board.data_date) == ("甲", "2026-12-29")


def test_buy_sell_pages_must_match_date(monkeypatch):
    b = {"url": "https://f.test/buy", "url_sell": "https://f.test/sell"}
    s = {"f.test": GONE, "a.test": {"buy": "2026-12-30", "sell": "2026-12-29"}, "b.test": "2026-12-30"}
    assert _run(monkeypatch, s, b)[0].source_name == "乙"


def test_all_failed_raises(monkeypatch):
    with pytest.raises(RuntimeError, match="410"):
        _run(monkeypatch, {"f.test": GONE, "a.test": "empty", "b.test": GONE})
