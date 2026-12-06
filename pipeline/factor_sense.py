"""ファクター成績の自動集計（表示専用の観測指標・重み調整には不使用）.

台帳（learning_ledger.json）の全コホートを、学習本体（20/60営業日）より細かい
5/10/20/60営業日ホライズンで再採点し、「どのファクターが・どの期間でも・
安定して効いているか」を live/factor_sense.json に出す。

  - 超過リターン = (出口/入口 − 1) − (SPY出口/SPY入口 − 1)
    入口は台帳の price / bench_price、出口は Yahoo 日次終値（SPY実取引日カレンダー）
  - IC は learning._spearman と同一のプール方式（全コホート・全銘柄を一括順位相関）
  - 分割トラップ除外: 台帳の入口価格が同日Yahoo調整終値と大きく乖離する観測は
    株式分割/併合で株数ベースが違うアーティファクトとして除外する（含めると幻の
    +数千%リターンで結論が壊れる。除外件数は notes に記録）
  - 価格は live/price_cache.json にキャッシュ。各ティッカーは「必要になる最新日」
    まで揃っていれば再取得せず、不足分だけ末尾レンジを取得する（6時間refresh対策）
  - 安定性 = ホライズン横断の平均IC / 最悪ホライズンのIC / ICがプラスだった
    ホライズン数。相場フェーズが変わっても効くかの代理指標
"""
import os
import json
import time
import datetime as dt
import urllib.parse
import urllib.request
import urllib.error

from config import LIVE_DIR

try:
    from factors import FACTORS
    from learning import load_ledger, _spearman
except Exception:
    # 依存（yfinance等）が無い環境でも単体実行できるよう、同一実装を内包する
    # （通常の refresh 環境では上の import が成功し learning 本体を使う）
    FACTORS = ["operating_leverage", "cost_stickiness", "survival_dd",
               "rnd_intensity", "contrarian_inflection", "capital_momentum",
               "holding_trend", "earnings_drift", "value_yield"]

    def load_ledger():
        path = os.path.join(LIVE_DIR, "learning_ledger.json")
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"cohorts": []}

    def _spearman(xs, ys):
        """learning._spearman と同一実装."""
        if len(xs) < 5:
            return None

        def rank(a):
            order = sorted(range(len(a)), key=lambda i: a[i])
            r = [0] * len(a)
            for pos, i in enumerate(order):
                r[i] = pos
            return r
        rx, ry = rank(xs), rank(ys)
        n = len(xs)
        mx, my = sum(rx) / n, sum(ry) / n
        cov = sum((rx[i] - mx) * (ry[i] - my) for i in range(n))
        vx = sum((rx[i] - mx) ** 2 for i in range(n)) ** 0.5
        vy = sum((ry[i] - my) ** 2 for i in range(n)) ** 0.5
        if vx == 0 or vy == 0:
            return None
        return cov / (vx * vy)

HORIZONS = [5, 10, 20, 60]
CACHE_PATH = os.path.join(LIVE_DIR, "price_cache.json")
OUT_PATH = os.path.join(LIVE_DIR, "factor_sense.json")
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}
FETCH_SLEEP = 0.1


# ── 価格取得（Yahoo chart API・差分キャッシュ） ─────────────────────────

def _fetch_range(ticker, d_from, d_to):
    """[d_from, d_to]（date）の日次終値 {iso: close} を返す。失敗時は None。"""
    p1 = int(dt.datetime(d_from.year, d_from.month, d_from.day,
                         tzinfo=dt.timezone.utc).timestamp())
    p2 = int(dt.datetime(d_to.year, d_to.month, d_to.day,
                         tzinfo=dt.timezone.utc).timestamp())
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{urllib.parse.quote(ticker)}?period1={p1}&period2={p2}&interval=1d")
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.load(r)
            res = data["chart"]["result"]
            if not res:
                return {}
            res = res[0]
            out = {}
            for t, c in zip(res.get("timestamp") or [],
                            res["indicators"]["quote"][0]["close"]):
                if c is None:
                    continue
                d = dt.datetime.fromtimestamp(t, dt.timezone.utc).date().isoformat()
                out[d] = c
            return out
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            if e.code in (400, 404):
                return {}
            time.sleep(2 * (attempt + 1))
        except Exception:
            time.sleep(2 * (attempt + 1))
    return None


def _load_cache():
    if os.path.exists(CACHE_PATH):
        try:
            with open(CACHE_PATH, encoding="utf-8") as f:
                c = json.load(f)
            if isinstance(c, dict) and isinstance(c.get("prices"), dict):
                return c
        except Exception:
            pass
    return {"prices": {}}


def _ensure_prices(cache, tickers, need_from, need_to):
    """各ティッカーについて [need_from, need_to] をカバーするよう差分だけ取得。

    キャッシュ済み区間の前後に不足があれば、そのレンジだけ取りに行く。
    戻り値: (新規取得ティッカー数, 取得失敗ティッカー一覧)
    """
    prices = cache["prices"]
    fetched, failed = 0, []
    # 出口は取引日にしか落ちないので、終値が直近4日以内まであれば鮮度十分とみなす
    # （週末・祝日を跨いでも毎回全件を取り直さないための閾値）
    fresh_enough = (dt.date.today() - dt.timedelta(days=4)).isoformat()
    for t in tickers:
        s = prices.get(t) or {}
        have_min = min(s) if s else None
        have_max = max(s) if s else None
        ranges = []
        if have_min is None:
            ranges.append((need_from, need_to))
        else:
            if have_min > need_from.isoformat():
                ranges.append((need_from,
                               dt.date.fromisoformat(have_min) + dt.timedelta(days=1)))
            if have_max < fresh_enough:
                ranges.append((dt.date.fromisoformat(have_max) - dt.timedelta(days=3),
                               need_to))
        if not ranges:
            continue
        ok = True
        for d0, d1 in ranges:
            got = _fetch_range(t, d0, d1)
            if got is None:
                ok = False
                break
            s.update(got)
            time.sleep(FETCH_SLEEP)
        prices[t] = s
        if ok:
            fetched += 1
        else:
            failed.append(t)
    return fetched, failed


# ── 再採点 ──────────────────────────────────────────────────────────────

def compute(led, prices):
    """台帳と価格辞書から factor_sense の中身を計算する（I/Oなし）。"""
    cohorts = led["cohorts"]
    spy = prices.get("SPY") or {}
    cal = sorted(spy.keys())
    if not cal:
        return None
    last_day = cal[-1]

    # 分割トラップ除外（分析スクリプトと同一基準: 比率 0.75〜1.33 の外側）
    bad_pairs = set()
    bad_tickers = {}
    for c in cohorts:
        for t, pk in c["picks"].items():
            s = prices.get(t) or {}
            cand = [x for x in s if x <= c["date"]]
            if not cand or not pk.get("price"):
                continue
            ref = s[max(cand)]
            ratio = pk["price"] / ref
            if ratio < 0.75 or ratio > 1.33:
                bad_pairs.add((c["date"], t))
                bad_tickers.setdefault(t, 0)
                bad_tickers[t] += 1

    def exit_date(cohort_date, H):
        after = [d for d in cal if d > cohort_date]
        return after[H - 1] if len(after) >= H else None

    factors = {p: {"ic_by_horizon": {}, "n_by_horizon": {}} for p in FACTORS}
    comp_ic = {}
    composite_cuts = {}
    n_cohorts_by_h = {}

    for H in HORIZONS:
        per_cohort = []   # [(cohort, {ticker: excess})]
        for c in cohorts:
            ed = exit_date(c["date"], H)
            if ed is None:
                continue
            spy_exit = spy.get(ed)
            if spy_exit is None or not c.get("bench_price"):
                continue
            bench_ret = spy_exit / c["bench_price"] - 1
            exc = {}
            for t, pk in c["picks"].items():
                if (c["date"], t) in bad_pairs:
                    continue
                px = (prices.get(t) or {}).get(ed)
                if px is None or not pk.get("price"):
                    continue
                exc[t] = (px / pk["price"] - 1) - bench_ret
            if exc:
                per_cohort.append((c, exc))
        n_cohorts_by_h[str(H)] = len(per_cohort)

        # ファクター別＋composite の pooled Spearman IC
        pairs = {p: ([], []) for p in FACTORS + ["composite"]}
        for c, exc in per_cohort:
            for t, e in exc.items():
                pk = c["picks"][t]
                pil = pk.get("pillars", {})
                for p in FACTORS:
                    if p in pil:
                        pairs[p][0].append(pil[p])
                        pairs[p][1].append(e)
                if pk.get("composite") is not None:
                    pairs["composite"][0].append(pk["composite"])
                    pairs["composite"][1].append(e)
        for p in FACTORS:
            ic = _spearman(pairs[p][0], pairs[p][1])
            factors[p]["ic_by_horizon"][str(H)] = round(ic, 3) if ic is not None else None
            factors[p]["n_by_horizon"][str(H)] = len(pairs[p][0])
        cic = _spearman(pairs["composite"][0], pairs["composite"][1])
        comp_ic[str(H)] = round(cic, 3) if cic is not None else None

        # composite順カット（コホート平均）
        def cut_stats(k):
            means, wins = [], []
            for c, exc in per_cohort:
                items = [(c["picks"][t].get("composite"), e) for t, e in exc.items()]
                items = [(s, e) for s, e in items if s is not None]
                if len(items) < k:
                    continue
                items.sort(key=lambda x: -x[0])
                top = [e for _, e in items[:k]]
                means.append(sum(top) / len(top))
                wins.append(sum(1 for e in top if e > 0) / len(top))
            if not means:
                return None
            return {"mean_excess": round(sum(means) / len(means), 4),
                    "win_rate": round(sum(wins) / len(wins), 3),
                    "n_cohorts": len(means)}

        cuts = {f"top{k}": cut_stats(k) for k in (3, 5, 10)}
        allm, allw = [], []
        for c, exc in per_cohort:
            v = list(exc.values())
            allm.append(sum(v) / len(v))
            allw.append(sum(1 for e in v if e > 0) / len(v))
        cuts["all"] = ({"mean_excess": round(sum(allm) / len(allm), 4),
                        "win_rate": round(sum(allw) / len(allw), 3),
                        "n_cohorts": len(per_cohort)} if allm else None)
        cuts["composite_ic"] = comp_ic[str(H)]
        composite_cuts[str(H)] = cuts

    # 安定性と順位（平均ICの降順）
    for p in FACTORS:
        ics = [v for v in factors[p]["ic_by_horizon"].values() if v is not None]
        factors[p]["mean_ic"] = round(sum(ics) / len(ics), 3) if ics else None
        factors[p]["min_ic"] = min(ics) if ics else None
        factors[p]["positive_horizons"] = sum(1 for v in ics if v > 0)
    ranked = sorted(FACTORS, key=lambda p: (factors[p]["mean_ic"] is not None,
                                            factors[p]["mean_ic"] or 0), reverse=True)
    for i, p in enumerate(ranked):
        factors[p]["rank"] = i + 1
    best = ranked[0] if ranked and factors[ranked[0]]["mean_ic"] is not None else None

    empty = sorted({t for c in cohorts for t in c["picks"] if not prices.get(t)})
    notes = [
        f"分割/併合アーティファクト {len(bad_pairs)}件を除外"
        f"（対象ティッカー: {', '.join(sorted(bad_tickers)) or 'なし'}）",
        f"対象コホート数: " + " / ".join(
            f"{H}日={n_cohorts_by_h[str(H)]}" for H in HORIZONS)
        + f"（全{len(cohorts)}件・最終取引日 {last_day}）",
        "コホートは日次で重複するためサンプルは独立ではない。60日は初期コホートのみで期間バイアスが強い。",
        "ICは重み調整には使わない観測指標（学習本体のICとは別集計）。",
    ]
    if empty:
        notes.append(f"価格未取得で採点から漏れたティッカー {len(empty)}件: "
                     f"{', '.join(empty[:10])}{' 他' if len(empty) > 10 else ''}")

    return {
        "updated": dt.datetime.now(dt.timezone.utc).isoformat(),
        "horizons": HORIZONS,
        "factors": factors,
        "composite_cuts": composite_cuts,
        "composite_ic": comp_ic,
        "best_factor": best,
        "notes": notes,
    }


def run(led=None):
    """価格キャッシュを差分更新 → 再採点 → live/factor_sense.json に書く。"""
    if led is None:
        led = load_ledger()
    cohorts = led["cohorts"]
    tickers = sorted({t for c in cohorts for t in c["picks"]} | {"SPY"})
    cache = _load_cache()
    if cohorts:
        need_from = dt.date.fromisoformat(min(c["date"] for c in cohorts)) \
            - dt.timedelta(days=10)
    else:
        need_from = dt.date.today() - dt.timedelta(days=200)
    need_to = dt.date.today() + dt.timedelta(days=2)
    fetched, failed = _ensure_prices(cache, tickers, need_from, need_to)
    cache["updated"] = dt.datetime.now(dt.timezone.utc).isoformat()
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    if failed:
        print(f"  [sense] 価格取得失敗 {len(failed)}件: {', '.join(failed[:5])}")

    result = compute(led, cache["prices"])
    if result is None:
        print("  [sense] SPY価格が無く採点をスキップ")
        return None
    result["fetched_tickers"] = fetched
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    return result


if __name__ == "__main__":
    r = run()
    if r:
        print(f"best_factor={r['best_factor']}")
        for p in FACTORS:
            f = r["factors"][p]
            print(f"  #{f['rank']} {p}: mean_ic={f['mean_ic']} "
                  f"min_ic={f['min_ic']} pos={f['positive_horizons']}/"
                  f"{len(r['horizons'])} ic={f['ic_by_horizon']}")
