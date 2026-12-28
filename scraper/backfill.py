"""補抓漏掉的交易日（官方歷史查詢）。

    python -m scraper.backfill 2026-11-06 2026-11-13          # 補檔；已有檔案的日期不覆寫
    python -m scraper.backfill 2026-11-12 --check             # 只與既有富邦資料比對，不寫檔

- 富邦只提供最新一日，過去的日子改用證交所 T86＋MI_INDEX、櫃買中心三大法人＋收盤行情。
- 為了讓網頁的連續上榜、區間累計接得起來，補的排行沿用 source="fubon" 這個序列，
  但 source_name 與網址寫實際來源，並標 backfilled=true。
- 主力（券商分點）沒有官方歷史資料，保留空白，不估計。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date

from .main import ROOT, _new_board, load_config
from .models import RankRow
from .sources import twse
from .storage import write_day
from .utils import make_session, polite_sleep, to_num

MI_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TPEX = "https://www.tpex.org.tw/www/zh-tw"
# 櫃買三大法人 24 欄：外資(不含外資自營商)超=4、投信超=13、自營商合計超=22
TPEX_COL = {"foreign": 4, "trust": 13, "dealer": 22}


def _get(session, url: str, params: dict, timeout: int = 90) -> dict:
    r = session.get(url, params=params, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _same_day(raw, d: date) -> bool:
    """官方回應的日期必須等於要補的日期；民國、西元、有無分隔都接受。"""
    n = re.sub(r"\D", "", str(raw or ""))
    return n in (d.strftime("%Y%m%d"), f"{d.year - 1911}{d:%m%d}")


def twse_prices(js: dict) -> dict[str, tuple]:
    out = {}
    for t in js.get("tables") or []:
        f = t.get("fields") or []
        if "收盤價" not in f or "證券代號" not in f:
            continue
        c, p, s, g = (f.index(x) for x in ("證券代號", "收盤價", "漲跌(+/-)", "漲跌價差"))
        for r in t.get("data") or []:
            sign = re.sub(r"<[^>]+>", "", r[s]).strip()
            chg = to_num(r[g])
            out[r[c].strip()] = (to_num(r[p]), None if chg is None or sign == "X" else (-chg if sign == "-" else chg))
    return out


def _tpex_table(js: dict) -> dict:
    return next((t for t in js.get("tables") or [] if t.get("data")), {})


def tpex_prices(js: dict) -> dict[str, tuple]:
    t = _tpex_table(js)
    f = [re.sub(r"\s|<br>", "", x) for x in t.get("fields") or []]
    if not f:
        return {}
    c, p, g = (next(i for i, x in enumerate(f) if x.startswith(k)) for k in ("代號", "收盤", "漲跌"))
    return {r[c].strip(): (to_num(r[p]), to_num(r[g])) for r in t["data"]}


def tpex_rank(js: dict, category: str, top_n: int) -> tuple[list[RankRow], list[RankRow]]:
    rows = []
    for r in _tpex_table(js).get("data") or []:
        net = to_num(r[TPEX_COL[category]]) if len(r) >= 24 else None
        if net and round(net / 1000):
            rows.append(RankRow(rank=0, code=r[0].strip(), name=r[1].strip(), net=round(net / 1000)))
    buy = sorted((x for x in rows if x.net > 0), key=lambda x: -x.net)[:top_n]
    sell = sorted((x for x in rows if x.net < 0), key=lambda x: x.net)[:top_n]
    for side in (buy, sell):
        for i, x in enumerate(side, 1):
            x.rank = i
    return buy, sell


def build(session, cfg: dict, d: date) -> list:
    http, top_n, day = cfg["http"], cfg["output"]["top_n"], d.isoformat()
    t86 = twse.fetch_t86(session, d, http)
    if not t86 or not _same_day(t86.get("date"), d):
        raise RuntimeError(f"{day} 證交所沒有三大法人資料（休市或日期不符）")
    polite_sleep(http)
    mi = _get(session, MI_URL, {"date": f"{d:%Y%m%d}", "type": "ALLBUT0999", "response": "json"})
    if mi.get("stat") != "OK" or not _same_day(mi.get("date"), d):
        raise RuntimeError(f"{day} 證交所收盤行情日期不符")
    polite_sleep(http)
    q = {"date": f"{d:%Y/%m/%d}", "response": "json"}
    ins = _get(session, f"{TPEX}/insti/dailyTrade", {"type": "Daily", "sect": "EW", **q})
    polite_sleep(http)
    otc = _get(session, f"{TPEX}/afterTrading/otc", {"type": "EW", **q})
    for name, js in (("三大法人", ins), ("收盤行情", otc)):
        if not _tpex_table(js) or not _same_day(js.get("date") or _tpex_table(js).get("date"), d):
            raise RuntimeError(f"{day} 櫃買{name}沒有資料或日期不符：{js.get('date')}")
    px = {"twse": twse_prices(mi), "tpex": tpex_prices(otc)}

    boards = []
    for src in ("fubon", "twse"):
        for b in cfg["sources"][src]["boards"]:
            board = _new_board(cfg, src, b)
            board.backfilled = True
            if b["category"] == "major":
                board.source_name, board.status = "無歷史資料", "empty"
                board.error = "主力資料無法補抓：來源只提供最新一日"
            else:
                if b["market"] == "twse":
                    board.buy, board.sell, _ = twse.rank(t86, b["category"], top_n)
                    board.url = f"{twse.T86_URL}?date={d:%Y%m%d}&selectType=ALLBUT0999"
                    name = "證交所"
                else:
                    board.buy, board.sell = tpex_rank(ins, b["category"], top_n)
                    board.url = "https://www.tpex.org.tw/zh-tw/mainboard/trading/major-institutional/detail/day.html"
                    name = "櫃買中心"
                if not board.buy or not board.sell:
                    raise RuntimeError(f"{day} {board.id} 沒有解析到資料")
                board.source_name = f"{name}（補抓）" if src == "fubon" else board.source_name
                board.data_date = day
                for r in board.buy + board.sell:
                    r.close, r.change = px[b["market"]].get(r.code, (None, None))
            boards.append(board)
    return boards


def compare(boards: list, old: dict) -> list[str]:
    """與既有富邦排行比對：上榜重疊檔數、張數與收盤價一致檔數。"""
    ob = {b["id"]: b for b in old["boards"]}
    out = []
    for b in boards:
        o = ob.get(b.id)
        if b.source != "fubon" or b.status != "ok" or not o or o["status"] != "ok":
            continue
        x = {r.code: r for r in b.buy + b.sell}
        y = {r["code"]: r for r in o["buy"] + o["sell"]}
        k = x.keys() & y.keys()
        out.append(f"{old['date']} {b.id}: 既有 {len(y)}、補抓 {len(x)}、重疊 {len(k)}、"
                   f"張數一致 {sum(abs(x[c].net - y[c]['net']) <= 1 for c in k)}、"
                   f"收盤一致 {sum(x[c].close == y[c].get('close') for c in k)}、"
                   f"漲跌一致 {sum(x[c].change == y[c].get('change') for c in k)}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="補抓漏掉的交易日")
    ap.add_argument("dates", nargs="+")
    ap.add_argument("--check", action="store_true", help="只比對，不寫檔")
    a = ap.parse_args(argv)
    cfg = load_config(ROOT / "config.yaml")
    session, rc = make_session(cfg["http"]), 0
    for s in a.dates:
        d = date.fromisoformat(s)
        f = ROOT / cfg["output"]["web_data_dir"] / s[:4] / f"{s}.json"
        if f.exists() != a.check:
            print(f"{s} {'沒有既有檔可比對' if a.check else '已有檔案，不覆寫'}")
            continue
        try:
            boards = build(session, cfg, d)
        except Exception as e:  # noqa: BLE001 一天失敗不影響其他天
            print(f"::error::{s} {type(e).__name__}: {e}")
            rc = 1
            continue
        if a.check:
            print("\n".join(compare(boards, json.loads(f.read_text(encoding="utf-8")))))
        else:
            write_day(boards, s, cfg, ROOT)
            print(f"{s} 已補：" + "、".join(f"{b.id} {len(b.buy)}/{len(b.sell)}" for b in boards))
        polite_sleep(cfg["http"])
    return rc


if __name__ == "__main__":
    sys.exit(main())
