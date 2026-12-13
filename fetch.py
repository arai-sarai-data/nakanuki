"""中抜き率ランキング：行政事業レビュー見える化サイト（RSシステム）のCSV
『5-1 支出先_支出情報』『5-2 支出先_支出ブロックのつながり』から、
国（担当組織）から直接お金を受けた支出先ブロックが、次のブロックへいくら回したか（再委託）を事業ごとに計算する。
※ RSシステムは海外（GitHub Actions）からの取得を受け付けないため、日本のPCで実行する。"""
import datetime as dt
import os
import re
from collections import defaultdict

import pandas as pd

from lib import oc

PAGE = "https://rssystem.go.jp/download-csv"
TERMS = "https://rssystem.go.jp/terms"


FILES = {"2-1": "https://rssystem.go.jp/files/%d/rs/2-1_RS_%d_予算・執行_サマリ.zip",
         "5-1": "https://rssystem.go.jp/files/%d/rs/5-1_RS_%d_支出先_支出情報.zip",
         "5-2": "https://rssystem.go.jp/files/%d/rs/5-2_RS_%d_支出先_支出ブロックのつながり.zip"}


def zip_for(year):
    """年度の 5-1・5-2 のZIPを取得して中身を返す（ZIPでない応答はキャッシュせずに捨てる）。"""
    files = {}
    for k, pat in FILES.items():
        u = pat % (year, year)
        cp = oc.RAW / "cache" / ("rs%s_%d.zip" % (k.replace("-", ""), year))
        if cp.exists() and cp.read_bytes()[:2] == b"PK" and (year < dt.date.today().year or os.environ.get("RS_OFFLINE")):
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


PRIVATE_KIND = {"301", "302", "303", "304", "305", "399"}   # 法人番号の法人種別：株式会社・有限会社・合名・合資・合同会社・その他の設立登記法人
SUBSIDY = r"補助|交付|給付|助成|支援金|補てん|補填|奨励金|貸付|出資|利子補給|導入|改修|設置|購入|取得|世帯|申請者|事業者|実施者|採択|新設|事業の実施|実施主体|整備事業"
WORK = r"委託|業務|運営|事務|審査|システム|広報|周知|コールセンター|調査|分析|開発|保守|印刷|発送|会場|警備|設営|制作|翻訳|研修|監査|コンサル"
PUBLIC_WORDS = r"日本年金機構|独立行政法人|国立研究開発法人|国立大学法人|公立大学法人|大学共同利用機関法人|学校法人|社会福祉法人|医療法人|地方共同法人|日本銀行|共済|振興・共済事業団"


def exact(df, name):
    oc.check(name in df.columns, "列『%s』がありません: %s" % (name, list(df.columns)))
    return name


def analyse(year, files):
    e = inner(files, "5-1")
    l = inner(files, "5-2")
    oc.check(e is not None and l is not None, "%d年度: 5-1/5-2 のCSVがZIPにありません: %s" % (year, list(files)[:20]))
    pid, pname, mini = exact(e, "予算事業ID"), exact(e, "事業名"), exact(e, "府省庁")
    blk, bname, bsum = exact(e, "支出先ブロック番号"), exact(e, "支出先ブロック名"), exact(e, "ブロックの合計支出額")
    sup, corp, kind, nsup = exact(e, "支出先名"), exact(e, "法人番号"), exact(e, "法人種別"), exact(e, "支出先の数")
    role = exact(e, "事業を行う上での役割")
    e = e.assign(_b=money(e[bsum]))
    cap = {}
    smr = inner(files, "2-1")
    oc.check(smr is not None, "%d年度: 2-1 予算・執行_サマリがありません（記入誤りの検算ができないため止めます）" % year)
    if smr is not None and "予算事業ID" in smr.columns:
        cols = [c for c in smr.columns if ("執行額" in c or "予算現額" in c or "当初予算" in c) and "率" not in c]
        for c in cols:
            v = money(smr[c])
            for p_, x in zip(smr["予算事業ID"], v):
                if x == x and x is not None:
                    cap[p_] = max(cap.get(p_, 0), float(x))
        oc.log("予算・執行の列", cols[:6], "事業数", len(cap))
    lp, src, dst, direct = exact(l, "予算事業ID"), exact(l, "支出元の支出先ブロック"), exact(l, "支出先の支出先ブロック"), exact(l, "担当組織からの支出")
    oc.log(year, "5-1", len(e), "5-2", len(l))
    blocks = {}
    for (p, b), g in e.groupby([pid, blk]):
        amt = g["_b"].max()
        if not amt or amt != amt:
            continue
        sups = g[[sup, corp, kind]].drop_duplicates()
        one = len(sups) == 1 and str(g[nsup].iloc[0]).strip() in ("1", "1.0")
        blocks[(p, b)] = {"amt": float(amt), "name": str(g[bname].iloc[0]), "project": str(g[pname].iloc[0]), "ministry": str(g[mini].iloc[0]),
                          "sup": str(sups[sup].iloc[0]) if one else "", "corp": str(sups[corp].iloc[0]) if one else "",
                          "kind": str(sups[kind].iloc[0]).split(".")[0] if one else "",
                          "role": str(g[role].iloc[0]) if str(g[role].iloc[0]) != "nan" else ""}
    children, first = defaultdict(set), set()
    for p, s_, d_, dr in zip(l[lp], l[src], l[dst], l[direct]):
        s_, d_ = str(s_).strip(), str(d_).strip()
        if d_ in ("", "nan"):
            continue
        if str(dr).strip().upper() in ("TRUE", "1", "○") or s_ in ("", "nan"):
            first.add((p, d_))
        else:
            children[(p, s_)].add(d_)
    out, bad = [], []
    for (p, b) in first:
        B = blocks.get((p, b))
        if not B or B["amt"] < 1e7 or not B["corp"] or B["kind"] not in PRIVATE_KIND or re.search(PUBLIC_WORDS, B["sup"]):
            continue
        if B["kind"] == "399" and not re.search(r"社団法人|財団法人|特定非営利活動法人|組合", B["sup"]):
            continue                              # 特殊法人・認可法人などは除く
        if cap.get(p) and B["amt"] > cap[p] * 1.05:
            oc.log("記入誤りの疑い（事業の予算・執行額を超える）", B["project"][:30], B["sup"], B["amt"], cap[p])
            bad.append(B["sup"])
            continue
        kids = [blocks[(p, c)] for c in children.get((p, b), ()) if (p, c) in blocks]
        if not kids:
            continue
        sub_amt = sum(k["amt"] for k in kids if re.search(SUBSIDY, k["role"] + k["name"]))
        work = sum(k["amt"] for k in kids if not re.search(SUBSIDY, k["role"] + k["name"]) and re.search(WORK, k["role"]))
        passed = min(sum(k["amt"] for k in kids), B["amt"])
        work = min(work, B["amt"])
        out.append({"year": year, "project": B["project"], "ministry": B["ministry"], "org": B["sup"], "corp": B["corp"],
                    "recv": B["amt"] / 1e8, "passed": passed / 1e8, "rate": passed / B["amt"], "nchild": len(kids),
                    "work": work / 1e8, "work_rate": work / B["amt"], "subsidy": min(sub_amt, B["amt"]) / 1e8,
                    "roles": "・".join(sorted({re.sub(r"\s+", "", k["role"])[:20] for k in kids if k["role"]}))[:80]})
    oc.log("記入誤りの疑いで除外", len(bad))
    oc.check(len(out) > 100, "%d年度: 再委託のある民間の受け手が少なすぎます(%d)" % (year, len(out)))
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
        if used:
            break
    oc.check(used, "RSシステムのCSVを取得できませんでした（日本のPCから実行してください）")
    last = used[0][0]
    cur = [r for r in rows if r["year"] == last]
    sub = sorted([r for r in cur if r["work"] > 0], key=lambda r: -r["work"])
    maru = sorted([r for r in cur if r["work_rate"] >= 0.9 and r["recv"] >= 1], key=lambda r: -r["recv"])
    hojo = sorted([r for r in cur if r["subsidy"] > 0], key=lambda r: -r["subsidy"])
    org = defaultdict(lambda: {"recv": 0.0, "passed": 0.0, "n": 0, "min": set(), "name": ""})
    for r in cur:
        o = org[r["corp"]]
        o["recv"] += r["recv"]; o["passed"] += r["work"]; o["n"] += 1; o["min"].add(r["ministry"]); o["name"] = r["org"]
    orows = sorted([{"org": v["name"], "recv": v["recv"], "passed": v["passed"], "rate": v["passed"] / v["recv"] if v["recv"] else None,
                     "n": v["n"], "ministry": "・".join(sorted(v["min"]))[:60]} for v in org.values() if v["passed"] > 0], key=lambda r: -r["passed"])
    mins = defaultdict(lambda: {"recv": 0.0, "passed": 0.0, "n": 0})
    for r in cur:
        m = mins[r["ministry"]]; m["recv"] += r["recv"]; m["passed"] += r["work"]; m["n"] += 1
    mrows = sorted([{"ministry": k, "rate": v["passed"] / v["recv"], "passed": v["passed"], "recv": v["recv"], "n": v["n"]} for k, v in mins.items() if v["recv"] > 10],
                   key=lambda r: -r["rate"])
    meth = ("行政事業レビュー見える化サイト（RSシステム）の%d年度のレビューシートCSV（5-1 支出先_支出情報、5-2 支出先_支出ブロックのつながり）を使いました。"
            "府省（担当組織）から直接お金を受けた支出先ブロックのうち、支出先が1者で、法人番号の法人種別が株式会社・一般社団法人などの民間法人であるもの"
            "（国・自治体・独立行政法人・大学・学校法人などは除く）について、受けた額（ブロックの合計支出額）と、つながりの表で次に結ばれたブロックの合計支出額を比べました。"
            "次のブロックの『事業を行う上での役割』に補助・交付・給付・助成などの語があるものは『補助金等の配分』、役割に委託・業務・審査・広報・システムなどの語があるものを『業務の再委託』として数え、どちらにも当てはまらないものは数えていません。1つの支出先への支出額がその事業の予算・執行額を超えるもの（シートの記入誤りの疑い）は除いています。業務の再委託率＝業務の再委託額÷受けた額。つながりの記入漏れがあると再委託率は実際より低く出るため、この数字は下限の目安です。"
            "受けた額が1000万円未満のものは除いています。" % last)
    meth_en = "RS system review sheets (FY%d): private first-tier recipients paid directly by a ministry; share of the money passed on to linked downstream blocks (a lower bound)." % last
    src = [{"name": "行政事業レビュー見える化サイト（RSシステム） レビューシートCSV", "org": "内閣官房行政改革推進本部事務局", "url": PAGE,
            "license": "公共データ利用規約（PDL1.0）。本サイトで集計・加工。", "terms": TERMS}]
    cols = [{"key": "org", "label": "国から直接受けた民間の団体", "label_en": "First private recipient"}, {"key": "project", "label": "事業", "label_en": "Program"},
            {"key": "work", "label": "業務を再委託した額（億円）", "label_en": "Work subcontracted (100M JPY)", "type": "num", "fmt": "1", "bar": True},
            {"key": "work_rate", "label": "業務の再委託率（下限の目安）", "label_en": "Subcontracting rate (lower bound)", "type": "num", "fmt": "pct"},
            {"key": "subsidy", "label": "補助金等として配った額（億円）", "label_en": "Distributed as grants (100M JPY)", "type": "num", "fmt": "1"},
            {"key": "roles", "label": "次の受け手の役割（シートの記載）", "label_en": "Downstream roles"},
            {"key": "recv", "label": "受けた額（億円）", "label_en": "Received (100M JPY)", "type": "num", "fmt": "1"},
            {"key": "ministry", "label": "府省", "label_en": "Ministry"}]
    R = [{"id": "passed", "tab": "再委託額", "tab_en": "Passed on", "title": "国から受けた仕事を、別の会社へ多く再委託した民間の団体", "title_en": "Private first recipients subcontracting the most work",
          "desc": "補助金を配る役割の分は除き、業務として次へ回した額で並べています。再委託そのものは違法ではありません。", "rows": sub, "columns": cols, "method": meth, "method_en": meth_en,
          "share_label": "org", "share_value": "work", "trend": oc.trend(sub, "ministry", 50, "件", "件")},
         {"id": "maru", "tab": "9割以上を再委託", "tab_en": "90%+ passed", "title": "受けたお金の9割以上を、業務として別の会社へ回した民間の団体（1億円以上）", "title_en": "Private recipients subcontracting 90%+ of the work (≥100M JPY)",
          "rows": maru, "columns": cols, "method": meth, "method_en": meth_en, "share_label": "org", "share_value": "work_rate", "trend": oc.trend(maru, "ministry", 50, "件", "件")},
         {"id": "hojo", "tab": "補助金の配分役", "tab_en": "Grant distributors", "title": "国の補助金を配る役を担う民間の団体", "title_en": "Private bodies distributing state grants",
          "desc": "補助金の交付・給付を担う団体（執行団体）。受けたお金の大半を配るのが本来の役割です。", "rows": hojo, "columns": cols, "method": meth, "method_en": meth_en,
          "share_label": "org", "share_value": "subsidy"},
         {"id": "org", "tab": "団体別", "tab_en": "By organisation", "title": "団体ごとの合計（法人番号で集計）", "title_en": "By organisation", "rows": orows,
          "method": meth, "method_en": meth_en, "share_label": "org", "share_value": "passed",
          "columns": [{"key": "org", "label": "団体", "label_en": "Organisation"}, {"key": "passed", "label": "業務を再委託した額（億円）", "label_en": "Work subcontracted", "type": "num", "fmt": "1", "bar": True},
                      {"key": "rate", "label": "再委託率", "label_en": "Rate", "type": "num", "fmt": "pct"}, {"key": "recv", "label": "受けた額（億円）", "label_en": "Received", "type": "num", "fmt": "1"},
                      {"key": "n", "label": "事業数", "label_en": "Programs", "type": "num"}, {"key": "ministry", "label": "府省", "label_en": "Ministries"}]},
         {"id": "ministry", "tab": "府省別", "tab_en": "By ministry", "title": "府省ごとの再委託率（民間の最初の受け手）", "title_en": "By ministry", "rows": mrows,
          "method": meth, "method_en": meth_en, "share_label": "ministry", "share_value": "rate",
          "columns": [{"key": "ministry", "label": "府省", "label_en": "Ministry"}, {"key": "rate", "label": "再委託率", "label_en": "Rate", "type": "num", "fmt": "pct", "bar": True},
                      {"key": "passed", "label": "次へ回した額（億円）", "label_en": "Passed on", "type": "num", "fmt": "1"}, {"key": "recv", "label": "受けた額（億円）", "label_en": "Received", "type": "num", "fmt": "1"},
                      {"key": "n", "label": "件数", "label_en": "Blocks", "type": "num"}]}]
    tp, tr = sum(r["work"] for r in cur), sum(r["recv"] for r in cur)
    meta = {"data_period": "%d年度のレビューシート" % last,
            "headline": "国から直接仕事を受け、さらに別の会社へ業務を再委託していた民間の団体は%d件。再委託額は合計%s億円で、うち%d件は受けたお金の9割以上を回していました（補助金を配る分は除く）。" % (
                len(sub), format(round(tp), ","), len(maru)),
            "headline_en": "%d private first recipients passed on JPY %s00M; %d passed on 90%% or more." % (len(cur), format(round(tp), ","), len(maru)),
            "stats": [{"label": "再委託のある民間の受け手", "label_en": "Private recipients subcontracting", "value": len(sub), "unit": "件"},
                      {"label": "次へ回した額", "label_en": "Passed on", "value": tp, "fmt": "0", "unit": "億円"},
                      {"label": "全体の再委託率", "label_en": "Overall rate", "value": tp / tr * 100 if tr else 0, "fmt": "1", "unit": "%"}], "sources": src}
    search = [{"n": r["org"], "s": "%s / %s" % (r["ministry"], r["project"][:40]), "k": [["業務の再委託額", "%.2f億円" % r["work"]], ["補助金等の配分", "%.2f億円" % r["subsidy"]]]} for r in cur]
    oc.write(meta, R, search=search)


if __name__ == "__main__":
    oc.main(run)
