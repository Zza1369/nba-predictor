import os
import requests
import pandas as pd
import glob
import warnings
from datetime import datetime, timedelta
from scipy.stats import norm
import numpy as np

warnings.filterwarnings("ignore")

FIXTURES_CSV = "nba_fixtures.csv"
INJURIES_CSV = "nba_injuries.csv"
ODDS_API_KEY = os.environ.get("ODDS_API_KEY")
DUNKAPI_KEY = os.environ.get("DUNKAPI_API_KEY")

TEAM_IDS = {
    "ATL": 1, "BOS": 2, "NOP": 3, "CHI": 4, "CLE": 5, "DAL": 6, "DEN": 7, "DET": 8,
    "GSW": 9, "HOU": 10, "IND": 11, "LAC": 12, "LAL": 13, "MIA": 14, "MIL": 15, "MIN": 16,
    "BKN": 17, "NYK": 18, "ORL": 19, "PHI": 20, "PHX": 21, "POR": 22, "SAC": 23, "SAS": 24,
    "OKC": 25, "UTA": 26, "WAS": 27, "TOR": 28, "MEM": 29, "CHA": 30
}

TEAM_CN = {
    "ATL": "老鹰", "BOS": "凯尔特人", "NOP": "鹈鹕", "CHI": "公牛", "CLE": "骑士", "DAL": "独行侠",
    "DEN": "掘金", "DET": "活塞", "GSW": "勇士", "HOU": "火箭", "IND": "步行者", "LAC": "快船",
    "LAL": "湖人", "MIA": "热火", "MIL": "雄鹿", "MIN": "森林狼", "BKN": "篮网", "NYK": "尼克斯",
    "ORL": "魔术", "PHI": "76人", "PHX": "太阳", "POR": "开拓者", "SAC": "国王", "SAS": "马刺",
    "OKC": "雷霆", "UTA": "爵士", "WAS": "奇才", "TOR": "猛龙", "MEM": "灰熊", "CHA": "黄蜂"
}

ABBR_TO_FULL = {
    "ATL": "Atlanta Hawks", "BOS": "Boston Celtics", "NOP": "New Orleans Pelicans", "CHI": "Chicago Bulls",
    "CLE": "Cleveland Cavaliers", "DAL": "Dallas Mavericks", "DEN": "Denver Nuggets", "DET": "Detroit Pistons",
    "GSW": "Golden State Warriors", "HOU": "Houston Rockets", "IND": "Indiana Pacers", "LAC": "LA Clippers",
    "LAL": "Los Angeles Lakers", "MIA": "Miami Heat", "MIL": "Milwaukee Bucks", "MIN": "Minnesota Timberwolves",
    "BKN": "Brooklyn Nets", "NYK": "New York Knicks", "ORL": "Orlando Magic", "PHI": "Philadelphia 76ers",
    "PHX": "Phoenix Suns", "POR": "Portland Trail Blazers", "SAC": "Sacramento Kings", "SAS": "San Antonio Spurs",
    "OKC": "Oklahoma City Thunder", "UTA": "Utah Jazz", "WAS": "Washington Wizards", "TOR": "Toronto Raptors",
    "MEM": "Memphis Grizzlies", "CHA": "Charlotte Hornets"
}

STD_DEV_SPREAD = 12.5
STD_DEV_TOTAL = 18.0

# 默认盘口融合：理论40% + 市场60%
WEIGHT_THEORY = 0.40
WEIGHT_MARKET = 0.60

# 伤病或ESPN降级时：理论降权，盘口主导
WEIGHT_THEORY_RISK = 0.25
WEIGHT_MARKET_RISK = 0.75

# 严重背离时盘口接管
WEIGHT_THEORY_DIVERGE = 0.15
WEIGHT_MARKET_DIVERGE = 0.85
DIVERGE_THRESHOLD = 8.0
HIGH_RISK_THRESHOLD = 12.0

# 伤病系数阻尼：避免单场波动过大（偏离1.0的幅度打5折）
INJ_DAMP = 0.50


def push_to_wechat(md_text):
    key = os.environ.get("SERVERCHAN_KEY")
    if not key:
        return
    try:
        requests.post(
            f"https://sctapi.ftqq.com/{key}.send",
            data={"title": f"🏀 NBA量化与战绩 {datetime.now().strftime('%m月%d日')}", "desp": md_text},
            timeout=10
        )
    except Exception as e:
        print(f"微信异常: {e}")


def safe_median(vals, default=None):
    if not vals:
        return default
    return float(np.median(vals))


def ev_kelly_tag(prob, odds, label, risk_flag=False):
    if odds is None or odds <= 1.0:
        return ""
    ev = prob * odds - 1.0
    kelly = max(0.0, ((prob * odds - 1.0) / (odds - 1.0)) * 0.5)
    if ev > 0.35:
        return f"⚠️ {label}异常高EV({ev:.1%},诱盘陷阱,放弃)"
    if ev > 0.05:
        if risk_flag:
            return f"{label}EV +{ev:.1%} (伤病/降级场次,谨慎)"
        return f"{label}EV +{ev:.1%} (凯利 {kelly:.1%})"
    return ""


def load_injuries():
    injuries = {}
    try:
        df = pd.read_csv(INJURIES_CSV, encoding="utf-8-sig")
        for _, row in df.iterrows():
            team = str(row.get("team", "")).strip()
            if not team:
                continue
            atk = float(row["attack_mult"]) if pd.notna(row.get("attack_mult")) else 1.0
            dfn = float(row["defense_mult"]) if pd.notna(row.get("defense_mult")) else 1.0
            # 阻尼：避免用户输入0.8之类导致单场巨幅波动
            atk_eff = 1.0 + (atk - 1.0) * INJ_DAMP
            dfn_eff = 1.0 + (dfn - 1.0) * INJ_DAMP
            injuries[team.upper()] = {"attack": atk_eff, "defense": dfn_eff, "raw_attack": atk, "raw_defense": dfn}
            injuries[team] = injuries[team.upper()]
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"NBA伤病文件解析失败: {e}")
    return injuries


def get_inj(injuries, abbr, cn_name, full_name):
    for k in [abbr.upper(), cn_name, full_name]:
        if k in injuries:
            return injuries[k]
    return {"attack": 1.0, "defense": 1.0, "raw_attack": 1.0, "raw_defense": 1.0}


# ================= 方案 A：DunkAPI 高阶数据 =================
def get_dunkapi_stats():
    if not DUNKAPI_KEY:
        print("⚠️ 未配置 DUNKAPI_API_KEY")
        return {}, 114.5

    print("正在通过 DunkAPI 拉取全联盟高阶数据...")
    stats_dict = {}
    league_avg_ortg = 114.5

    url = "https://mcp.dunkapi.com/v1/get_team_stats"
    headers = {"x-api-key": DUNKAPI_KEY, "Content-Type": "application/json"}
    payload = {"season": 2026, "league": "nba"}

    try:
        r = requests.post(url, headers=headers, json=payload, timeout=30)
        if r.status_code != 200:
            print(f"❌ DunkAPI 返回状态码 {r.status_code}")
            return {}, 114.5

        data = r.json()
        teams_data = data.get("data", {}).get("teams", [])
        if not teams_data:
            print("❌ DunkAPI 返回数据为空")
            return {}, 114.5

        ortgs = [t.get("off_rating", 0) for t in teams_data if t.get("off_rating")]
        if ortgs:
            league_avg_ortg = sum(ortgs) / len(ortgs)

        for t in teams_data:
            abbr = t.get("abbrev", "").upper()
            if not abbr:
                continue
            stats_dict[abbr] = {
                "name": TEAM_CN.get(abbr, abbr),
                "ortg": float(t.get("off_rating", 0)),
                "drtg": float(t.get("def_rating", 0)),
                "pace": float(t.get("pace", 100))
            }

        print(f"✅ DunkAPI 高阶数据拉取成功！球队数: {len(stats_dict)}")
        return stats_dict, league_avg_ortg

    except Exception as e:
        print(f"❌ DunkAPI 请求失败: {e}")
        return {}, 114.5


# ================= 方案 B：ESPN 基础数据兜底 =================
def get_espn_team_stat(team_abbr):
    team_id = TEAM_IDS.get(team_abbr.upper())
    if not team_id:
        return None
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}"
    try:
        r = requests.get(url, timeout=10)
        data = r.json()
        stats = data.get("team", {}).get("record", {}).get("items", [])[0].get("stats", [])
        ppg, opp_ppg = 110.0, 110.0
        for stat in stats:
            if stat.get("name") == "avgPoints":
                ppg = float(stat.get("value"))
            elif stat.get("name") == "avgPointsAgainst":
                opp_ppg = float(stat.get("value"))
        return {"name": TEAM_CN.get(team_abbr.upper(), team_abbr), "ppg": ppg, "opp_ppg": opp_ppg}
    except Exception:
        return None


# ================= 赔率：h2h + spreads + totals =================
def fetch_all_nba_odds():
    if not ODDS_API_KEY:
        return {}
    print("正在批量拉取全联盟 NBA 赔率...")
    params = {
        "apiKey": ODDS_API_KEY,
        "regions": "us",
        "markets": "h2h,spreads,totals",
        "oddsFormat": "decimal"
    }
    cache = {}
    pref_books = ["pinnacle", "draftkings", "fanduel", "bet365"]

    try:
        r = requests.get(
            "https://api.the-odds-api.com/v4/sports/basketball_nba/odds/",
            params=params, timeout=15
        )
        if r.status_code != 200:
            return {}
        matches = r.json()

        for m in matches:
            h_full = m["home_team"]
            a_full = m["away_team"]

            h2h_h, h2h_a = [], []
            spread_h_lines, spread_a_lines = [], []
            spread_h_prices, spread_a_prices = [], []
            total_lines, over_prices, under_prices = [], [], []

            books = sorted(
                m.get("bookmakers", []),
                key=lambda b: pref_books.index(b["key"]) if b["key"] in pref_books else 99
            )

            for b in books:
                if b["key"] not in pref_books:
                    continue
                for market in b.get("markets", []):
                    mkey = market["key"]
                    outcomes = market.get("outcomes", [])

                    if mkey == "h2h":
                        for out in outcomes:
                            if out.get("name") == h_full and out.get("price"):
                                h2h_h.append(float(out["price"]))
                            elif out.get("name") == a_full and out.get("price"):
                                h2h_a.append(float(out["price"]))

                    elif mkey == "spreads":
                        for out in outcomes:
                            if out.get("point") is None:
                                continue
                            if out.get("name") == h_full:
                                spread_h_lines.append(float(out["point"]))
                                if out.get("price"):
                                    spread_h_prices.append(float(out["price"]))
                            elif out.get("name") == a_full:
                                spread_a_lines.append(float(out["point"]))
                                if out.get("price"):
                                    spread_a_prices.append(float(out["price"]))

                    elif mkey == "totals":
                        ov_p = un_p = None
                        ov_px = un_px = None
                        for out in outcomes:
                            nm = str(out.get("name", "")).lower()
                            if nm == "over" and out.get("point") is not None:
                                ov_p = float(out["point"])
                                if out.get("price"):
                                    ov_px = float(out["price"])
                            elif nm == "under" and out.get("point") is not None:
                                un_p = float(out["point"])
                                if out.get("price"):
                                    un_px = float(out["price"])
                        if ov_p is not None and un_p is not None:
                            total_lines.append((ov_p + un_p) / 2.0)
                            if ov_px:
                                over_prices.append(ov_px)
                            if un_px:
                                under_prices.append(un_px)
                        elif ov_p is not None or un_p is not None:
                            total_lines.append(ov_p if ov_p is not None else un_p)

            res = {
                "h2h": {"h": safe_median(h2h_h), "a": safe_median(h2h_a)},
                "spreads": {
                    "h_line": safe_median(spread_h_lines),
                    "a_line": safe_median(spread_a_lines),
                    "h_price": safe_median(spread_h_prices),
                    "a_price": safe_median(spread_a_prices),
                },
                "totals": {
                    "line": safe_median(total_lines),
                    "over_price": safe_median(over_prices),
                    "under_price": safe_median(under_prices),
                }
            }

            if res["h2h"]["h"] or res["spreads"]["h_line"] is not None or res["totals"]["line"] is not None:
                cache[f"{h_full}||{a_full}"] = res

    except Exception as e:
        print(f"拉取 NBA 赔率异常: {e}")

    return cache


def get_actual_results(date_str):
    fmt_date = date_str.replace("-", "")
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={fmt_date}"
    results = {}
    try:
        r = requests.get(url, timeout=10)
        events = r.json().get("events", [])
        for ev in events:
            comp = ev.get("competitions", [])[0]
            status = comp.get("status", {})
            if not status.get("type", {}).get("completed", False):
                continue
            competitors = comp.get("competitors", [])
            if len(competitors) == 2:
                home = next((c for c in competitors if c["homeAway"] == "home"), None)
                away = next((c for c in competitors if c["homeAway"] == "away"), None)
                if home and away and "score" in home and "score" in away:
                    h_score, a_score = int(home["score"]), int(away["score"])
                    results[f"{home['team']['abbreviation']}||{away['team']['abbreviation']}"] = (h_score, a_score)
    except Exception:
        pass
    return results


def trend_label(hist, total_rate):
    if len(hist) < 10:
        return "样本不足"
    recent = sum(hist[-10:]) / 10.0
    if recent < total_rate - 0.15:
        return "↓连降"
    if recent > total_rate + 0.15:
        return "↑回升"
    return "→持平"


def get_performance_report():
    pred_files = sorted(glob.glob("nba_predictions_*.csv"))
    if not pred_files:
        return "📊 历史战绩：暂无记录\n"

    total = win_hits = spread_hits = ou_hits = total_hits = 0
    ou_total = 0
    spread_profit = ou_profit = 0.0
    spread_bets = ou_bets = 0

    history_wl, history_spread, history_ou, history_total = [], [], [], []
    details = []
    seen_matches = set()

    for f in pred_files:
        date_str = f.replace("nba_predictions_", "").replace(".csv", "")
        try:
            pred_date = datetime.strptime(date_str, "%Y-%m-%d")
            df = pd.read_csv(f, encoding="utf-8-sig")
            actuals = {}
            for i in range(3):
                check_date = (pred_date + timedelta(days=i)).strftime("%Y-%m-%d")
                actuals.update(get_actual_results(check_date))

            for _, row in df.iterrows():
                h, a = str(row.get("home", "")).strip(), str(row.get("away", "")).strip()
                if not h or not a:
                    continue
                key = f"{h}||{a}"
                if key not in actuals:
                    continue

                match_id = f"{h}||{a}||{date_str}"
                if match_id in seen_matches:
                    continue
                seen_matches.add(match_id)

                act_h, act_a = actuals[key]
                act_total = act_h + act_a
                act_margin = act_h - act_a

                pred_h = float(row.get("pred_h", 0))
                pred_a = float(row.get("pred_a", 0))
                pred_total_theory = pred_h + pred_a

                pred_h_fused = row.get("pred_h_fused", np.nan)
                pred_a_fused = row.get("pred_a_fused", np.nan)
                total_fused = row.get("total_fused", np.nan)
                spread_fused = row.get("spread_fused", np.nan)

                if pd.notna(total_fused):
                    pred_total = float(total_fused)
                elif pd.notna(pred_h_fused) and pd.notna(pred_a_fused):
                    pred_total = float(pred_h_fused) + float(pred_a_fused)
                else:
                    pred_total = pred_total_theory

                # 胜负
                pred_win = "H" if pred_h > pred_a else "A"
                act_win = "H" if act_h > act_a else "A"
                win_ok = (pred_win == act_win)

                # 让分
                sp_line = row.get("spread_line_h", np.nan)
                sp_pick = str(row.get("spread_pick", "")).strip()
                spread_ok = None
                if pd.notna(sp_line) and sp_pick in ["H", "A"]:
                    sp_line = float(sp_line)
                    spread_ok = (act_margin > -sp_line) if sp_pick == "H" else (act_margin < -sp_line)
                    sp_price = row.get("spread_price_h" if sp_pick == "H" else "spread_price_a", np.nan)
                    if pd.notna(sp_price) and float(sp_price) > 1.0:
                        spread_profit += (float(sp_price) - 1.0) if spread_ok else -1.0
                        spread_bets += 1
                else:
                    spread_ok = (pred_win == act_win)

                # 大小
                total_line = row.get("total_line", np.nan)
                ou_pick_saved = str(row.get("ou_pick", "")).strip()
                ou_ok = None
                if pd.notna(total_line) and ou_pick_saved in ["大", "小"]:
                    total_line = float(total_line)
                    act_over = act_total > total_line
                    ou_ok = (ou_pick_saved == "大" and act_over) or (ou_pick_saved == "小" and not act_over)
                    ou_price = row.get("over_price" if ou_pick_saved == "大" else "under_price", np.nan)
                    if pd.notna(ou_price) and float(ou_price) > 1.0:
                        ou_profit += (float(ou_price) - 1.0) if ou_ok else -1.0
                        ou_bets += 1

                total_diff = act_total - pred_total
                total_ok = abs(total_diff) <= 5.0

                total += 1
                if win_ok:
                    win_hits += 1
                if spread_ok:
                    spread_hits += 1
                if ou_ok is not None:
                    ou_total += 1
                    if ou_ok:
                        ou_hits += 1
                if total_ok:
                    total_hits += 1

                history_wl.append(1 if win_ok else 0)
                history_spread.append(1 if spread_ok else 0)
                if ou_ok is not None:
                    history_ou.append(1 if ou_ok else 0)
                history_total.append(1 if total_ok else 0)

                details.append({
                    "match": f"{TEAM_CN.get(h, h)} vs {TEAM_CN.get(a, a)}",
                    "act": f"{act_h}-{act_a}",
                    "act_total": act_total,
                    "pred_total": pred_total,
                    "total_diff": total_diff,
                    "win": win_ok,
                    "spread": spread_ok,
                    "ou": ou_ok,
                    "total_ok": total_ok,
                })
        except Exception:
            pass

    md = "📊 NBA 历史战绩统计\n\n"
    if total > 0:
        wl_rate = win_hits / total
        sp_rate = spread_hits / total
        ou_rate = ou_hits / ou_total if ou_total > 0 else 0
        total_rate = total_hits / total

        wl_trend = trend_label(history_wl, wl_rate)
        sp_trend = trend_label(history_spread, sp_rate)
        ou_trend = trend_label(history_ou, ou_rate) if ou_total > 0 else "样本不足"
        total_trend = trend_label(history_total, total_rate)

        md += f"已结算 {total} 场\n\n"
        md += f"🎯 胜负命中: {wl_rate:.1%} ({wl_trend})\n\n"
        md += f"⚖️ 让分命中: {sp_rate:.1%} ({sp_trend})"
        if spread_bets > 0:
            md += f" | 模拟ROI: {spread_profit/spread_bets:+.1%}({spread_bets}注)"
        md += "\n\n"
        if ou_total > 0:
            md += f"📈 大小方向: {ou_rate:.1%} ({ou_trend}, {ou_total}场)"
            if ou_bets > 0:
                md += f" | 模拟ROI: {ou_profit/ou_bets:+.1%}({ou_bets}注)"
            md += "\n\n"
        else:
            md += "📈 大小方向: 暂无盘口样本\n\n"
        md += f"🎯 总分±5: {total_rate:.1%} ({total_trend})\n\n"

        md += "近期明细 (最近3场):\n\n"
        for d in details[-3:]:
            diff_str = f"{d['total_diff']:+.1f}"
            ou_mark = "✅" if d["ou"] else ("❌" if d["ou"] is False else "➖")
            md += f"🔸 {d['match']} (实际 {d['act']} | 总{d['act_total']:.0f})\n\n"
            md += (
                f"   胜负{'✅' if d['win'] else '❌'} "
                f"让分{'✅' if d['spread'] else '❌'} "
                f"大小{ou_mark} | "
                f"融合总{d['pred_total']:.1f} vs 实总{d['act_total']:.0f} (差{diff_str}) "
                f"{'✅' if d['total_ok'] else '❌'}\n\n"
            )
    else:
        md += "暂无已结算的比赛。\n\n"
    return md


def fuse_value(theory, market, risk_flag=False):
    if market is None:
        return float(theory), False, False

    market = float(market)
    diff = abs(float(theory) - market)

    if diff >= HIGH_RISK_THRESHOLD:
        return market, True, True
    if diff >= DIVERGE_THRESHOLD:
        return WEIGHT_THEORY_DIVERGE * float(theory) + WEIGHT_MARKET_DIVERGE * market, True, False
    if risk_flag:
        return WEIGHT_THEORY_RISK * float(theory) + WEIGHT_MARKET_RISK * market, False, False
    return WEIGHT_THEORY * float(theory) + WEIGHT_MARKET * market, False, False


# ================= 主流程 =================
def main():
    try:
        fixtures = pd.read_csv(FIXTURES_CSV, encoding="utf-8-sig").dropna(subset=["home", "away"])
    except Exception:
        print("找不到 nba_fixtures.csv")
        return

    league_stats, league_avg_ortg = get_dunkapi_stats()
    is_fallback = len(league_stats) == 0
    if is_fallback:
        print("⚠️ DunkAPI 不可用，已切换至备用方案：ESPN 场均基础数据")

    injuries = load_injuries()
    nba_odds_cache = fetch_all_nba_odds()

    md = f"🏀 NBA 量化预测 ({datetime.now().strftime('%m-%d')})\n\n"
    if is_fallback:
        md += "⚠️ **【注意】DunkAPI 接口异常，本次已自动降级为场均基础算法，大小/让分轻注**\n\n"

    results_to_save = []

    for _, row in fixtures.iterrows():
        h_abbr = str(row["home"]).strip().upper()
        a_abbr = str(row["away"]).strip().upper()
        if h_abbr not in TEAM_CN or a_abbr not in TEAM_CN:
            continue

        h_cn = TEAM_CN.get(h_abbr, h_abbr)
        a_cn = TEAM_CN.get(a_abbr, a_abbr)
        h_full = ABBR_TO_FULL.get(h_abbr, h_abbr)
        a_full = ABBR_TO_FULL.get(a_abbr, a_abbr)

        api_data = None
        for ck, odds in nba_odds_cache.items():
            c_h, c_a = ck.split("||")
            if (h_full.lower() in c_h.lower() or c_h.lower() in h_full.lower()) and \
               (a_full.lower() in c_a.lower() or c_a.lower() in a_full.lower()):
                api_data = odds
                break

        if api_data:
            oh = api_data.get("h2h", {}).get("h")
            oa = api_data.get("h2h", {}).get("a")
            mkt_spread_h = api_data.get("spreads", {}).get("h_line")
            mkt_spread_a = api_data.get("spreads", {}).get("a_line")
            mkt_spread_h_price = api_data.get("spreads", {}).get("h_price")
            mkt_spread_a_price = api_data.get("spreads", {}).get("a_price")
            mkt_total = api_data.get("totals", {}).get("line")
            mkt_over_price = api_data.get("totals", {}).get("over_price")
            mkt_under_price = api_data.get("totals", {}).get("under_price")
        else:
            oh = oa = None
            mkt_spread_h = mkt_spread_a = None
            mkt_spread_h_price = mkt_spread_a_price = None
            mkt_total = mkt_over_price = mkt_under_price = None

        if mkt_spread_h is None and mkt_spread_a is not None:
            mkt_spread_h = -float(mkt_spread_a)
        if mkt_spread_a is None and mkt_spread_h is not None:
            mkt_spread_a = -float(mkt_spread_h)

        match_fallback = is_fallback
        h_inj = get_inj(injuries, h_abbr, h_cn, h_full)
        a_inj = get_inj(injuries, a_abbr, a_cn, a_full)
        inj_adjusted = (
            h_inj["attack"] != 1.0 or h_inj["defense"] != 1.0 or
            a_inj["attack"] != 1.0 or a_inj["defense"] != 1.0
        )
        risk_flag = match_fallback or inj_adjusted

        if not is_fallback:
            h_stat = league_stats.get(h_abbr)
            a_stat = league_stats.get(a_abbr)
            if not h_stat or not a_stat:
                h_stat_espn = get_espn_team_stat(h_abbr)
                a_stat_espn = get_espn_team_stat(a_abbr)
                if not h_stat_espn or not a_stat_espn:
                    continue
                h_expected = (h_stat_espn["ppg"] * h_inj["attack"] + a_stat_espn["opp_ppg"] * a_inj["defense"]) / 2.0 + 2.5
                a_expected = (a_stat_espn["ppg"] * a_inj["attack"] + h_stat_espn["opp_ppg"] * h_inj["defense"]) / 2.0 - 2.5
                h_name, a_name = h_stat_espn["name"], a_stat_espn["name"]
                match_fallback = True
                risk_flag = True
            else:
                game_pace = (h_stat["pace"] + a_stat["pace"]) / 2.0
                h_ortg = h_stat["ortg"] * h_inj["attack"]
                h_drtg = h_stat["drtg"] * h_inj["defense"]
                a_ortg = a_stat["ortg"] * a_inj["attack"]
                a_drtg = a_stat["drtg"] * a_inj["defense"]
                h_expected = (h_ortg * a_drtg / league_avg_ortg) * (game_pace / 100.0) + 2.5
                a_expected = (a_ortg * h_drtg / league_avg_ortg) * (game_pace / 100.0) - 2.5
                h_name, a_name = h_stat["name"], a_stat["name"]
        else:
            h_stat_espn = get_espn_team_stat(h_abbr)
            a_stat_espn = get_espn_team_stat(a_abbr)
            if not h_stat_espn or not a_stat_espn:
                continue
            h_expected = (h_stat_espn["ppg"] * h_inj["attack"] + a_stat_espn["opp_ppg"] * a_inj["defense"]) / 2.0 + 2.5
            a_expected = (a_stat_espn["ppg"] * a_inj["attack"] + h_stat_espn["opp_ppg"] * h_inj["defense"]) / 2.0 - 2.5
            h_name, a_name = h_stat_espn["name"], a_stat_espn["name"]
            match_fallback = True

        theory_spread = h_expected - a_expected
        theory_total = h_expected + a_expected

        # 盘口主队分差
        market_spread_home = None
        if mkt_spread_h is not None:
            market_spread_home = -float(mkt_spread_h)
        elif mkt_spread_a is not None:
            market_spread_home = float(mkt_spread_a)

        spread_fused, spread_diverged, spread_high_risk = fuse_value(theory_spread, market_spread_home, risk_flag)
        total_fused, total_diverged, total_high_risk = fuse_value(theory_total, mkt_total, risk_flag)

        # 融合后的主客比分
        h_fused = (total_fused + spread_fused) / 2.0
        a_fused = (total_fused - spread_fused) / 2.0

        # 概率
        home_win_prob = 1.0 - norm.cdf(0, loc=spread_fused, scale=STD_DEV_SPREAD)
        away_win_prob = 1.0 - home_win_prob

        if mkt_spread_h is not None:
            cover_threshold = -float(mkt_spread_h)
            home_cover_prob = 1.0 - norm.cdf(cover_threshold, loc=spread_fused, scale=STD_DEV_SPREAD)
            spread_pick = "H" if home_cover_prob >= 0.5 else "A"
        else:
            home_cover_prob = home_win_prob
            spread_pick = "H" if spread_fused >= 0 else "A"
        away_cover_prob = 1.0 - home_cover_prob

        if mkt_total is not None:
            total_line = float(mkt_total)
            over_prob = 1.0 - norm.cdf(total_line, loc=total_fused, scale=STD_DEV_TOTAL)
            ou_pick = "大" if over_prob >= 0.5 else "小"
        else:
            total_line = np.nan
            over_prob = 0.5
            ou_pick = ""

        abs_spread = abs(spread_fused)
        prob_1_5 = norm.cdf(5, loc=abs_spread, scale=STD_DEV_SPREAD) - norm.cdf(0, loc=abs_spread, scale=STD_DEV_SPREAD)
        prob_6_10 = norm.cdf(10, loc=abs_spread, scale=STD_DEV_SPREAD) - norm.cdf(5, loc=abs_spread, scale=STD_DEV_SPREAD)
        prob_11_15 = norm.cdf(15, loc=abs_spread, scale=STD_DEV_SPREAD) - norm.cdf(10, loc=abs_spread, scale=STD_DEV_SPREAD)
        win_team = h_name if spread_fused > 0 else a_name

        # ================= 输出 =================
        md += f"【{h_name}(主) vs {a_name}(客)】\n\n"
        if match_fallback:
            md += "⚠️ **ESPN降级场次：无高阶Pace/ORtg，盘口权重提高**\n\n"
        if inj_adjusted:
            md += f"🚑 **伤病修正(已阻尼50%)**: {h_cn}(攻{h_inj['attack']:.2f}/防{h_inj['defense']:.2f}) | {a_cn}(攻{a_inj['attack']:.2f}/防{a_inj['defense']:.2f})\n\n"

        md += f"📊 理论比分：{h_expected:.1f} - {a_expected:.1f} | 理论分差：{theory_spread:+.1f}\n\n"
        md += f"🔗 融合比分：{h_fused:.1f} - {a_fused:.1f} | 融合分差：{spread_fused:+.1f} | 融合总分：{total_fused:.1f}\n\n"

        if mkt_spread_h is not None:
            if mkt_spread_h < 0:
                sp_desc = f"主让 {abs(mkt_spread_h):.1f}"
            elif mkt_spread_h > 0:
                sp_desc = f"主受让 {mkt_spread_h:.1f}"
            else:
                sp_desc = "平手"
            md += f"⚖️ 盘口让分：{sp_desc} (主 {mkt_spread_h:+.1f} / 客 {mkt_spread_a:+.1f})\n\n"
            pick_label = f"主赢盘({h_name})" if spread_pick == "H" else f"客赢盘({a_name})"
            pick_prob = home_cover_prob if spread_pick == "H" else away_cover_prob
            md += f"🎯 让分方向：**{pick_label} {pick_prob:.1%}** | 主赢盘 {home_cover_prob:.1%} / 客赢盘 {away_cover_prob:.1%}\n\n"

            sp_ev_h = ev_kelly_tag(home_cover_prob, mkt_spread_h_price, f"主让分({h_name})", risk_flag)
            sp_ev_a = ev_kelly_tag(away_cover_prob, mkt_spread_a_price, f"客让分({a_name})", risk_flag)
            if spread_high_risk:
                md += f"⚠️ **【让分严重背离】理论 {theory_spread:+.1f} vs 盘口 {market_spread_home:+.1f}，已完全信盘口**\n\n"
            elif spread_diverged:
                md += f"⚠️ **【让分背离】理论 {theory_spread:+.1f} vs 盘口 {market_spread_home:+.1f}，已向盘口收缩**\n\n"
            if sp_ev_h:
                md += f"🔥🔥 **{sp_ev_h}** 🔥🔥\n\n"
            if sp_ev_a:
                md += f"🔥🔥 **{sp_ev_a}** 🔥🔥\n\n"
        else:
            md += f"⚖️ 让分：无盘口 | 参考融合分差 {spread_fused:+.1f}\n\n"

        if oh and oa:
            h_ev_tag = ev_kelly_tag(home_win_prob, oh, "主胜", risk_flag)
            a_ev_tag = ev_kelly_tag(away_win_prob, oa, "客胜", risk_flag)
            if h_ev_tag:
                md += f"🔥 {h_ev_tag}\n\n"
            if a_ev_tag:
                md += f"🔥 {a_ev_tag}\n\n"
        md += f"🏀 胜负参考：主胜 {home_win_prob:.1%} | 客胜 {away_win_prob:.1%}\n\n"
        md += f"🔮 分差区间：{win_team}赢 1-5分({prob_1_5:.1%}) | 6-10分({prob_6_10:.1%}) | 11-15分({prob_11_15:.1%})\n\n"

        md += f"📈 理论总分：{theory_total:.1f} | 盘口：{mkt_total if mkt_total is not None else '无'} | 融合总分：{total_fused:.1f}\n\n"
        if total_high_risk:
            md += f"⚠️ **【防诱盘高危】总分严重背离！(理论 {theory_total:.1f} vs 盘口 {mkt_total:.1f})，已完全信盘口，建议放弃本场大小分！**\n\n"
        elif total_diverged:
            md += f"⚠️ **【防诱盘警告】总分背离(理论 {theory_total:.1f} vs 盘口 {mkt_total:.1f})，已向盘口收缩，轻注**\n\n"

        if ou_pick:
            md += f"🥅 大小方向：**{ou_pick} {max(over_prob, 1-over_prob):.1%}** | 大 {over_prob:.1%} / 小 {1-over_prob:.1%}\n\n"
            if not total_high_risk:
                ov_ev_tag = ev_kelly_tag(over_prob, mkt_over_price, "大分", risk_flag)
                un_ev_tag = ev_kelly_tag(1 - over_prob, mkt_under_price, "小分", risk_flag)
                if ov_ev_tag:
                    md += f"🔥🔥 **{ov_ev_tag}** 🔥🔥\n\n"
                if un_ev_tag:
                    md += f"🔥🔥 **{un_ev_tag}** 🔥🔥\n\n"
        else:
            md += "🥅 大小方向：无盘口，跳过\n\n"

        if risk_flag and not total_high_risk:
            md += "💡 伤病/降级场次：盘口权重已提高至75%，仍建议轻注。\n\n"

        results_to_save.append({
            "home": h_abbr,
            "away": a_abbr,
            "pred_h": round(h_expected, 2),
            "pred_a": round(a_expected, 2),
            "pred_h_fused": round(h_fused, 2),
            "pred_a_fused": round(a_fused, 2),
            "spread_fused": round(spread_fused, 2),
            "spread_line_h": round(float(mkt_spread_h), 2) if mkt_spread_h is not None else np.nan,
            "spread_price_h": mkt_spread_h_price if mkt_spread_h_price is not None else np.nan,
            "spread_price_a": mkt_spread_a_price if mkt_spread_a_price is not None else np.nan,
            "spread_pick": spread_pick if mkt_spread_h is not None else "",
            "total_line": round(total_line, 2) if pd.notna(total_line) else np.nan,
            "total_fused": round(total_fused, 2),
            "over_price": mkt_over_price if mkt_over_price is not None else np.nan,
            "under_price": mkt_under_price if mkt_under_price is not None else np.nan,
            "ou_pick": ou_pick,
            "h2h_h_odds": oh if oh is not None else np.nan,
            "h2h_a_odds": oa if oa is not None else np.nan,
            "is_fallback": bool(match_fallback),
            "inj_adjusted": bool(inj_adjusted),
        })

    if results_to_save:
        pd.DataFrame(results_to_save).to_csv(
            f"nba_predictions_{datetime.now().strftime('%Y-%m-%d')}.csv",
            index=False, encoding="utf-8-sig"
        )

    md += "-------------------\n\n"
    md += get_performance_report()
    push_to_wechat(md)


if __name__ == "__main__":
    main()
