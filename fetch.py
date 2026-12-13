"""中抜き率ランキング：行政事業レビュー見える化サイト（RSシステム）のCSV
『5-1 支出先_支出情報』『5-2 支出先_支出ブロックのつながり』から、
国（担当組織）から直接お金を受けた支出先ブロックが、次のブロックへいくら回したか（再委託）を事業ごとに計算する。
※ RSシステムは海外（GitHub Actions）からの取得を受け付けないため、日本のPCで実行する。"""
import datetime as dt
import re
from collections import defaultdict

import pandas as pd

from lib import oc

PAGE = "https://rssystem.go.jp/download-csv"
TERMS = "https://rssystem.go.jp/terms"


FILES = {"5-1": "https://rssystem.go.jp/files/%d/rs/5-1_RS_%d_支出先_支出情報.zip",
         "5-2": "https://rssystem.go.jp/files/%d/rs/5-2_RS_%d_支出先_支出ブロックのつながり.zip"}


def zip_for(year):
    """年度の 5-1・5-2 のZIPを取得して中身を返す（ZIPでない応答はキャッシュせずに捨てる）。"""
    files = {}
    for k, pat in FILES.items():
        u = pat % (year, year)
        cp = oc.RAW / "cache" / ("rs%s_%d.zip" % (k.replace("-", ""), year))
        if cp.exists() and cp.read_bytes()[:2] == b"PK" and year < dt.date.today().year:
            b = cp.read_bytes()
        else:
            try:
                b = oc.get(u, timeout=600)
            except oc.DataError as e:
                oc.log("skip", u, e)
                return None, None
            if b[:2] != b"PK":
                oc.log("ZIPではない応答", u, len(b))
                return None, None
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_bytes(b)
        files.update({k + "_" + n: v for n, v in oc.unzip(b).items()})
    return files, PAGE + "/%d" % year


def inner(files, key):
    for name, b in files.items():
        if key in name and name.lower().endswith(".csv"):
            return oc.read_csv(b)
        if name.lower().endswith(".zip") and key in name:
            got = inner(oc.unzip(b), key)
            if got is not None:
                return got
    return None


def pick(df, *alts):
    for words in alts:
        c = oc.col(df, *words, required=False)
        if c:
            return c
    raise oc.DataError("列が見つかりません: %s / 実際の列: %s" % (alts, list(df.columns)[:60]))


def money(s):
    return pd.to_numeric(s.astype(str).str.replace(",", "").str.strip(), errors="coerce")


def analyse(year, files):
    e = inner(files, "5-1")
    l = inner(files, "5-2")
    oc.check(e is not None and l is not None, "%d年度: 5-1/5-2 のCSVがZIPにありません: %s" % (year, list(files)[:20]))
    pid = pick(e, ["予算事業ID"], ["事業ID"])
    pname = pick(e, ["事業名"])
    mini = pick(e, ["府省庁"], ["所管"])
    blk = pick(e, ["支出先ブロック番号"], ["ブロック番号"], ["支出先ブロック"])
    bname = pick(e, ["支出先ブロック名"], ["ブロック名"])
    sup = pick(e, ["支出先名"])
    corp = pick(e, ["法人番号"])
    # 契約ごとの金額の列（ブロック・支出先の『合計支出額』は繰り返し・先頭行のみなので使わない）
    amt = next((c for c in e.columns if "金額" in c and "合計" not in c), None) or \
        next((c for c in e.columns if "支出額" in c and "合計" not in c), None)
    oc.check(amt, "契約ごとの金額の列が見つかりません: %s" % list(e.columns))
    oc.log("使う列", pid, blk, sup, corp, amt)
    e = e.assign(_amt=money(e[amt]))
    # 5-2：つながり
    lp = pick(l, ["予算事業ID"], ["事業ID"])
    src = pick(l, ["支出元", "ブロック"], ["元", "ブロック"])
    dst = next((c for c in l.columns if "ブロック" in c and "支出先" in c and "支出元" not in c and c != src), None)
    oc.check(dst, "つながり表の支出先ブロックの列が見つかりません: %s" % list(l.columns))
    direct = oc.col(l, "担当組織からの支出", required=False)
    oc.log(year, "5-1", len(e), "5-2", len(l))
    blocks = {}
    for (p, b), g in e.groupby([pid, blk]):
        sups = g.groupby([sup, corp])["_amt"].sum().sort_values(ascending=False)
        blocks[(p, b)] = {"amt": float(g["_amt"].sum()), "name": str(g[bname].iloc[0]), "sup": sups.index[0][0] if len(sups) else "",
                          "corp": sups.index[0][1] if len(sups) else "", "nsup": len(sups),
                          "project": str(g[pname].iloc[0]), "ministry": str(g[mini].iloc[0])}
    children, first = defaultdict(set), set()
    for _, r in l.iterrows():
        p, s, d = r[lp], str(r[src]).strip(), str(r[dst]).strip()
        is_direct = (direct and str(r[direct]).strip().upper() in ("TRUE", "1", "○", "はい")) or s in ("", "nan", "担当組織")
        if is_direct:
            first.add((p, d))
        else:
            children[(p, s)].add(d)
    out = []
    for (p, b) in first:
        B = blocks.get((p, b))
        if not B or not B["amt"] or B["amt"] < 1e7:
            continue
        passed = sum(blocks.get((p, c), {}).get("amt", 0) for c in children.get((p, b), ()))
        passed = min(passed, B["amt"])
        out.append({"year": year, "project": B["project"], "ministry": B["ministry"], "block": B["name"],
                    "org": B["sup"] if B["nsup"] == 1 else "%s ほか%d者" % (B["sup"], B["nsup"] - 1), "corp": str(B["corp"]) if B["nsup"] == 1 else "",
                    "recv": B["amt"] / 1e8, "passed": passed / 1e8, "kept": (B["amt"] - passed) / 1e8, "rate": passed / B["amt"],
                    "nchild": len(children.get((p, b), ()))})
    oc.check(len(out) > 300, "%d年度: 国から直接受けた支出先ブロックが少なすぎます(%d)" % (year, len(out)))
    return out


def run():
    this = dt.date.today().year
    rows, used = [], []
    for y in range(this, this - 4, -1):
        files, u = zip_for(y)
        if not files:
            continue
        try:
            rows += analyse(y, files)
            used.append((y, u))
        except oc.DataError as ex:
            oc.log("skip year", y, ex)
        if len(used) >= 2:
            break
    oc.check(used, "RSシステムのCSVを取得できませんでした（日本のPCから実行してください）")
    last = used[0][0]
    cur = [r for r in rows if r["year"] == last]
    sub = sorted([r for r in cur if r["nchild"] > 0], key=lambda r: -r["passed"])
    maru = sorted([r for r in cur if r["rate"] >= 0.9 and r["recv"] >= 1], key=lambda r: -r["recv"])
    kept = sorted([r for r in cur if r["nchild"] > 0], key=lambda r: -r["kept"])
    org = defaultdict(lambda: {"recv": 0.0, "passed": 0.0, "n": 0, "min": set()})
    for r in cur:
        if not r["corp"] or r["nchild"] == 0:
            continue
        o = org[(r["org"], r["corp"])]
        o["recv"] += r["recv"]; o["passed"] += r["passed"]; o["n"] += 1; o["min"].add(r["ministry"])
    orows = sorted([{"org": k[0], "recv": v["recv"], "passed": v["passed"], "kept": v["recv"] - v["passed"], "rate": v["passed"] / v["recv"] if v["recv"] else None,
                     "n": v["n"], "ministry": "・".join(sorted(v["min"]))[:60]} for k, v in org.items()], key=lambda r: -r["passed"])
    mins = defaultdict(lambda: {"recv": 0.0, "passed": 0.0})
    for r in cur:
        mins[r["ministry"]]["recv"] += r["recv"]; mins[r["ministry"]]["passed"] += r["passed"]
    mrows = sorted([{"ministry": k, "rate": v["passed"] / v["recv"], "passed": v["passed"], "recv": v["recv"]} for k, v in mins.items() if v["recv"] > 10],
                   key=lambda r: -r["rate"])
    meth = ("行政事業レビュー見える化サイト（RSシステム）の%d年度のレビューシートCSV（5-1 支出先_支出情報、5-2 支出先_支出ブロックのつながり）から、"
            "担当組織（府省）から直接お金を受けた支出先ブロックごとに、受けた額（ブロック内の支出額の合計）と、"
            "つながりの表で次に結ばれたブロックへの支出額の合計を計算しました。再委託率＝次のブロックへの支出÷受けた額、"
            "手元に残った額＝受けた額−次への支出。受けた額が1000万円未満のブロックは除いています。" % last)
    meth_en = "From RS system review-sheet CSVs (FY%d): for each block paid directly by a ministry, money passed on to linked downstream blocks vs money received." % last
    src = [{"name": "行政事業レビュー見える化サイト（RSシステム） レビューシートCSV", "org": "内閣官房行政改革推進本部事務局", "url": PAGE,
            "license": "公共データ利用規約（PDL1.0）。本サイトで集計・加工。", "terms": TERMS}]
    cols = [{"key": "org", "label": "最初の受け手", "label_en": "First recipient"}, {"key": "project", "label": "事業", "label_en": "Program"},
            {"key": "passed", "label": "次へ回した額（億円）", "label_en": "Passed on (100M JPY)", "type": "num", "fmt": "1", "bar": True},
            {"key": "rate", "label": "再委託率", "label_en": "Pass-through rate", "type": "num", "fmt": "pct"},
            {"key": "kept", "label": "手元に残った額（億円）", "label_en": "Kept (100M JPY)", "type": "num", "fmt": "1"},
            {"key": "recv", "label": "受けた額（億円）", "label_en": "Received (100M JPY)", "type": "num", "fmt": "1"},
            {"key": "ministry", "label": "府省", "label_en": "Ministry"}]
    R = [{"id": "passed", "tab": "再委託額", "tab_en": "Passed on", "title": "国から受けたお金を、別の会社へ多く回した受け手", "title_en": "First recipients passing on the most",
          "rows": sub, "columns": cols, "method": meth, "method_en": meth_en, "share_label": "org", "share_value": "passed", "trend": oc.trend(sub, "ministry", 50, "件", "件")},
         {"id": "maru", "tab": "9割以上を再委託", "tab_en": "90%+ passed", "title": "受けたお金の9割以上を次へ回した事業（1億円以上）", "title_en": "Blocks passing on 90%+ (≥100M JPY)",
          "rows": maru, "columns": cols, "method": meth, "method_en": meth_en, "share_label": "org", "share_value": "rate", "trend": oc.trend(maru, "ministry", 50, "件", "件")},
         {"id": "kept", "tab": "手元に残った額", "tab_en": "Kept", "title": "再委託したうえで、手元に多く残した受け手", "title_en": "Recipients keeping the most after subcontracting",
          "desc": "残った額には自ら行った業務の対価（人件費・管理費など）が含まれます。", "rows": kept, "columns": cols, "method": meth, "method_en": meth_en,
          "share_label": "org", "share_value": "kept"},
         {"id": "org", "tab": "団体別", "tab_en": "By organisation", "title": "団体ごとの合計（法人番号で集計）", "title_en": "By organisation", "rows": orows,
          "method": meth, "method_en": meth_en, "share_label": "org", "share_value": "passed",
          "columns": [{"key": "org", "label": "団体", "label_en": "Organisation"}, {"key": "passed", "label": "次へ回した額（億円）", "label_en": "Passed on", "type": "num", "fmt": "1", "bar": True},
                      {"key": "rate", "label": "再委託率", "label_en": "Rate", "type": "num", "fmt": "pct"}, {"key": "kept", "label": "手元に残った額（億円）", "label_en": "Kept", "type": "num", "fmt": "1"},
                      {"key": "n", "label": "事業数", "label_en": "Programs", "type": "num"}, {"key": "ministry", "label": "府省", "label_en": "Ministries"}]},
         {"id": "ministry", "tab": "府省別", "tab_en": "By ministry", "title": "府省ごとの再委託率", "title_en": "By ministry", "rows": mrows,
          "method": meth, "method_en": meth_en, "share_label": "ministry", "share_value": "rate",
          "columns": [{"key": "ministry", "label": "府省", "label_en": "Ministry"}, {"key": "rate", "label": "再委託率", "label_en": "Rate", "type": "num", "fmt": "pct", "bar": True},
                      {"key": "passed", "label": "次へ回した額（億円）", "label_en": "Passed on", "type": "num", "fmt": "1"}, {"key": "recv", "label": "受けた額（億円）", "label_en": "Received", "type": "num", "fmt": "1"}]}]
    tp, tr = sum(r["passed"] for r in cur), sum(r["recv"] for r in cur if r["nchild"] > 0)
    meta = {"data_period": "%d年度のレビューシート" % last,
            "headline": "国から直接お金を受けた団体が、別の会社へ回した額は合計%.0f億円。うち%d件は受けたお金の9割以上を回していました。" % (tp, len(maru)),
            "headline_en": "Direct recipients passed on JPY %.0f00M to other companies; %d blocks passed on 90%% or more." % (tp, len(maru)),
            "stats": [{"label": "再委託のあった受け手", "label_en": "Recipients subcontracting", "value": len(sub), "unit": "件"},
                      {"label": "次へ回した額", "label_en": "Passed on", "value": tp, "fmt": "0", "unit": "億円"},
                      {"label": "再委託した受け手の平均再委託率", "label_en": "Average rate", "value": tp / tr * 100 if tr else 0, "fmt": "1", "unit": "%"}], "sources": src}
    search = [{"n": r["org"], "s": "%s / %s" % (r["ministry"], r["project"][:40]), "k": [["次へ回した額", "%.2f億円" % r["passed"]], ["再委託率", "%.0f%%" % (r["rate"] * 100)]]} for r in sub]
    oc.write(meta, R, search=search)


if __name__ == "__main__":
    oc.main(run)
