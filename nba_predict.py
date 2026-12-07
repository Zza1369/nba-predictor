import os
import requests
import pandas as pd
import glob
import time
from datetime import datetime, timedelta
from scipy.stats import norm

# 引入官方库
from nba_api.stats.endpoints import leaguedashteamstats

FIXTURES_CSV = "nba_fixtures.csv"
ODDS_API_KEY = os.environ.get("ODDS_API_KEY")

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

def push_to_wechat(md_text):
    key = os.environ.get("SERVERCHAN_KEY")
    if not key: return
    try:
        requests.post(f"https://sctapi.ftqq.com/{key}.send", data={"title": f"🏀 NBA量化与战绩 {datetime.now().strftime('%m月%d日')}", "desp": md_text}, timeout=10)
    except Exception as e:
        print(f"微信异常: {e}")

# 👇 保险机制 1：带重试的高阶数据抓取
def get_league_advanced_stats():
    print("正在从 NBA 官方拉取全联盟百回合高阶数据...")
    stats_dict = {}
    league_avg_ortg = 114.5
    
    for attempt in range(3):
        try:
            stats = leaguedashteamstats.LeagueDashTeamStats(
                season='2025-26', 
                measure_type_detailed_defense='Advanced',
                timeout=15 # 超时设短一点，方便快速重试
            )
            df = stats.get_data_frames()[0]
            league_avg_ortg = df['OFF_RATING'].mean()
            
            for _, row in df.iterrows():
                team_name = row['TEAM_NAME']
                abbr = next((k for k, v in ABBR_TO_FULL.items() if v == team_name), None)
                if not abbr: continue
                
                stats_dict[abbr] = {
                    "name": TEAM_CN.get(abbr, abbr),
                    "ortg": float(row['OFF_RATING']),
                    "drtg": float(row['DEF_RATING']),
                    "pace": float(row['PACE'])
                }
            print(f"成功获取高阶数据（尝试次数: {attempt+1}）")
            return stats_dict, league_avg_ortg
        except Exception as e:
            print(f"第 {attempt+1} 次拉取高阶数据失败: {e}")
            time.sleep(2) # 歇2秒再试
            
    print("❌ 3次尝试均失败，将自动降级使用基础数据。")
    return {}, 114.5

# 👇 保险机制 2：降级方案的基础数据抓取 (备用)
def get_espn_team_stat(team_abbr):
    team_id = TEAM_IDS.get(team_abbr.upper())
    if not team_id: return None
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}"
    try:
        r = requests.get(url, timeout=10)
        data = r.json()
        stats = data.get("team", {}).get("record", {}).get("items", [])[0].get("stats", [])
        ppg, opp_ppg = 110.0, 110.0
        for stat in stats:
            if stat.get("name") == "avgPoints": ppg = float(stat.get("value"))
            elif stat.get("name") == "avgPointsAgainst": opp_ppg = float(stat.get("value"))
        return {"name": TEAM_CN.get(team_abbr.upper(), team_abbr), "ppg": ppg, "opp_ppg": opp_ppg}
    except Exception:
        return None

def fetch_all_nba_odds():
    if not ODDS_API_KEY: return {}
    print("正在批量拉取全联盟 NBA 赔率...")
    params = {"apiKey": ODDS_API_KEY, "regions": "us", "markets": "h2h,totals", "oddsFormat": "decimal"}
    cache = {}
    try:
        r = requests.get(f"https://api.the-odds-api.com/v4/sports/basketball_nba/odds/", params=params, timeout=15)
        if r.status_code != 200: return {}
        matches = r.json()
        for m in matches:
            h_full = m["home_team"]
            a_full = m["away_team"]
            res = {"h2h": {}, "totals": {}}
            for b in m.get("bookmakers", []):
                if b["key"] in ["pinnacle", "draftkings", "fanduel", "bet365"]:
                    for market in b.get("markets", []):
                        if market["key"] == "h2h":
                            for out in market["outcomes"]:
                                if out["name"] == h_full: res["h2h"]["h"] = out["price"]
                                elif out["name"] == a_full: res["h2h"]["a"] = out["price"]
                        elif market["key"] == "totals":
                            res["totals"]["line"] = market["outcomes"][0].get("point")
                    if res["h2h"]: break
            if res["h2h"]: 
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
            if not status.get("type", {}).get("completed", False): continue
            competitors = comp.get("competitors", [])
            if len(competitors) == 2:
                home = next((c for c in competitors if c["homeAway"] == "home"), None)
                away = next((c for c in competitors if c["homeAway"] == "away"), None)
                if home and away and "score" in home and "score" in away:
                    h_score, a_score = int(home["score"]), int(away["score"])
                    results[f"{home['team']['abbreviation']}||{away['team']['abbreviation']}"] = (h_score, a_score)
    except Exception: pass
    return results

def get_performance_report():
    pred_files = sorted(glob.glob("nba_predictions_*.csv"))
    if not pred_files: return "📊 历史战绩：暂无记录\n"

    total, win_hits, ou_hits = 0, 0, 0
    history_wl, history_ou = [], []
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
                h, a = row["home"], row["away"]
                key = f"{h}||{a}"
                if key in seen_matches: continue
                if key in actuals:
                    act_h, act_a = actuals[key]
                    pred_h, pred_a = row["pred_h"], row["pred_a"]
                    
                    pred_win = "H" if pred_h > pred_a else "A"
                    act_win = "H" if act_h > act_a else "A"
                    win_ok = (pred_win == act_win)
                    
                    total_line = row.get("total_line", 225.5)
                    pred_over = (pred_h + pred_a) > total_line
                    act_over = (act_h + act_a) > total_line
                    ou_ok = (pred_over == act_over)

                    total += 1
                    if win_ok: win_hits += 1
                    if ou_ok: ou_hits += 1
                    
                    history_wl.append(1 if win_ok else 0)
                    history_ou.append(1 if ou_ok else 0)
                    seen_matches.add(key)
                    
                    details.append({
                        "match": f"{TEAM_CN.get(h, h)} vs {TEAM_CN.get(a, a)}", 
                        "act": f"{act_h}-{act_a}", "win": win_ok, "ou": ou_ok
                    })
        except Exception: pass

    md = "📊 NBA 历史战绩统计\n\n"
    if total > 0:
        wl_rate = win_hits/total
        ou_rate = ou_hits/total
        
        wl_trend, ou_trend = "样本不足", "样本不足"
        if len(history_wl) >= 10:
            recent_wl = sum(history_wl[-10:]) / 10
            recent_ou = sum(history_ou[-10:]) / 10
            if recent_wl < wl_rate - 0.15: wl_trend = "↓连降"
            elif recent_wl > wl_rate + 0.15: wl_trend = "↑回升"
            else: wl_trend = "→持平"
                
            if recent_ou < ou_rate - 0.15: ou_trend = "↓连降"
            elif recent_ou > ou_rate + 0.15: ou_trend = "↑回升"
            else: ou_trend = "→持平"

        md += f"已结算 {total} 场 | 🎯 胜负: {wl_rate:.1%} ({wl_trend}) | 📈 大小: {ou_rate:.1%} ({ou_trend})\n\n"
        for d in details[-3:]:
            md += f"🔸 {d['match']} (实际 {d['act']}) | 胜负{'✅' if d['win'] else '❌'} | 大小{'✅' if d['ou'] else '❌'}\n\n"
    else:
        md += "暂无已结算的比赛。\n\n"
    return md

def main():
    try:
        fixtures = pd.read_csv(FIXTURES_CSV, encoding="utf-8-sig")
    except:
        print("找不到 nba_fixtures.csv")
        return

    # 1. 先尝试获取高阶数据
    league_stats, league_avg_ortg = get_league_advanced_stats()
    
    # 判断是否降级
    is_fallback = len(league_stats) == 0
    if is_fallback:
        print("⚠️ 启用备用数据源（ESPN场均得分）...")
        
    nba_odds_cache = fetch_all_nba_odds()

    md = f"🏀 NBA 量化预测 ({datetime.now().strftime('%m-%d')})\n\n"
    if is_fallback:
        md += "⚠️ **【注意】NBA官方接口超时，本次已自动降级为场均基础算法**\n\n"

    results_to_save = []

    for _, row in fixtures.iterrows():
        h_abbr = str(row['home']).strip().upper()
        a_abbr = str(row['away']).strip().upper()
        
        h_full = ABBR_TO_FULL.get(h_abbr, h_abbr)
        a_full = ABBR_TO_FULL.get(a_abbr, a_abbr)
        
        api_data = None
        for ck, odds in nba_odds_cache.items():
            c_h, c_a = ck.split("||")
            if (h_full.lower() in c_h.lower() or c_h.lower() in h_full.lower()) and \
               (a_full.lower() in c_a.lower() or c_a.lower() in a_full.lower()):
                api_data = odds
                break

        if api_data and "h" in api_data.get("h2h", {}):
            oh = api_data["h2h"]["h"]
            oa = api_data["h2h"]["a"]
            total_line = api_data.get("totals", {}).get("line", 225.5)
        else:
            oh, oa, total_line = None, None, 225.5

        # 👇 根据是否有高阶数据，走不同计算逻辑
        if not is_fallback:
            h_stat = league_stats.get(h_abbr)
            a_stat = league_stats.get(a_abbr)
            if not h_stat or not a_stat: continue

            game_pace = (h_stat['pace'] + a_stat['pace']) / 2.0
            h_expected = (h_stat['ortg'] * a_stat['drtg'] / league_avg_ortg) * (game_pace / 100.0) + 2.5
            a_expected = (a_stat['ortg'] * h_stat['drtg'] / league_avg_ortg) * (game_pace / 100.0) - 2.5
            h_name, a_name = h_stat['name'], a_stat['name']
        else:
            # 降级逻辑：使用旧版的场均得分公式
            h_stat = get_espn_team_stat(h_abbr)
            a_stat = get_espn_team_stat(a_abbr)
            if not h_stat or not a_stat: continue
            
            h_expected = (h_stat['ppg'] + a_stat['opp_ppg']) / 2 + 2.5
            a_expected = (a_stat['ppg'] + h_stat['opp_ppg']) / 2 - 2.5
            h_name, a_name = h_stat['name'], a_stat['name']

        spread = h_expected - a_expected
        total = h_expected + a_expected

        home_win_prob = 1 - norm.cdf(0, loc=spread, scale=STD_DEV_SPREAD)
        away_win_prob = 1 - home_win_prob
        over_prob = 1 - norm.cdf(total_line, loc=total, scale=STD_DEV_TOTAL)
        
        abs_spread = abs(spread)
        prob_1_5 = norm.cdf(5, loc=abs_spread, scale=STD_DEV_SPREAD) - norm.cdf(0, loc=abs_spread, scale=STD_DEV_SPREAD)
        prob_6_10 = norm.cdf(10, loc=abs_spread, scale=STD_DEV_SPREAD) - norm.cdf(5, loc=abs_spread, scale=STD_DEV_SPREAD)
        prob_11_15 = norm.cdf(15, loc=abs_spread, scale=STD_DEV_SPREAD) - norm.cdf(10, loc=abs_spread, scale=STD_DEV_SPREAD)

        win_team = h_name if spread > 0 else a_name

        md += f"【{h_name}(主) vs {a_name}(客)】\n\n"
        md += f"📊 预期比分：{h_expected:.1f} - {a_expected:.1f} | 理论让分：{win_team} -{abs(spread):.1f}\n\n"
        md += f"📈 理论总分：{total:.1f} 分 (盘口: {total_line})\n\n"

        if oh and oa:
            ev_h = (home_win_prob * oh) - 1
            ev_a = (away_win_prob * oa) - 1
            kelly_h = max(0, ((home_win_prob * oh - 1) / (oh - 1)) * 0.5) if oh > 1 else 0
            kelly_a = max(0, ((away_win_prob * oa - 1) / (oa - 1)) * 0.5) if oa > 1 else 0

            if ev_h > 0.35: 
                md += f"⚠️ **主胜异常高EV(诱盘陷阱,放弃)**\n\n"
            elif ev_h > 0.05: 
                md += f"🔥🔥 **主胜EV +{ev_h:.1%} (凯利 {kelly_h:.1%})** 🔥🔥\n\n"
                
            if ev_a > 0.35: 
                md += f"⚠️ **客胜异常高EV(诱盘陷阱,放弃)**\n\n"
            elif ev_a > 0.05: 
                md += f"🔥🔥 **客胜EV +{ev_a:.1%} (凯利 {kelly_a:.1%})** 🔥🔥\n\n"
            
            md += f"🎯 胜负概率：主胜 {home_win_prob:.1%} | 客胜 {away_win_prob:.1%}\n\n"
        else:
            md += f"💡 纯数据：主胜 {home_win_prob:.1%} | 客胜 {away_win_prob:.1%}\n\n"
            
        md += f"🔮 分差区间：{win_team}赢 1-5分({prob_1_5:.1%}) | 6-10分({prob_6_10:.1%}) | 11-15分({prob_11_15:.1%})\n\n"
        md += f"🥅 大小概率：大 {over_prob:.1%} | 小 {1-over_prob:.1%}\n\n"

        results_to_save.append({
            "home": h_abbr, "away": a_abbr, 
            "pred_h": h_expected, "pred_a": a_expected,
            "total_line": total_line
        })

    if results_to_save:
        pd.DataFrame(results_to_save).to_csv(f"nba_predictions_{datetime.now().strftime('%Y-%m-%d')}.csv", index=False, encoding="utf-8-sig")

    md += "-------------------\n\n"
    md += get_performance_report()
    push_to_wechat(md)

if __name__ == "__main__":
    main()
