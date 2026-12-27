import streamlit as st
from streamlit_gsheets import GSheetsConnection
import pandas as pd
import random
from datetime import datetime, timedelta
import io
import hmac
from collections import Counter
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")

def now_jst():
    return datetime.now(JST)

st.set_page_config(page_title="TRL日程管理", layout="wide")
st.title("⚾ TRL日程管理")
flash_message = st.session_state.pop("flash_message", None)
if flash_message:
    st.success(flash_message)

# ==========================================
# 0. 管理パスワード認証
# secrets.toml に admin_password を設定すると、アプリ全体に認証がかかる。
# 未設定の場合は誰でも編集できてしまうため警告を表示する。
# ==========================================
def _get_admin_password():
    try:
        return st.secrets.get("admin_password", None)
    except Exception:
        return None

_admin_password = _get_admin_password()
if _admin_password:
    if not st.session_state.get("authenticated", False):
        entered = st.text_input("管理パスワードを入力してください", type="password")
        if entered:
            if hmac.compare_digest(str(entered), str(_admin_password)):
                st.session_state["authenticated"] = True
                st.rerun()
            else:
                st.error("パスワードが違います。")
        st.stop()
else:
    st.warning("⚠️ 管理パスワードが未設定です。URLを知っている人は誰でもデータを編集できます。secrets.toml に admin_password を設定してください。")

# サイドバーに配置する場合のコード例
with st.sidebar:
    st.subheader("アプリ設定")
    if st.button("🔄 データを最新に更新"):
        st.cache_data.clear()
        st.rerun()
    st.info("※反映するにはこのボタンを押してください。")

# ==========================================
# 1. Googleスプレッドシートからの全7シート読込
# ==========================================
conn = st.connection("gsheets", type=GSheetsConnection)

def load_all_data():
    pool_df = conn.read(worksheet="match_pool", ttl=600)
    sched_df = conn.read(worksheet="schedule", ttl=600)
    res_df = conn.read(worksheet="results", ttl=600)
    teams_df = conn.read(worksheet="teams", ttl=600)
    grounds_df = conn.read(worksheet="grounds", ttl=600)
    ng_df = conn.read(worksheet="unavailable_days", ttl=600)
    slots_df = conn.read(worksheet="available_slots", ttl=600)
    return pool_df, sched_df, res_df, teams_df, grounds_df, ng_df, slots_df

pool_df, sched_df, res_df, teams_df, grounds_df, ng_df, slots_df = load_all_data()

def normalize_pool(pool_df, sched_df):
    """match_poolにstatus列（未割り当て/割り当て済み）を持たせる。
    旧形式（status列なし）は未割り当てのみが残っている前提で、
    割り当て済みの試合をscheduleから補って全試合を保持する。"""
    if pool_df is None or pool_df.empty or "team1" not in pool_df.columns:
        return pd.DataFrame(columns=["team1", "team2", "status"])
    pool = pool_df.copy()
    if "status" not in pool.columns:
        pool["status"] = "未割り当て"
        if sched_df is not None and not sched_df.empty and "team1" in sched_df.columns:
            assigned = sched_df[["team1", "team2"]].copy()
            assigned["status"] = "割り当て済み"
            pool = pd.concat([pool, assigned], ignore_index=True)
    pool["status"] = pool["status"].fillna("未割り当て").replace("", "未割り当て")
    return pool[["team1", "team2", "status"]]

def set_pool_status(pool_df, pairs, from_status, to_status):
    """指定した対戦カード（team1, team2）のうち、from_statusの行を1件ずつto_statusに変える。"""
    pool = pool_df.copy()
    for team1, team2 in pairs:
        mask = (pool["team1"] == team1) & (pool["team2"] == team2) & (pool["status"] == from_status)
        indexes = pool.index[mask]
        if len(indexes) > 0:
            pool.loc[indexes[0], "status"] = to_status
    return pool

_pool_needs_migration = "status" not in pool_df.columns and not pool_df.empty
pool_df = normalize_pool(pool_df, sched_df)
if _pool_needs_migration:
    try:
        conn.update(worksheet="match_pool", data=pool_df)
        st.cache_data.clear()
    except Exception:
        pass

# ==========================================
# 1.2 シーズン設定（settingsシート、なければ既定値）
# ==========================================
CORE_SHEETS = ["match_pool", "schedule", "results", "teams", "grounds",
               "unavailable_days", "available_slots"]
DEFAULT_SETTINGS = {
    "season_year": str(datetime.now().year),
    "max_games_per_month": "2",
    "target_month": "",  # 空なら「翌月」を対象月とする
    "ranking_order": "win_pct,wins,goal_diff,h2h",
}

def normalize_int_str(value):
    """スプレッドシートで数値化された値（例: 2026.0）を整数表記の文字列に戻す"""
    text = "" if value is None else str(value).strip()
    if text.endswith(".0") and text[:-2].lstrip("-").isdigit():
        return text[:-2]
    return text

def load_settings():
    settings = dict(DEFAULT_SETTINGS)
    try:
        settings_df = conn.read(worksheet="settings", ttl=600)
        if settings_df is not None and not settings_df.empty and "key" in settings_df.columns:
            for _, row in settings_df.iterrows():
                key = str(row.get("key", "")).strip()
                if key:
                    settings[key] = "" if pd.isna(row.get("value")) else normalize_int_str(row.get("value"))
    except Exception:
        pass  # settingsシートがなくても既定値で動く（後方互換）
    return settings

def save_settings(settings):
    settings_df = pd.DataFrame(
        [{"key": k, "value": v} for k, v in settings.items()]
    )
    conn.update(worksheet="settings", data=settings_df)

SETTINGS = load_settings()
try:
    MAX_GAMES_PER_MONTH = max(1, int(float(SETTINGS.get("max_games_per_month", "2"))))
except (TypeError, ValueError):
    MAX_GAMES_PER_MONTH = 2

# ==========================================
# 1.3 バックアップ／復元
# ==========================================
def current_dataframes():
    return {
        "match_pool": pool_df, "schedule": sched_df, "results": res_df,
        "teams": teams_df, "grounds": grounds_df,
        "unavailable_days": ng_df, "available_slots": slots_df,
    }

def log_operation(action, detail=""):
    """操作履歴を operation_log シートに記録する（失敗しても本処理は止めない）"""
    try:
        try:
            log_df = conn.read(worksheet="operation_log", ttl=0)
            if log_df is None or "timestamp" not in log_df.columns:
                log_df = pd.DataFrame(columns=["timestamp", "action", "detail"])
        except Exception:
            log_df = pd.DataFrame(columns=["timestamp", "action", "detail"])
        log_df = pd.concat([log_df, pd.DataFrame([{
            "timestamp": now_jst().strftime("%Y-%m-%d %H:%M:%S"),
            "action": action,
            "detail": detail,
        }])], ignore_index=True)
        # 直近500件だけ残す
        conn.update(worksheet="operation_log", data=log_df.tail(500))
    except Exception:
        pass

def create_backup(prefix=None, prune=True):
    """全シートを backup_YYYYMMDD_HHMMSS_<sheet> としてコピーし、prefixを返す"""
    if prefix is None:
        prefix = "backup_" + now_jst().strftime("%Y%m%d_%H%M%S")
    for sheet_name, df in current_dataframes().items():
        conn.update(worksheet=f"{prefix}_{sheet_name}", data=df.copy())
    try:
        settings_df = conn.read(worksheet="settings", ttl=0)
        if settings_df is not None and not settings_df.empty:
            conn.update(worksheet=f"{prefix}_settings", data=settings_df)
    except Exception:
        pass
    # 一覧取得用に backup_index シートへ記録する
    # （st.connection 経由ではシート一覧取得のカスタムメソッドが使えないため）
    try:
        index_df = conn.read(worksheet="backup_index", ttl=0)
        if index_df is None or "prefix" not in index_df.columns:
            index_df = pd.DataFrame(columns=["prefix", "created_at"])
    except Exception:
        index_df = pd.DataFrame(columns=["prefix", "created_at"])
    if prefix not in index_df["prefix"].astype(str).tolist():
        index_df = pd.concat(
            [index_df, pd.DataFrame([{"prefix": prefix,
                                      "created_at": now_jst().strftime("%Y-%m-%d %H:%M:%S")}])],
            ignore_index=True,
        )
        conn.update(worksheet="backup_index", data=index_df)
    log_operation("バックアップ作成", prefix)
    if prune:
        try:
            backups = list_backups()
            for old_prefix in backups[5:]:
                delete_backup(old_prefix)
                log_operation("古いバックアップを自動削除", old_prefix)
        except Exception:
            pass
    return prefix

def list_backups():
    """バックアップのprefix一覧を新しい順に返す（backup_indexシート参照）"""
    try:
        index_df = conn.read(worksheet="backup_index", ttl=600)
    except Exception:
        return []
    if index_df is None or index_df.empty or "prefix" not in index_df.columns:
        return []
    prefixes = [str(v).strip() for v in index_df["prefix"].tolist() if str(v).strip()]
    return sorted(set(prefixes), reverse=True)

def delete_backup(prefix):
    """指定バックアップのシート群と backup_index の記録を削除する"""
    # 先に backup_index のレコードを消す（通常接続の読み書きは実績があるため）。
    # これで一覧からは確実に消える。シート削除に失敗しても孤立シートが残るだけ。
    index_df = conn.read(worksheet="backup_index", ttl=0)
    if index_df is not None and "prefix" in index_df.columns:
        index_df = index_df[index_df["prefix"].astype(str).str.strip() != prefix]
        conn.update(worksheet="backup_index", data=index_df)
    titles = [f"{prefix}_{sheet_name}" for sheet_name in CORE_SHEETS + ["settings"]]
    return delete_worksheets_direct(titles)

def delete_worksheets_direct(titles):
    """gspreadを直接使ってシートを削除する（接続クラスのカスタムメソッドに依存しない）"""
    import gspread
    from google.oauth2.service_account import Credentials
    secrets_dict = dict(st.secrets["connections"]["gsheets"])
    url = secrets_dict.get("spreadsheet")
    if "private_key" in secrets_dict:
        secrets_dict["private_key"] = secrets_dict["private_key"].replace("\\n", "\n")
    sa_keys = ["type", "project_id", "private_key_id", "private_key", "client_email",
               "client_id", "auth_uri", "token_uri", "auth_provider_x509_cert_url",
               "client_x509_cert_url", "universe_domain"]
    sa_info = {k: secrets_dict[k] for k in sa_keys if k in secrets_dict}
    scopes = ["https://www.googleapis.com/auth/spreadsheets",
              "https://www.googleapis.com/auth/drive"]
    creds = Credentials.from_service_account_info(sa_info, scopes=scopes)
    client = gspread.authorize(creds)
    sh = client.open_by_url(url)
    deleted = []
    for ws in sh.worksheets():
        if ws.title in titles:
            sh.del_worksheet(ws)
            deleted.append(ws.title)
    return deleted

def _delete_backup_callback(prefix):
    """削除ボタンのコールバック。再描画前に実行されるため一覧に残らない。"""
    try:
        deleted = delete_backup(prefix)
        st.cache_data.clear()
        st.session_state.setdefault("deleted_backup_prefixes", set()).add(prefix)
        st.session_state["backup_flash"] = f"{prefix} を削除しました（{len(deleted)}シート）。"
    except Exception as e:
        st.session_state["backup_flash"] = f"削除に失敗しました: {e}"

def restore_backup(prefix):
    """指定バックアップから全シートを復元する。復元前に現状を自動バックアップする。"""
    safety_prefix = create_backup(prune=False)
    restored = []
    for sheet_name in CORE_SHEETS + ["settings"]:
        try:
            df = conn.read(worksheet=f"{prefix}_{sheet_name}", ttl=0)
        except Exception:
            continue
        if df is None:
            continue
        conn.update(worksheet=sheet_name, data=df)
        restored.append(sheet_name)
    return safety_prefix, restored

# 【重要】読み込み直後に型の不一致を解消
# 文字列 "FALSE" を astype(bool) すると True になってしまうため、明示的に変換する

ARCHIVE_SHEETS = ["schedule", "results", "teams", "match_pool"]

def list_archives():
    """archive_index からアーカイブ済みシーズンの年リストを返す"""
    try:
        index_df = conn.read(worksheet="archive_index", ttl=600)
    except Exception:
        return []
    if index_df is None or index_df.empty or "year" not in index_df.columns:
        return []
    years = [normalize_int_str(y) for y in index_df["year"].dropna().tolist() if normalize_int_str(y)]
    return sorted(set(years), reverse=True)

def archive_current_season(year, dataframes):
    """現在の schedule/results/teams/match_pool を archive_YYYY_* として保存する"""
    for sheet_name in ARCHIVE_SHEETS:
        df = dataframes.get(sheet_name)
        if df is not None:
            conn.update(worksheet=f"archive_{year}_{sheet_name}", data=df)
    # archive_index に記録（同じ年があれば上書き扱いで重複させない）
    try:
        index_df = conn.read(worksheet="archive_index", ttl=0)
        if index_df is None or "year" not in index_df.columns:
            index_df = pd.DataFrame(columns=["year", "created_at"])
    except Exception:
        index_df = pd.DataFrame(columns=["year", "created_at"])
    index_df = index_df[index_df["year"].apply(normalize_int_str) != normalize_int_str(year)]
    index_df = pd.concat([index_df, pd.DataFrame([{
        "year": str(year),
        "created_at": now_jst().strftime("%Y-%m-%d %H:%M:%S"),
    }])], ignore_index=True)
    conn.update(worksheet="archive_index", data=index_df)

def load_archive(year):
    """アーカイブ済みシーズンのデータを読み込む"""
    data = {}
    for sheet_name in ARCHIVE_SHEETS:
        try:
            data[sheet_name] = conn.read(worksheet=f"archive_{year}_{sheet_name}", ttl=600)
        except Exception:
            data[sheet_name] = pd.DataFrame()
    return data


def parse_bool_series(series):
    def _to_bool(v):
        if isinstance(v, bool):
            return v
        if v is None:
            return False
        try:
            if pd.isna(v):
                return False
        except (TypeError, ValueError):
            pass
        if isinstance(v, (int, float)):
            return v != 0
        return str(v).strip().lower() in ("true", "1", "yes", "y", "on", "はい", "可", "○")
    return series.apply(_to_bool).astype(bool)

if 'allow_far' in teams_df.columns:
    teams_df['allow_far'] = parse_bool_series(teams_df['allow_far'])
# 有効/無効フラグ（列がなければ全チーム有効。空欄も有効として扱う）
if 'active' not in teams_df.columns:
    teams_df['active'] = True
else:
    teams_df['active'] = teams_df['active'].apply(
        lambda v: True if pd.isna(v) or str(v).strip() == "" else parse_bool_series(pd.Series([v])).iloc[0]
    ).astype(bool)
if 'is_far' in grounds_df.columns:
    grounds_df['is_far'] = parse_bool_series(grounds_df['is_far'])
if 'active' not in grounds_df.columns:
    grounds_df['active'] = True
else:
    grounds_df['active'] = grounds_df['active'].apply(
        lambda v: True if pd.isna(v) or str(v).strip() == "" else parse_bool_series(pd.Series([v])).iloc[0]
    ).astype(bool)
if 'maps_url' in grounds_df.columns:
    grounds_df['maps_url'] = grounds_df['maps_url'].fillna("").astype(str)

# マスタデータの辞書化・リスト化
all_teams = teams_df['team'].tolist()
active_teams = teams_df.loc[teams_df['active'], 'team'].tolist()
team_allow_far = dict(zip(teams_df['team'], teams_df['allow_far']))
team_leagues = dict(zip(teams_df['team'], teams_df['league'])) 
ground_options = grounds_df.loc[grounds_df['active'], 'name'].tolist()
ground_is_far = dict(zip(grounds_df['name'], grounds_df['is_far']))
ground_maps = dict(zip(grounds_df['name'], grounds_df['maps_url']))

# ==========================================
# 1.5 順位計算・総当たり表用ヘルパー関数
# ==========================================
def get_processed_matches(sched_df, res_df):
    processed = []
    res_dict = {}
    if res_df is not None and not res_df.empty and 'id' in res_df.columns:
        res_dict = res_df.set_index('id').to_dict('index')
        
    for _, row in sched_df.iterrows():
        m_id = row['id']
        t1 = row['team1']
        t2 = row['team2']
        
        res = res_dict.get(m_id, {'status': '未消化', 'score': '-'})
        status = res.get('status', '未消化')
        score_str = str(res.get('score', '-'))
        
        match_info = {
            'id': m_id,
            'date': row.get('date', ''),
            'ground_name': row.get('ground_name', ''),
            'team1': t1,
            'team2': t2,
            'status': status,
            'score': score_str,
            'played': False,
            'score1': 0,
            'score2': 0,
            'winner': None,
            'loser': None,
            'is_draw': False
        }
        
        if status == '通常消化':
            try:
                if '-' in score_str:
                    s1_str, s2_str = score_str.split('-')
                    s1, s2 = int(s1_str), int(s2_str)
                    match_info['score1'] = s1
                    match_info['score2'] = s2
                    match_info['played'] = True
                    if s1 > s2:
                        match_info['winner'] = t1
                        match_info['loser'] = t2
                    elif s1 < s2:
                        match_info['winner'] = t2
                        match_info['loser'] = t1
                    else:
                        match_info['is_draw'] = True
            except Exception:
                pass
                
        elif status == '不戦敗':
            try:
                if '-' in score_str:
                    s1_str, s2_str = score_str.split('-')
                    s1, s2 = int(s1_str), int(s2_str)
                    match_info['score1'] = s1
                    match_info['score2'] = s2
                    match_info['played'] = True
                    if s1 > s2:
                        match_info['winner'] = t1
                        match_info['loser'] = t2
                    elif s1 < s2:
                        match_info['winner'] = t2
                        match_info['loser'] = t1
            except Exception:
                pass
                
        processed.append(match_info)
        
    return processed

def calculate_standings(teams, matches):
    stats = {}
    for team in teams:
        stats[team] = {
            'team': team,
            'played': 0,
            'wins': 0,
            'losses': 0,
            'draws': 0,
            'win_pct': 0.0,
            'goals_for': 0,
            'goals_against': 0,
            'goal_diff': 0,
        }
        
    for m in matches:
        if not m['played']:
            continue
        t1, t2 = m['team1'], m['team2']
        if t1 not in stats or t2 not in stats:
            continue
        
        stats[t1]['played'] += 1
        stats[t2]['played'] += 1
        
        s1, s2 = m['score1'], m['score2']
        stats[t1]['goals_for'] += s1
        stats[t1]['goals_against'] += s2
        stats[t2]['goals_for'] += s2
        stats[t2]['goals_against'] += s1
        
        if m['is_draw']:
            stats[t1]['draws'] += 1
            stats[t2]['draws'] += 1
        elif m['winner'] == t1:
            stats[t1]['wins'] += 1
            stats[t2]['losses'] += 1
        elif m['winner'] == t2:
            stats[t2]['wins'] += 1
            stats[t1]['losses'] += 1

    for team in teams:
        w = stats[team]['wins']
        l = stats[team]['losses']
        if w + l > 0:
            stats[team]['win_pct'] = w / (w + l)
        else:
            stats[team]['win_pct'] = 0.0
        stats[team]['goal_diff'] = stats[team]['goals_for'] - stats[team]['goals_against']

    # 順位決定の優先順位（シーズン設定で変更可能）
    ranking_order = [c.strip() for c in str(SETTINGS.get("ranking_order", "win_pct,wins,goal_diff,h2h")).split(",") if c.strip()]

    def criterion_value(team, criterion):
        if criterion == "goals_against":
            return -stats[team]["goals_against"]
        if criterion == "losses":
            return -stats[team]["losses"]
        return stats[team].get(criterion, 0)

    def h2h_value(group, team):
        wins = losses = goals_for = goals_against = 0
        for m in matches:
            if not m["played"] or m["team1"] not in group or m["team2"] not in group:
                continue
            if m["team1"] == team:
                goals_for += m["score1"]
                goals_against += m["score2"]
                if m["winner"] == team:
                    wins += 1
                elif m["winner"] is not None:
                    losses += 1
            elif m["team2"] == team:
                goals_for += m["score2"]
                goals_against += m["score1"]
                if m["winner"] == team:
                    wins += 1
                elif m["winner"] is not None:
                    losses += 1
        win_pct = wins / (wins + losses) if wins + losses > 0 else 0.0
        return (win_pct, wins, goals_for - goals_against)

    def sort_by_criteria(group, criteria):
        if len(group) <= 1 or not criteria:
            return list(group)
        criterion, rest = criteria[0], criteria[1:]
        if criterion == "h2h":
            key_fn = lambda t: h2h_value(set(group), t)
        else:
            key_fn = lambda t: criterion_value(t, criterion)
        ordered = sorted(group, key=key_fn, reverse=True)
        result = []
        current = [ordered[0]]
        for team in ordered[1:]:
            if key_fn(team) == key_fn(current[0]):
                current.append(team)
            else:
                result.extend(sort_by_criteria(current, rest))
                current = [team]
        result.extend(sort_by_criteria(current, rest))
        return result

    final_sorted_teams = sort_by_criteria(list(teams), ranking_order)

    standings = []
    for idx, team in enumerate(final_sorted_teams):
        t_stats = stats[team].copy()
        t_stats['rank'] = idx + 1
        standings.append(t_stats)
        
    return standings

def resolve_head_to_head(group_teams, matches):
    set_teams = set(group_teams)
    h2h_stats = {t: {'wins': 0, 'losses': 0, 'draws': 0, 'goals_for': 0, 'goals_against': 0, 'win_pct': 0.0, 'goal_diff': 0} for t in group_teams}
    
    for m in matches:
        if not m['played']:
            continue
        t1, t2 = m['team1'], m['team2']
        if t1 in set_teams and t2 in set_teams:
            s1, s2 = m['score1'], m['score2']
            h2h_stats[t1]['goals_for'] += s1
            h2h_stats[t1]['goals_against'] += s2
            h2h_stats[t2]['goals_for'] += s2
            h2h_stats[t2]['goals_against'] += s1
            
            if m['is_draw']:
                h2h_stats[t1]['draws'] += 1
                h2h_stats[t2]['draws'] += 1
            elif m['winner'] == t1:
                h2h_stats[t1]['wins'] += 1
                h2h_stats[t2]['losses'] += 1
            elif m['winner'] == t2:
                h2h_stats[t2]['wins'] += 1
                h2h_stats[t1]['losses'] += 1

    for t in group_teams:
        w = h2h_stats[t]['wins']
        l = h2h_stats[t]['losses']
        if w + l > 0:
            h2h_stats[t]['win_pct'] = w / (w + l)
        else:
            h2h_stats[t]['win_pct'] = 0.0
        h2h_stats[t]['goal_diff'] = h2h_stats[t]['goals_for'] - h2h_stats[t]['goals_against']
        
    sorted_group = sorted(
        group_teams,
        key=lambda t: (h2h_stats[t]['win_pct'], h2h_stats[t]['wins'], h2h_stats[t]['goal_diff']),
        reverse=True
    )
    return sorted_group

# ==========================================
# 2. 日程自動作成ロジック
# ==========================================
def make_monthly_schedule(match_list, slots, ng_days_dict, team_far_dict, existing_matches=None):
    if existing_matches is None:
        existing_matches = []

    # 通常グラウンド（is_far=False）を先に割り当てるため、is_far が False のスロットを先頭にするようにソート
    slots = sorted(slots, key=lambda s: s.get('is_far', False))

    allocated_matches = []
    
    # 既存のスケジュールがある場合、各チームの月間試合数を初期カウントに加算
    team_monthly_counts = {team: 0 for team in all_teams}
    for em in existing_matches:
        t1, t2 = em.get('team1'), em.get('team2')
        if t1 in team_monthly_counts:
            team_monthly_counts[t1] += 1
        if t2 in team_monthly_counts:
            team_monthly_counts[t2] += 1

    def get_teams_playing_on(date):
        playing = set()
        # 既存スケジュールで同日にプレイするチームを追加
        for em in existing_matches:
            if em.get('date') == date:
                playing.add(em.get('team1'))
                playing.add(em.get('team2'))
        # 今回の仮割り当てで同日にプレイするチームを追加
        for am in allocated_matches:
            if am['date'] == date and am['match'] is not None:
                playing.add(am['match'][0])
                playing.add(am['match'][1])
        return playing

    def backtrack(slot_idx):
        if slot_idx == len(slots):
            return True
            
        current_slot = slots[slot_idx]
        date = current_slot['date']
        is_far_ground = current_slot['is_far']
        teams_playing_today = get_teams_playing_on(date)
        
        # 試行する対戦候補のインデックスリストを構築
        indices = []
        if not is_far_ground:
            # ①通常グラウンド: 遠方NGを含む試合を優先して試行
            for i, match in enumerate(match_list):
                t1, t2 = match
                is_far_match = team_far_dict.get(t1, False) and team_far_dict.get(t2, False)
                if not is_far_match:
                    indices.append(i)
            # ②通常グラウンド: 通常グラウンドが残っていたら、遠方OKのチーム同士の試合を試行
            for i, match in enumerate(match_list):
                t1, t2 = match
                is_far_match = team_far_dict.get(t1, False) and team_far_dict.get(t2, False)
                if is_far_match:
                    indices.append(i)
        else:
            # ③遠方グラウンド: 遠方OKのチーム同士の試合のみ試行
            for i, match in enumerate(match_list):
                t1, t2 = match
                is_far_match = team_far_dict.get(t1, False) and team_far_dict.get(t2, False)
                if is_far_match:
                    indices.append(i)
        
        for i in indices:
            match = match_list[i]
            t1, t2 = match
            
            # 各種制約チェック
            if team_monthly_counts[t1] >= MAX_GAMES_PER_MONTH or team_monthly_counts[t2] >= MAX_GAMES_PER_MONTH:
                continue
            if t1 in teams_playing_today or t2 in teams_playing_today:
                continue
            if ng_days_dict.get(t1) == date or ng_days_dict.get(t2) == date:
                continue
            if is_far_ground and not (team_far_dict.get(t1, False) and team_far_dict.get(t2, False)):
                continue
                
            allocated_matches.append({
                'id': current_slot['id'], 
                'date': date,
                'slot': current_slot['slot'],
                'ground_name': current_slot['ground_name'],
                'match': match
            })
            team_monthly_counts[t1] += 1
            team_monthly_counts[t2] += 1
            match_list.pop(i)
            
            if backtrack(slot_idx + 1):
                return True
                
            match_list.insert(i, match)
            team_monthly_counts[t1] -= 1
            team_monthly_counts[t2] -= 1
            allocated_matches.pop()
            
        allocated_matches.append({
            'id': current_slot['id'],
            'date': date,
            'slot': current_slot['slot'],
            'ground_name': current_slot['ground_name'],
            'match': None
        })
        if backtrack(slot_idx + 1):
            return True
        allocated_matches.pop()
        return False

    pool_team_counts = Counter([team for match in match_list for team in match])
    random.shuffle(match_list)
    # 残り試合数が多いチームを優先するため、ペアの最大残り試合数を第一キー、合計を第二キーにして降順ソート
    match_list.sort(
        key=lambda m: (
            max(pool_team_counts[m[0]], pool_team_counts[m[1]]),
            pool_team_counts[m[0]] + pool_team_counts[m[1]]
        ),
        reverse=True
    )

    if backtrack(0):
        new_games = []
        filled_slot_ids = []
        for m in allocated_matches:
            if m['match'] is not None:
                new_games.append({
                    'id': m['id'],
                    'date': m['date'],
                    'slot': m['slot'],
                    'ground_name': m['ground_name'],
                    'team1': m['match'][0],
                    'team2': m['match'][1]
                })
                filled_slot_ids.append(m['id'])
        return pd.DataFrame(new_games), match_list, filled_slot_ids
    return pd.DataFrame(), match_list, []

# ==========================================
# 3. 画面UIレイアウト
# ==========================================
tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs([
    "📅 NG日登録", 
    "🛠️ グラウンド・日程", 
    "🏆 結果入力", 
    "🏆 順位・総当たり",
    "📊 残試合",
    "⚙️ マスタ"
])

# --- タブ1: NG日登録 ---
with tab1:
    st.header("📢 NG日登録")
    col_t1, col_t2 = st.columns(2)
    with col_t1:
        select_team = st.selectbox("チーム名", ["選択してください"] + active_teams)
    with col_t2:
        today = datetime.now()
        # 設定で対象月が指定されていればそれを使い、なければ翌月を対象とする
        configured_month = str(SETTINGS.get("target_month", "")).strip()
        try:
            next_month_first = datetime.strptime(configured_month, "%Y-%m")
        except ValueError:
            if today.month == 12: next_month_first = datetime(today.year + 1, 1, 1)
            else: next_month_first = datetime(today.year, today.month + 1, 1)
        if next_month_first.month == 12: following_month_first = datetime(next_month_first.year + 1, 1, 1)
        else: following_month_first = datetime(next_month_first.year, next_month_first.month + 1, 1)
        
        next_month_sundays = []
        curr = next_month_first
        while curr < following_month_first:
            if curr.weekday() == 6: next_month_sundays.append(curr.date())
            curr += timedelta(days=1)
            
        select_ng_date = st.selectbox(
            "対象月のNG日",
            options=next_month_sundays,
            format_func=lambda x: x.strftime('%Y-%m-%d（日）')
        )
        target_month = str(select_ng_date)[:7]
        st.caption(f"対象月（自動取得）: **{target_month}**")
        
    if select_team != "選択してください":
        if st.button("💾 NG日を登録・上書きする", type="primary"):
            new_ng_row = pd.DataFrame([{"team": select_team, "year_month": target_month, "ng_date": str(select_ng_date)}])
            filtered_ng = ng_df[~((ng_df['team'] == select_team) & (ng_df['year_month'] == target_month))]
            updated_ng_df = pd.concat([filtered_ng, new_ng_row], ignore_index=True)
            conn.update(worksheet="unavailable_days", data=updated_ng_df)
            st.cache_data.clear()
            st.session_state["flash_message"] = (f"【{select_team}】の {target_month} のNG日を保存（上書き）しました！")
            st.rerun()

    st.subheader("👀 登録状況")
    st.dataframe(ng_df, width="stretch")

# --- タブ2: グラウンド枠登録 ＆ 日程自動作成 ---
with tab2:
    st.header("🛠️ グラウンド・日程")
    
    st.subheader("① グラウンド枠")
    reg_mode = st.radio(
        "登録モード", 
        ["1件ずつ登録", "まとめて登録", "テキスト貼り付け", "CSVアップロード", "画像から登録（AI）"], 
        index=4,
        horizontal=True
    )
    
    if reg_mode == "1件ずつ登録":
        with st.form("slot_input_form"):
            col_g1, col_g2, col_g3 = st.columns(3)
            slot_date = col_g1.date_input("確保した日付")
            slot_time = col_g2.selectbox("時間枠", [
                "9:00-12:00", "11:00-14:00", "12:00-15:00", "12:00-18:00", "13:00-17:00", "14:00-17:00", "15:00-18:00"
            ])
            slot_ground = col_g3.selectbox("グラウンド名", ground_options)
            
            submit_slot = st.form_submit_button("💾 この枠をデータベースに保存する")
            if submit_slot:
                generated_id = f"S_{slot_date}_{slot_time}_{slot_ground}"
                ym = str(slot_date)[:7]
                
                new_slot_row = pd.DataFrame([{
                    "id": generated_id, "date": str(slot_date), "slot": slot_time,
                    "ground_name": slot_ground, "year_month": ym, "status": "未割り当て"
                }])
                filtered_slots = slots_df[slots_df['id'] != generated_id]
                updated_slots_df = pd.concat([filtered_slots, new_slot_row], ignore_index=True)
                
                conn.update(worksheet="available_slots", data=updated_slots_df)
                st.cache_data.clear()
                st.session_state["flash_message"] = (f"枠 {generated_id} を「未割り当て」として保存しました！")
                st.rerun()

    elif reg_mode == "まとめて登録":
        st.markdown("💡 **Excelからコピーして貼り付けできます。**")
        input_template = pd.DataFrame(columns=["date", "slot", "ground_name"])
        edited_df = st.data_editor(
            input_template, 
            num_rows="dynamic", 
            width="stretch",
            column_config={
                "date": st.column_config.DateColumn("確保した日付", required=True),
                "slot": st.column_config.SelectboxColumn("時間枠", options=[
                    "9:00-12:00", "11:00-14:00", "12:00-15:00", "12:00-18:00", "13:00-17:00", "14:00-17:00", "15:00-18:00"
                ], required=True),
                "ground_name": st.column_config.SelectboxColumn("グラウンド名", options=ground_options, required=True)
            }
        )
        
        if st.button("💾 入力した枠をまとめてデータベースに保存する", type="primary", key="bulk_save_editor"):
            valid_df = edited_df.dropna(subset=["date", "slot", "ground_name"]).copy()
            if valid_df.empty:
                st.warning("登録する有効なデータが入力されていません。")
            else:
                valid_df['date'] = valid_df['date'].astype(str)
                valid_df['id'] = "S_" + valid_df['date'] + "_" + valid_df['slot'] + "_" + valid_df['ground_name']
                valid_df['year_month'] = valid_df['date'].str[:7]
                valid_df['status'] = "未割り当て"
                
                new_ids = valid_df['id'].tolist()
                filtered_slots = slots_df[~slots_df['id'].isin(new_ids)]
                updated_slots_df = pd.concat([filtered_slots, valid_df], ignore_index=True)
                
                conn.update(worksheet="available_slots", data=updated_slots_df)
                st.cache_data.clear()
                st.session_state["flash_message"] = (f"🎉 {len(valid_df)} 件のグラウンド枠をまとめて保存しました！")
                st.rerun()

    elif reg_mode == "テキスト貼り付け":
        st.markdown("💡 **CSVテキストを貼り付けて登録できます。**")
        default_example = "日,時間,施設名\n2026/07/05,12:00-15:00,額田G\n2026/07/05,15:00-18:00,額田G\n2026/07/12,12:00-15:00,三百田公園G"
        
        bulk_text = st.text_area(
            "ここにデータを貼り付けてください（1行目は「日,時間,施設名」にしてください）",
            value=default_example,
            height=200
        )
        
        if st.button("🚀 貼り付けたテキストから一括登録を実行", type="primary", key="bulk_save_text"):
            if not bulk_text.strip() or bulk_text.strip() == "日,時間,施設名":
                st.warning("登録するデータが入力されていません。")
            else:
                try:
                    parsed_df = pd.read_csv(io.StringIO(bulk_text.strip()))
                    expected_cols = ["日", "時間", "施設名"]
                    if not all(col in parsed_df.columns for col in expected_cols):
                        st.error("❌ 1行目のヘッダー（列名）は必ず「日,時間,施設名」にしてください。")
                    else:
                        parsed_df = parsed_df.rename(columns={"日": "date", "時間": "slot", "施設名": "ground_name"})
                        valid_df = parsed_df.dropna(subset=["date", "slot", "ground_name"]).copy()
                        
                        valid_df['date'] = pd.to_datetime(valid_df['date']).dt.strftime('%Y-%m-%d')
                        valid_df['id'] = "S_" + valid_df['date'] + "_" + valid_df['slot'] + "_" + valid_df['ground_name']
                        valid_df['year_month'] = valid_df['date'].str[:7]
                        valid_df['status'] = "未割り当て"
                        
                        invalid_grounds = valid_df[~valid_df['ground_name'].isin(ground_options)]['ground_name'].unique()
                        if len(invalid_grounds) > 0:
                            st.warning(f"⚠️ 注意: 「{', '.join(invalid_grounds)}」はグラウンドマスタに登録されていない名称です。自動作成に影響する可能性があるためご確認ください。")
                        
                        new_ids = valid_df['id'].tolist()
                        filtered_slots = slots_df[~slots_df['id'].isin(new_ids)]
                        updated_slots_df = pd.concat([filtered_slots, valid_df], ignore_index=True)
                        
                        conn.update(worksheet="available_slots", data=updated_slots_df)
                        st.cache_data.clear()
                        st.session_state["flash_message"] = (f"🎉 テキストから {len(valid_df)} 件のグラウンド枠を正常に登録しました！")
                        st.rerun()
                except Exception as e:
                    st.error(f"🚨 テキストの解析中にエラーが発生しました。エラー詳細: {e}")

    elif reg_mode == "画像から登録（AI）":
        st.markdown("💡 **抽選結果の画像から、当選分だけをAIが抽出します。**")
        try:
            gemini_api_key = st.secrets.get("gemini_api_key", "")
        except Exception:
            gemini_api_key = ""
        if not gemini_api_key:
            st.warning("secrets.toml に gemini_api_key が設定されていません。Google AI StudioでAPIキーを発行し、StreamlitのSecretsに追加してください。")
        uploaded_images = st.file_uploader(
            "画像を選択（複数可）",
            type=["png", "jpg", "jpeg"],
            accept_multiple_files=True,
        )
        if uploaded_images and st.button("🤖 AIで抽出する", type="primary", disabled=not gemini_api_key):
            import base64
            import json as json_lib
            import urllib.request

            facility_master = {
                "南公園運動場／グラウンド": "南公園G",
                "境公園運動場／グラウンド": "境公園G",
                "明神橋公園運動場／グラウンド": "明神橋G",
                "日名公園運動場／グラウンド": "日名公園G",
                "井田公園運動場／グラウンド": "井田公園G",
                "三百田公園運動場／グラウンド": "三百田公園G",
                "堤下公園運動場／グラウンド": "堤下公園G",
                "東部運動場／グラウンド": "東部運動場",
                "花園体育センター運動場／グラウンド": "花園G",
                "額田運動場／グラウンド": "額田G",
            }
            master_text = "\n".join(f"{k} → {v}" for k, v in facility_master.items())
            prompt = f"""添付された施設予約システムのスクリーンショット画像から、「抽選申し込み状況の一覧」テーブルを確認し、「結果」欄が「予約済の当選結果」または「予約済みの当選結果」となっているレコードのみを抽出してください（「落選」は除外）。
施設名は以下の変換マスタに基づいて変換してください。
{master_text}
出力はJSON配列のみとし、説明文やコードブロック記号は付けないでください。各要素は {{"date": "yyyy/mm/dd", "slot": "hh:mm-hh:mm", "ground_name": "変換後の施設名"}} の形式です。該当がなければ [] を返してください。"""
            try:
                gemini_model = st.secrets.get("gemini_model", "gemini-3.5-flash-lite")
            except Exception:
                gemini_model = "gemini-3.5-flash-lite"
            import time as time_lib
            import urllib.error

            def call_gemini(model_name, image_file):
                mime = image_file.type or "image/jpeg"
                encoded = base64.b64encode(image_file.getvalue()).decode("utf-8")
                request_body = json_lib.dumps({
                    "contents": [{"parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": mime, "data": encoded}},
                    ]}],
                    "generationConfig": {"responseMimeType": "application/json"},
                }).encode("utf-8")
                request = urllib.request.Request(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
                    data=request_body,
                    headers={"Content-Type": "application/json", "x-goog-api-key": gemini_api_key},
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=60) as response:
                    return json_lib.loads(response.read().decode("utf-8"))

            try:
                records = []
                progress = st.progress(0, text="AIが画像を読み取っています...")
                for index, image_file in enumerate(uploaded_images):
                    result = None
                    last_error = None
                    for model_name in [gemini_model, "gemini-3.8-flash"]:
                        for attempt in range(2):
                            try:
                                result = call_gemini(model_name, image_file)
                                break
                            except urllib.error.HTTPError as http_error:
                                detail = http_error.read().decode("utf-8", "ignore")[:300]
                                last_error = f"HTTP {http_error.code}: {detail}"
                                if http_error.code not in (429, 500, 502, 503):
                                    raise RuntimeError(last_error)
                                time_lib.sleep(2 * (attempt + 1))
                            except Exception as call_error:
                                last_error = str(call_error)
                                time_lib.sleep(2 * (attempt + 1))
                        if result is not None:
                            break
                    if result is None:
                        raise RuntimeError(f"{index + 1}枚目の画像で失敗: {last_error}")
                    text = result["candidates"][0]["content"]["parts"][0]["text"]
                    records.extend(json_lib.loads(text))
                    progress.progress((index + 1) / len(uploaded_images), text=f"AIが画像を読み取っています... {index + 1}/{len(uploaded_images)}枚")
                progress.empty()
                extracted_df = pd.DataFrame(records, columns=["date", "slot", "ground_name"])
                if not extracted_df.empty:
                    extracted_df = extracted_df.sort_values(["date", "slot", "ground_name"]).reset_index(drop=True)
                st.session_state["ai_extracted_slots"] = extracted_df
                log_operation("画像からAI抽出", f"{len(uploaded_images)}枚→{len(extracted_df)}件")
            except Exception as e:
                st.error(f"🚨 AI抽出に失敗しました。エラー詳細: {e}")

        if "ai_extracted_slots" in st.session_state:
            extracted_df = st.session_state["ai_extracted_slots"]
            if extracted_df.empty:
                st.info("当選結果は見つかりませんでした。")
            else:
                st.write(f"📋 抽出結果プレビュー（{len(extracted_df)}件）。内容を確認・修正してから登録してください。")
                edited_extracted = st.data_editor(
                    extracted_df, num_rows="dynamic", width="stretch", key="ai_extracted_editor",
                )
                invalid_grounds = edited_extracted[~edited_extracted["ground_name"].isin(ground_options)]["ground_name"].unique()
                if len(invalid_grounds) > 0:
                    st.warning(f"⚠️ 注意: 「{', '.join(map(str, invalid_grounds))}」はグラウンドマスタに登録されていない名称です。")
                if st.button("💾 抽出結果を登録する", type="primary", key="bulk_save_ai"):
                    valid_df = edited_extracted.dropna(subset=["date", "slot", "ground_name"]).copy()
                    valid_df["date"] = pd.to_datetime(valid_df["date"]).dt.strftime("%Y-%m-%d")
                    valid_df["id"] = "S_" + valid_df["date"] + "_" + valid_df["slot"] + "_" + valid_df["ground_name"]
                    valid_df["year_month"] = valid_df["date"].str[:7]
                    valid_df["status"] = "未割り当て"
                    new_ids = valid_df["id"].tolist()
                    filtered_slots = slots_df[~slots_df["id"].isin(new_ids)]
                    updated_slots_df = pd.concat([filtered_slots, valid_df], ignore_index=True)
                    conn.update(worksheet="available_slots", data=updated_slots_df)
                    log_operation("画像からグラウンド枠登録", f"{len(valid_df)}件")
                    st.cache_data.clear()
                    st.session_state.pop("ai_extracted_slots", None)
                    st.session_state["flash_message"] = (f"🎉 画像から {len(valid_df)} 件のグラウンド枠を登録しました！")
                    st.rerun()

    elif reg_mode == "CSVアップロード":
        st.markdown("💡 **次のヘッダーのCSVをアップロードしてください。**")
        st.code("date,slot,ground_name\n2026-07-12,13:00-17:00,南明柄グラウンド")
        
        uploaded_file = st.file_uploader("CSVファイルを選択", type=["csv"])
        if uploaded_file is not None:
            try:
                uploaded_df = pd.read_csv(uploaded_file)
                required_cols = ["date", "slot", "ground_name"]
                
                if not all(col in uploaded_df.columns for col in required_cols):
                    st.error(f"❌ CSVファイルのヘッダーが正しくありません。 {required_cols} を含めてください。")
                else:
                    st.write("📋 アップロードデータのプレビュー:")
                    st.dataframe(uploaded_df, width="stretch")
                    
                    if st.button("💾 CSVのデータをデータベースに保存する", type="primary", key="bulk_save_csv"):
                        valid_df = uploaded_df.dropna(subset=["date", "slot", "ground_name"]).copy()
                        valid_df['date'] = valid_df['date'].astype(str)
                        valid_df['id'] = "S_" + valid_df['date'] + "_" + valid_df['slot'] + "_" + valid_df['ground_name']
                        valid_df['year_month'] = valid_df['date'].str[:7]
                        valid_df['status'] = "未割り当て"
                        
                        new_ids = valid_df['id'].tolist()
                        filtered_slots = slots_df[~slots_df['id'].isin(new_ids)]
                        updated_slots_df = pd.concat([filtered_slots, valid_df], ignore_index=True)
                        
                        conn.update(worksheet="available_slots", data=updated_slots_df)
                        st.cache_data.clear()
                        st.session_state["flash_message"] = (f"🎉 CSVから {len(valid_df)} 件のグラウンド枠をまとめて保存しました！")
                        st.rerun()
            except Exception as e:
                st.error(f"🚨 ファイルの読み込み中にエラーが発生しました: {e}")

    st.markdown("---")
    
    # 2-2. 保存された枠を使った日程の自動作成
    st.subheader("② 日程自動作成")
    target_month_sched = target_month # st.selectbox("作成する対象月を選択", ["2026-07", "2026-08", "2026-09"], index=1, key="sb_month")
    
    current_month_slots = slots_df[(slots_df['year_month'] == target_month_sched) & (slots_df['status'] == "未割り当て")].copy()
    
    st.write(f"📊 現在スプレッドシートに保存されている **{target_month_sched} 分の未割り当て枠**: {len(current_month_slots)} 件")
    st.dataframe(current_month_slots, width="stretch")
    
    if st.button("🔥 保存された枠を元に日程を自動生成する", type="primary"):
        if current_month_slots.empty:
            st.error("自動生成に使用できる「未割り当て」のグラウンド枠がありません。先に上のフォームから枠を登録・保存してください。")
        else:
            current_month_slots['is_far'] = current_month_slots['ground_name'].map(ground_is_far)
            slots_input_list = current_month_slots.to_dict('records')
            
            unassigned_pool = pool_df[pool_df['status'] == '未割り当て']
            current_pool = list(zip(unassigned_pool['team1'], unassigned_pool['team2']))
            monthly_ng_df = ng_df[ng_df['year_month'] == target_month_sched]
            ng_days_dict = dict(zip(monthly_ng_df['team'], monthly_ng_df['ng_date']))
            
            # その月にすでに割り当てられている試合を取得
            target_month_scheduled = sched_df[sched_df['date'].astype(str).str.startswith(target_month_sched)] if not sched_df.empty else pd.DataFrame()
            existing_list = []
            if not target_month_scheduled.empty:
                existing_list = target_month_scheduled[['date', 'team1', 'team2']].to_dict('records')
            
            new_sched_df, rem_pool_list, filled_slot_ids = make_monthly_schedule(
                current_pool, slots_input_list, ng_days_dict, team_allow_far, existing_matches=existing_list
            )
            
            if not new_sched_df.empty:
                updated_sched_df = pd.concat([sched_df, new_sched_df], ignore_index=True)
                conn.update(worksheet="schedule", data=updated_sched_df)
                
                assigned_pairs = list(zip(new_sched_df['team1'], new_sched_df['team2']))
                updated_pool_df = set_pool_status(pool_df, assigned_pairs, "未割り当て", "割り当て済み")
                conn.update(worksheet="match_pool", data=updated_pool_df)
                
                slots_df.loc[slots_df['id'].isin(filled_slot_ids), 'status'] = '割り当て済み'
                conn.update(worksheet="available_slots", data=slots_df)
                st.cache_data.clear()
                
                st.session_state["flash_message"] = ("🎉 日程の自動生成およびグラウンド枠のステータス更新が完了しました！")
                st.rerun()
            else:
                st.error("❌ 条件（各チームのNG日や遠方制限など）が厳しく、マッチングする組み合わせが見つかりませんでした。枠を増やすか調整してください。")

    st.markdown("---")
    st.subheader("③ 手動割り当て")
    
    unassigned_pool_df = pool_df[pool_df['status'] == '未割り当て']
    if unassigned_pool_df.empty:
        st.info("対戦待ちプールに試合がありません。")
    else:
        pool_options = [f"{row['team1']} vs {row['team2']}" for _, row in unassigned_pool_df.iterrows()]
        selected_match_str = st.selectbox("① 割り付ける試合を選択してください", pool_options, index=None, key="manual_match_select")
        
        if selected_match_str is None:
            pass
        else:
            # 選択された試合のインデックスを取得してチームを特定
            selected_idx = pool_options.index(selected_match_str)
            selected_row = unassigned_pool_df.iloc[selected_idx]
            t1 = selected_row['team1']
            t2 = selected_row['team2']
            
            st.write(f"対象月: **{target_month_sched}**")
            
            # 1. 対象月の未割り当てスロットを抽出
            slots_available = slots_df[(slots_df['year_month'] == target_month_sched) & (slots_df['status'] == '未割り当て')].copy()
            
            # 2. t1 と t2 のNG日を取得
            monthly_ng_df = ng_df[ng_df['year_month'] == target_month_sched]
            t1_ng_dates = monthly_ng_df[monthly_ng_df['team'] == t1]['ng_date'].tolist()
            t2_ng_dates = monthly_ng_df[monthly_ng_df['team'] == t2]['ng_date'].tolist()
            team_ng_dates = set(t1_ng_dates + t2_ng_dates)
            
            # NG日のスロットを除外
            if team_ng_dates:
                slots_available = slots_available[~slots_available['date'].isin(team_ng_dates)]
                
            # 3. 遠方制限のチェック
            t1_allow_far = team_allow_far.get(t1, False)
            t2_allow_far = team_allow_far.get(t2, False)
            
            # どちらかが遠方NGの場合、遠方グラウンド（is_far == True）を除外
            if not t1_allow_far or not t2_allow_far:
                slots_available['is_far'] = slots_available['ground_name'].map(ground_is_far)
                slots_available = slots_available[slots_available['is_far'] == False]
                
            if slots_available.empty:
                st.warning("⚠️ 選択した試合のチームのNG日を回避し、遠方移動制限を満たす「未割り当て」のグラウンド枠がありません。")
            else:
                # 表示用文字列を作成
                slots_available['display'] = slots_available['date'] + " " + slots_available['slot'] + " @" + slots_available['ground_name']
                
                selected_slot_disp = st.selectbox("② 割り当てるグラウンド枠を選択してください", slots_available['display'].tolist(), key="manual_slot_select")
                selected_slot_row = slots_available[slots_available['display'] == selected_slot_disp].iloc[0]
                
                slot_id = selected_slot_row['id']
                slot_date = selected_slot_row['date']
                slot_time = selected_slot_row['slot']
                slot_ground = selected_slot_row['ground_name']
                
                # 制約バリデーション（警告表示）
                # 月間2試合制限のチェック（既存スケジュールからカウント）
                target_month_scheduled = sched_df[sched_df['date'].astype(str).str.startswith(target_month_sched)] if not sched_df.empty else pd.DataFrame()
                t1_existing_count = 0
                t2_existing_count = 0
                t1_has_match_today = False
                t2_has_match_today = False
                
                if not target_month_scheduled.empty:
                    t1_existing_count = ((target_month_scheduled['team1'] == t1) | (target_month_scheduled['team2'] == t1)).sum()
                    t2_existing_count = ((target_month_scheduled['team1'] == t2) | (target_month_scheduled['team2'] == t2)).sum()
                    
                    t1_has_match_today = ((target_month_scheduled['date'] == slot_date) & ((target_month_scheduled['team1'] == t1) | (target_month_scheduled['team2'] == t1))).any()
                    t2_has_match_today = ((target_month_scheduled['date'] == slot_date) & ((target_month_scheduled['team1'] == t2) | (target_month_scheduled['team2'] == t2))).any()
                
                warnings = []
                if t1_existing_count >= MAX_GAMES_PER_MONTH:
                    warnings.append(f"⚠️ {t1} はすでに {target_month_sched} に {t1_existing_count} 試合割り当てられています（月間最大{MAX_GAMES_PER_MONTH}試合制限を超過します）。")
                if t2_existing_count >= MAX_GAMES_PER_MONTH:
                    warnings.append(f"⚠️ {t2} はすでに {target_month_sched} に {t2_existing_count} 試合割り当てられています（月間最大{MAX_GAMES_PER_MONTH}試合制限を超過します）。")
                    
                if t1_has_match_today:
                    warnings.append(f"⚠️ {t1} は {slot_date} にすでに別の試合があります（ダブルヘッダー禁止に違反します）。")
                if t2_has_match_today:
                    warnings.append(f"⚠️ {t2} は {slot_date} にすでに別の試合があります（ダブルヘッダー禁止に違反します）。")
                    
                for w in warnings:
                    st.warning(w)
                    
                if st.button("💾 手動で試合を割り付ける", type="primary", key="btn_manual_assign"):
                    with st.spinner("手動割り付け処理中..."):
                        # 1. schedule に追加
                        new_sched_row = pd.DataFrame([{
                            "id": slot_id,
                            "date": slot_date,
                            "slot": slot_time,
                            "ground_name": slot_ground,
                            "team1": t1,
                            "team2": t2
                        }])
                        updated_sched_df = pd.concat([sched_df, new_sched_row], ignore_index=True)
                        conn.update(worksheet="schedule", data=updated_sched_df)
                        
                        # 2. match_pool のフラグを割り当て済みに更新
                        updated_pool_df = set_pool_status(pool_df, [(t1, t2)], "未割り当て", "割り当て済み")
                        conn.update(worksheet="match_pool", data=updated_pool_df)
                        
                        # 3. available_slots の status を割り当て済みに更新
                        slots_df.loc[slots_df['id'] == slot_id, 'status'] = '割り当て済み'
                        conn.update(worksheet="available_slots", data=slots_df)
                        
                        # キャッシュクリアと再描画
                        st.cache_data.clear()
                        st.session_state["flash_message"] = (f"🎉 試合 【{t1} vs {t2}】 を {slot_date} {slot_time} @{slot_ground} に手動割り付けしました！")
                        st.rerun()

    # 選択した月の作成済み日程を取得
    target_month_scheduled = sched_df[sched_df['date'].astype(str).str.startswith(target_month_sched)] if not sched_df.empty else pd.DataFrame()
    
    if not target_month_scheduled.empty:
        st.markdown("---")
        st.subheader("⚠️ 日程の削除")
        st.warning(f"現在、**{target_month_sched}** の作成済み試合が **{len(target_month_scheduled)}件** 登録されています。削除する試合を選んでください。")
        delete_candidates = target_month_scheduled[['id', 'date', 'slot', 'ground_name', 'team1', 'team2']].copy()
        delete_candidates.insert(0, "削除", False)
        edited_delete = st.data_editor(
            delete_candidates, width="stretch", hide_index=True,
            disabled=["id", "date", "slot", "ground_name", "team1", "team2"],
            key="delete_schedule_editor",
        )
        selected_delete_ids = edited_delete.loc[edited_delete["削除"], "id"].tolist()
        target_month_scheduled = target_month_scheduled[target_month_scheduled["id"].isin(selected_delete_ids)]
        confirm_delete = st.checkbox("選択した日程を削除し、試合ペアを対戦プールに戻し、グラウンド枠を「未割り当て」に戻すことに同意します。", key="confirm_delete_month")
        if st.button(f"🗑️ 選択した{len(selected_delete_ids)}件を削除する", type="primary", disabled=not confirm_delete or not selected_delete_ids):
            with st.spinner("削除処理を実行中..."):
                # 1. 試合をプールに戻す（フラグを未割り当てに）
                returned_pairs = list(zip(target_month_scheduled['team1'], target_month_scheduled['team2']))
                updated_pool_df = set_pool_status(pool_df, returned_pairs, "割り当て済み", "未割り当て")
                conn.update(worksheet="match_pool", data=updated_pool_df)
                
                # 2. グラウンドを未割り当てにする
                deleted_ids = target_month_scheduled['id'].tolist()
                slots_df.loc[slots_df['id'].isin(deleted_ids), 'status'] = '未割り当て'
                conn.update(worksheet="available_slots", data=slots_df)
                
                # 3. スケジュールから削除
                updated_sched_df = sched_df[~sched_df['id'].isin(deleted_ids)]
                conn.update(worksheet="schedule", data=updated_sched_df)
                
                # 4. 結果データからも削除 (不整合防止)
                if not res_df.empty:
                    updated_res_df = res_df[~res_df['id'].isin(deleted_ids)]
                    conn.update(worksheet="results", data=updated_res_df)
                
                # キャッシュクリアと画面リロード
                st.cache_data.clear()
                st.session_state["flash_message"] = (f"🎉 {target_month_sched} の日程 {len(target_month_scheduled)}件 を削除し、プールおよび空き枠を元に戻しました！")
                st.rerun()

    if not sched_df.empty:
        st.subheader("🗓️ 確定日程")
        display_sched = sched_df.copy()
        display_sched['GoogleMap_URL'] = display_sched['ground_name'].map(ground_maps)
        st.dataframe(display_sched, width="stretch")

        # 📱 LINEグループ送信用のテキスト作成
        st.markdown("---")
        st.subheader("📱 LINE用テキスト")
        
        line_sched = sched_df[sched_df['date'].astype(str).str.startswith(target_month_sched)].copy()
        
        if line_sched.empty:
            st.info(f"💡 選択中の対象月（{target_month_sched}）の確定スケジュールがまだ登録されていません。")
        else:
            display_month = str(int(target_month_sched.split("-")[1]))
            line_sched = line_sched.sort_values(by=["date", "slot"])
            
            line_msg = f"【{display_month}月日程】\n"
            line_msg += f"{display_month}月の日程連絡させていただきます。\n"
            line_msg += "※左に記載のチームがホームチームです\n\n"
            
            for _, row in line_sched.iterrows():
                try:
                    date_formatted = datetime.strptime(row['date'], "%Y-%m-%d").strftime("%m/%d")
                except Exception:
                    date_formatted = row['date'][5:10].replace('-', '/')
                
                line_msg += f"{row['team1']}-{row['team2']}\n"
                line_msg += f"{date_formatted} {row['slot']} {row['ground_name']}\n\n"
            
            # 未割り当てグラウンドを取得して追加
            vacant_slots = pd.DataFrame()
            if not slots_df.empty:
                vacant_slots = slots_df[(slots_df['year_month'] == target_month_sched) & (slots_df['status'] == "未割り当て")].copy()
            
            if not vacant_slots.empty:
                vacant_slots = vacant_slots.sort_values(by=["date", "slot"])
                line_msg += "空きグラウンド\n"
                for _, row in vacant_slots.iterrows():
                    try:
                        v_date_formatted = datetime.strptime(row['date'], "%Y-%m-%d").strftime("%m/%d")
                    except Exception:
                        v_date_formatted = row['date'][5:10].replace('-', '/')
                    line_msg += f"{v_date_formatted} {row['slot']} {row['ground_name']}\n"
                line_msg += "\n"
            
            line_msg = line_msg.strip()
            st.caption("📋 右上のボタンでコピーできます。")
            st.code(line_msg, language=None)

# ==========================================
# 4. 試合結果入力（タブ3）
# ==========================================
with tab3:
    st.header("🏆 結果入力")
    if sched_df.empty:
        st.warning("確定した日程がありません。")
    else:
        sorted_sched_df = sched_df.sort_values(["date", "slot"], ascending=[False, False])
        for idx, row in sorted_sched_df.iterrows():
            m_id = row['id']
            existing_res = res_df[res_df['id'] == m_id]
            current_status = existing_res['status'].values[0] if not existing_res.empty else "未消化"
            current_score = existing_res['score'].values[0] if not existing_res.empty else "-"
            
            status_display_text = f"現在のステータス: {current_status}"
            
            if current_status == "通常消化":
                status_emoji = "🟢"
                bg_color = "#e6f4ea"
                text_color = "#137333"
                try:
                    if "-" in str(current_score):
                        s1_str, s2_str = str(current_score).split("-")
                        s1, s2 = int(s1_str), int(s2_str)
                        if s1 > s2:
                            status_display_text += f" (⭕ 勝者: {row['team1']} [{s1}] / ❌ 敗者: {row['team2']} [{s2}])"
                        elif s2 > s1:
                            status_display_text += f" (❌ 敗者: {row['team1']} [{s1}] / ⭕ 勝者: {row['team2']} [{s2}])"
                        else:
                            status_display_text += f" (🔺 引き分け: {row['team1']} [{s1}] - [{s2}] {row['team2']})"
                    else:
                        status_display_text += f" (スコア: {current_score})"
                except Exception:
                    status_display_text += f" (スコア: {current_score})"
                
            elif current_status == "雨天中止":
                status_emoji = "⚫"
                bg_color = "#f1f3f4"
                text_color = "#5f6368"
                
            elif current_status == "不戦敗":
                status_emoji = "🟡"
                bg_color = "#fef7e0"
                text_color = "#b06000"
                if current_score == "0-10":
                    status_display_text += f" (❌ 不戦敗: {row['team1']} / ⭕ 不戦勝: {row['team2']})"
                elif current_score == "10-0":
                    status_display_text += f" (⭕ 不戦勝: {row['team1']} / ❌ 不戦敗: {row['team2']})"
                else:
                    status_display_text += f" (スコア: {current_score})"
            else:
                status_emoji = "⚪"
                bg_color = "#e8f0fe"
                text_color = "#1a73e8"
            
            expander_title = f"{status_emoji} 【{row['date']} {row['slot']} @{row['ground_name']}】 {row['team1']} vs {row['team2']} (現在の状態: {current_status})"
            
            with st.expander(expander_title):
                status_bar_html = f"""
                <div style="background-color: {bg_color}; color: {text_color}; padding: 10px 12px; border-radius: 5px; margin-bottom: 15px; font-weight: bold; border-left: 6px solid {text_color};">
                    {status_emoji} {status_display_text}
                </div>
                """
                st.markdown(status_bar_html, unsafe_allow_html=True)
                
                status = st.selectbox("試合ステータスを更新する", ["未消化", "通常消化", "雨天中止", "不戦敗"], key=f"st_{m_id}")
                
                if status == "未消化":
                    if st.button("結果を保存", key=f"save_unplayed_{m_id}"):
                        if current_status == "雨天中止":
                            updated_pool_df = set_pool_status(pool_df, [(row['team1'], row['team2'])], "未割り当て", "割り当て済み")
                            conn.update(worksheet="match_pool", data=updated_pool_df)
                        
                        if current_status in ["通常消化", "不戦敗", "雨天中止"]:
                            updated_res_df = res_df[res_df['id'] != m_id]
                        else:
                            new_res = pd.DataFrame([{"id": m_id, "status": "未消化", "score": "-"}])
                            updated_res_df = pd.concat([res_df[res_df['id'] != m_id], new_res], ignore_index=True)
                        
                        conn.update(worksheet="results", data=updated_res_df)
                        st.cache_data.clear()
                        st.session_state["flash_message"] = ("ステータスを『未消化』に更新しました。")
                        st.rerun()

                elif status == "通常消化":
                    sc1 = st.number_input(f"{row['team1']} スコア", min_value=0, value=0, key=f"sc1_{m_id}")
                    sc2 = st.number_input(f"{row['team2']} スコア", min_value=0, value=0, key=f"sc2_{m_id}")
                    if st.button("結果を保存", key=f"save_{m_id}"):
                        if current_status == "雨天中止":
                            updated_pool_df = set_pool_status(pool_df, [(row['team1'], row['team2'])], "未割り当て", "割り当て済み")
                            conn.update(worksheet="match_pool", data=updated_pool_df)
                            
                        new_res = pd.DataFrame([{"id": m_id, "status": "通常消化", "score": f"{sc1}-{sc2}"}])
                        updated_res_df = pd.concat([res_df[res_df['id'] != m_id], new_res], ignore_index=True)
                        conn.update(worksheet="results", data=updated_res_df)
                        st.cache_data.clear()
                        st.session_state["flash_message"] = ("試合結果を保存しました。")
                        st.rerun()
                        
                elif status == "雨天中止":
                    if st.button("🚨 雨天中止を確定して再試合プールへ戻す", key=f"rain_{m_id}"):
                        if current_status != "雨天中止":
                            updated_pool_df = set_pool_status(pool_df, [(row['team1'], row['team2'])], "割り当て済み", "未割り当て")
                            conn.update(worksheet="match_pool", data=updated_pool_df)
                        
                        new_res = pd.DataFrame([{"id": m_id, "status": "雨天中止", "score": ""}])
                        updated_res_df = pd.concat([res_df[res_df['id'] != m_id], new_res], ignore_index=True)
                        
                        conn.update(worksheet="results", data=updated_res_df)
                        st.cache_data.clear()
                        st.session_state["flash_message"] = ("スケジュールを削除し、対戦カードをプールに戻しました。")
                        st.rerun()

                elif status == "不戦敗":
                    lose_team = st.radio(
                        "どちらのチームが不戦敗（負け）となりましたか？", 
                        [row['team1'], row['team2']], 
                        key=f"lose_{m_id}"
                    )
                    
                    if st.button("結果を保存", key=f"save_forfeit_{m_id}"):
                        if current_status == "雨天中止":
                            updated_pool_df = set_pool_status(pool_df, [(row['team1'], row['team2'])], "未割り当て", "割り当て済み")
                            conn.update(worksheet="match_pool", data=updated_pool_df)
                            
                        if lose_team == row['team1']:
                            final_score = "0-10"
                        else:
                            final_score = "10-0"
                            
                        new_res = pd.DataFrame([{"id": m_id, "status": "不戦敗", "score": final_score}])
                        updated_res_df = pd.concat([res_df[res_df['id'] != m_id], new_res], ignore_index=True)
                        conn.update(worksheet="results", data=updated_res_df)
                        st.cache_data.clear()
                        st.session_state["flash_message"] = (f"不戦敗の結果を保存しました。（スコア: {final_score}）")
                        st.rerun()

# --- タブ4: 順位表・総当たり表 ---
with tab4:
    st.header("🏆 順位・総当たり")
    
    # 試合結果データのパース
    processed_matches = get_processed_matches(sched_df, res_df)
    
    # 【共通処理】全チームの総合順位を一度だけ計算
    all_teams_list = teams_df['team'].tolist()
    standings_all = calculate_standings(all_teams_list, processed_matches)
    standings_all_df = pd.DataFrame(standings_all)
    standings_all_df['リーグ'] = standings_all_df['team'].map(team_leagues)
    
    # 表示用カラム名へのリネーム
    display_cols = {
        'rank': '順位', 'team': 'チーム名', 'played': '試合数',
        'wins': '勝', 'losses': '敗', 'draws': '分',
        'win_pct': '勝率', 'goals_for': '得点', 
        'goals_against': '失点', 'goal_diff': '得失点差', 'リーグ': 'リーグ'
    }
    standings_display_df = standings_all_df.rename(columns=display_cols)
    
    # サブタブ作成
    sub_tab1, sub_tab2, sub_tab3 = st.tabs([
        "🏆 リーグ別順位",
        "🌎 総合順位",
        "📊 総当たり表"
    ])
    
    with sub_tab1:
        st.subheader("🏆 リーグ別順位")
        leagues = sorted(list(teams_df['league'].dropna().unique()))
        selected_league = st.selectbox("表示するリーグを選択してください", leagues, key="select_league")
        
        # 選択されたリーグで絞り込み
        league_df = standings_display_df[standings_display_df['リーグ'] == selected_league].copy()
        
        # 順位をフィルタリング後のデータに合わせて再採番
        league_df['順位'] = range(1, len(league_df) + 1)
        
        st.dataframe(
            league_df[['順位', 'チーム名', '試合数', '勝', '敗', '分', '勝率', '得点', '失点', '得失点差']],
            width="stretch", hide_index=True
        )
        # 【追加】順位決定ルールのメモ
        ranking_labels_map = {
            "win_pct": "勝率", "wins": "勝ち数", "goal_diff": "得失点差",
            "goals_for": "総得点", "goals_against": "失点の少なさ",
            "losses": "負け数の少なさ", "draws": "引き分け数", "h2h": "直接対決",
        }
        ranking_rule_text = " ＞ ".join(
            f"{i}. {ranking_labels_map[c]}"
            for i, c in enumerate(
                [c for c in str(SETTINGS.get("ranking_order", "")).split(",") if c in ranking_labels_map],
                start=1,
            )
        )
        st.markdown(f"""
        <div style="background-color: #f8f9fa; padding: 10px; border-radius: 5px; font-size: 0.85em; color: #5f6368;">
        <strong>【順位決定ルール】</strong><br>
        {ranking_rule_text}
        </div>
        """, unsafe_allow_html=True)

    with sub_tab2:
        st.subheader("🌎 総合順位")
        st.dataframe(
            standings_display_df[['順位', 'チーム名', 'リーグ', '試合数', '勝', '敗', '分', '勝率', '得点', '失点', '得失点差']],
            width="stretch", hide_index=True
        )
        # 【追加】順位決定ルールのメモ
        ranking_labels_map = {
            "win_pct": "勝率", "wins": "勝ち数", "goal_diff": "得失点差",
            "goals_for": "総得点", "goals_against": "失点の少なさ",
            "losses": "負け数の少なさ", "draws": "引き分け数", "h2h": "直接対決",
        }
        ranking_rule_text = " ＞ ".join(
            f"{i}. {ranking_labels_map[c]}"
            for i, c in enumerate(
                [c for c in str(SETTINGS.get("ranking_order", "")).split(",") if c in ranking_labels_map],
                start=1,
            )
        )
        st.markdown(f"""
        <div style="background-color: #f8f9fa; padding: 10px; border-radius: 5px; font-size: 0.85em; color: #5f6368;">
        <strong>【順位決定ルール】</strong><br>
        {ranking_rule_text}
        </div>
        """, unsafe_allow_html=True)

    with sub_tab3:
        st.subheader("📊 総当たり表")
        st.markdown("""
        - **行が「ホームチーム（後攻）」**、**列が「アウェイチーム（先攻）」**となります。
        - リーグ内対戦（総当たり2回）は2箇所、インターリーグ（総当たり1回）は設定された1箇所のみ表示されます。
        """)
        
        sorted_teams_by_league = teams_df.sort_values(by=['league', 'team'])['team'].tolist()
        
        pool_matches = set()
        for _, row in pool_df[pool_df['status'] == '未割り当て'].iterrows():
            pool_matches.add((row['team1'], row['team2']))
                
        match_map = {}
        for m in processed_matches:
            match_map[(m['team1'], m['team2'])] = m
            
        html = """
        <style>
        .matrix-container {
            overflow-x: auto;
            margin: 15px 0;
            padding: 5px;
        }
        .matrix-table {
            width: 100%;
            border-collapse: collapse;
            font-family: 'Outfit', 'Inter', 'Helvetica Neue', sans-serif;
            font-size: 14px;
            text-align: center;
            border-radius: 8px;
            overflow: hidden;
            box-shadow: 0 4px 12px rgba(0,0,0,0.08);
        }
        .matrix-table th, .matrix-table td {
            border: 1px solid #e0e0e0;
            padding: 10px 8px;
            min-width: 90px;
            vertical-align: middle;
        }
        .matrix-table th {
            background-color: #f8f9fa;
            color: #3c4043;
            font-weight: 600;
        }
        .matrix-table th.header-team-a {
            background-color: #e8f0fe !important;
            color: #1a73e8 !important;
            font-weight: bold;
        }
        .matrix-table th.header-team-b {
            background-color: #fef7e0 !important;
            color: #b06000 !important;
            font-weight: bold;
        }
        .matrix-table th.corner {
            background-color: #f1f3f4;
            font-size: 11px;
            color: #5f6368;
            width: 110px;
        }
        .cell-diagonal {
            background-color: #e8eaed !important;
            color: #9aa0a6;
            font-size: 16px;
        }
        .cell-none {
            background-color: #f1f3f4 !important;
            color: #bdc1c6;
            font-size: 12px;
        }
        .cell-win {
            background-color: #e6f4ea !important;
            color: #137333 !important;
            font-weight: bold;
        }
        .cell-loss {
            background-color: #fce8e6 !important;
            color: #c5221f !important;
        }
        .cell-draw {
            background-color: #fef7e0 !important;
            color: #b06000 !important;
            font-weight: bold;
        }
        .cell-unplayed {
            background-color: #e8f0fe !important;
            color: #1a73e8 !important;
            font-size: 11px;
            line-height: 1.2;
        }
        .cell-info {
            display: block;
            font-size: 11px;
            margin-top: 3px;
            font-weight: normal;
            opacity: 0.85;
        }
        .badge-league {
            display: inline-block;
            padding: 2px 6px;
            font-size: 10px;
            border-radius: 4px;
            margin-left: 5px;
            font-weight: bold;
        }
        .badge-a {
            background-color: #e8f0fe;
            color: #1a73e8;
            border: 1px solid #1a73e8;
        }
        .badge-b {
            background-color: #fef7e0;
            color: #b06000;
            border: 1px solid #b06000;
        }
        </style>
        <div class="matrix-container">
        <table class="matrix-table">
          <thead>
            <tr>
              <th class="corner">H \\ A<br>(ホーム＼アウェイ)</th>
        """
        
        for t in sorted_teams_by_league:
            l = team_leagues.get(t, '')
            header_class = 'header-team-a' if l == 'A' else 'header-team-b'
            badge_class = 'badge-a' if l == 'A' else 'badge-b'
            html += f'<th class="{header_class}">{t}<br><span class="badge-league {badge_class}">L-{l}</span></th>'
            
        html += """
            </tr>
          </thead>
          <tbody>
        """
        
        for t1 in sorted_teams_by_league:
            l1 = team_leagues.get(t1, '')
            header_class1 = 'header-team-a' if l1 == 'A' else 'header-team-b'
            badge_class1 = 'badge-a' if l1 == 'A' else 'badge-b'
            html += f'<tr><th class="{header_class1}" style="text-align: left; padding-left: 12px;">{t1} <span class="badge-league {badge_class1}">L-{l1}</span></th>'
            
            for t2 in sorted_teams_by_league:
                if t1 == t2:
                    html += '<td class="cell-diagonal">＼</td>'
                else:
                    match = match_map.get((t1, t2))
                    if match is None:
                        if (t1, t2) in pool_matches:
                            html += '<td class="cell-none">-</td>'
                        else:
                            html += '<td class="cell-diagonal"></td>'
                    else:
                        status = match['status']
                        score_str = match['score']
                        
                        if status == '通常消化':
                            s1, s2 = match['score1'], match['score2']
                            if s1 > s2:
                                html += f'<td class="cell-win">○<span class="cell-info">{s1}-{s2}</span></td>'
                            elif s1 < s2:
                                html += f'<td class="cell-loss">×<span class="cell-info">{s1}-{s2}</span></td>'
                            else:
                                html += f'<td class="cell-draw">△<span class="cell-info">{s1}-{s2}</span></td>'
                                
                        elif status == '不戦敗':
                            s1, s2 = match['score1'], match['score2']
                            if s1 > s2:
                                html += '<td class="cell-win">○<span class="cell-info">不戦勝</span></td>'
                            else:
                                html += '<td class="cell-loss">×<span class="cell-info">不戦敗</span></td>'
                                
                        elif status == '雨天中止':
                            html += '<td class="cell-none">中止</td>'
                            
                        else:
                            date_val = match.get('date', '')
                            try:
                                formatted_date = datetime.strptime(date_val, "%Y-%m-%d").strftime("%m/%d")
                            except Exception:
                                formatted_date = date_val[5:10].replace('-', '/') if len(date_val) >= 10 else date_val
                                
                            g_name = match.get('ground_name', '')
                            html += f'<td class="cell-unplayed">未<span class="cell-info">{formatted_date}<br>{g_name}</span></td>'
            html += '</tr>'
            
        html += """
          </tbody>
        </table>
        </div>
        """
        
        st.markdown(html, unsafe_allow_html=True)

# --- タブ5: 残試合数確認 ---
with tab5:
    st.header("📊 残試合")
    st.subheader("🔥 未消化試合")
    st.dataframe(pool_df[pool_df["status"] == "未割り当て"], width="stretch", hide_index=True)
    
    st.markdown("リーグ全体の残試合数です。")
    today_str = datetime.now().strftime('%Y-%m-%d')
    remaining_data = []
    
    if not res_df.empty and 'id' in res_df.columns:
        exclude_ids = set(res_df[res_df['status'].isin(['通常消化', '不戦敗', '雨天中止'])]['id'].astype(str).tolist())
    else:
        exclude_ids = set()

    for team in all_teams:
        unassigned = pool_df[pool_df['status'] == '未割り当て']
        unallocated = ((unassigned['team1'] == team) | (unassigned['team2'] == team)).sum() if not unassigned.empty else 0
        past_unplayed = 0
        future_unplayed = 0
        if not sched_df.empty:
            unplayed_sched = sched_df[~sched_df['id'].astype(str).isin(exclude_ids)]
            team_sched = unplayed_sched[(unplayed_sched['team1'] == team) | (unplayed_sched['team2'] == team)]
            if not team_sched.empty:
                past_unplayed = (team_sched['date'].astype(str) < today_str).sum()
                future_unplayed = (team_sched['date'].astype(str) >= today_str).sum()
        remaining_data.append({
            "チーム名": team,
            "総残試合数": unallocated + past_unplayed + future_unplayed,
            "未日程 (プール内)": unallocated,
            "日程済 (過去の未消化)": past_unplayed,
            "日程済 (未来の未消化)": future_unplayed
        })
    remaining_df = pd.DataFrame(remaining_data).sort_values(by="総残試合数", ascending=False)
    st.dataframe(remaining_df, width="stretch", hide_index=True)

# --- タブ6: マスタメンテナンス ---
with tab6:
    st.header("⚙️ マスタ")
    m_tab1, m_tab2, m_tab3, m_tab4, m_tab10, m_tab5, m_tab7, m_tab8, m_tab9 = st.tabs(["🏟️ グラウンド", "🏃 チーム", "📋 確保枠", "🗓️ シーズン設定", "🏆 順位ルール", "💾 バックアップ／復元", "🔄 シーズン切り替え", "📚 過去シーズン", "📝 操作履歴"])

    def validate_master_names(df, column, label):
        """空欄・重複をチェックし、エラーメッセージのリストを返す"""
        errors = []
        if column not in df.columns:
            return [f"{label}の列（{column}）がありません。"]
        names = df[column].fillna("").astype(str).str.strip()
        if (names == "").any():
            errors.append(f"{label}が空欄の行があります。")
        duplicated = names[names.duplicated(keep=False) & (names != "")].unique()
        if len(duplicated) > 0:
            errors.append(f"{label}が重複しています: {', '.join(duplicated)}")
        return errors
    

    def generate_match_pool(teams, cross_mode):
        """チームマスタから対戦プールを生成する。
        teams: team / league 列を持つDataFrame
        cross_mode: 2リーグ時の方式 "1.5周"（リーグ内2回・リーグ間1回）/ "2周"（全て2回）
        戻り値: (pool_df, summary_df, league_info)
        """
        import itertools
        df = teams.copy()
        if "active" in df.columns:
            df = df[df["active"].astype(bool)]
        df["team"] = df["team"].fillna("").astype(str).str.strip()
        df = df[df["team"] != ""]
        if "league" not in df.columns:
            df["league"] = ""
        df["league"] = df["league"].fillna("").astype(str).str.strip()
        leagues = {}
        for _, row in df.iterrows():
            leagues.setdefault(row["league"], []).append(row["team"])
        # league が空欄のみ、または1種類だけなら1リーグ制
        named = {k: v for k, v in leagues.items() if k != ""}
        if len(named) <= 1:
            league_groups = [df["team"].tolist()]
            league_label = "1リーグ制（総当たり2周）"
        elif len(named) == 2:
            league_groups = list(named.values())
            if "" in leagues:
                raise ValueError("league が空欄のチームがあります。全チームにリーグを設定してください。")
            league_label = f"2リーグ制（{cross_mode}）"
        else:
            raise ValueError(f"リーグが3つ以上あります（{', '.join(named.keys())}）。1リーグ制か2リーグ制のみ対応しています。")

        matches = []
        # リーグ内: 総当たり2回（ホーム＆アウェイ入れ替え）
        for group in league_groups:
            for t1, t2 in itertools.combinations(group, 2):
                matches.append({"team1": t1, "team2": t2})
                matches.append({"team1": t2, "team2": t1})

        if len(league_groups) == 2:
            group_a, group_b = league_groups
            if cross_mode == "2周":
                for t_a in group_a:
                    for t_b in group_b:
                        matches.append({"team1": t_a, "team2": t_b})
                        matches.append({"team1": t_b, "team2": t_a})
            else:
                # リーグ間1回: ホーム数が偏らないよう割り当てる
                # リーグ内でのホーム数（各チームともリーグ内チーム数-1）を初期値にして全体で均す
                home_count = {t: len(group_a) - 1 for t in group_a}
                home_count.update({t: len(group_b) - 1 for t in group_b})
                cross = []
                pairs = [(a, b) for a in group_a for b in group_b]
                # 対戦数が多い順に処理し、ホームが少ない方をホームにする
                for a, b in pairs:
                    if home_count[a] <= home_count[b]:
                        cross.append([a, b])
                        home_count[a] += 1
                    else:
                        cross.append([b, a])
                        home_count[b] += 1
                # 局所改善: ホーム数の偏りが減る入れ替えを繰り返す
                def imbalance(counts):
                    vals = list(counts.values())
                    return max(vals) - min(vals)
                improved = True
                while improved and imbalance(home_count) > 1:
                    improved = False
                    for pair in cross:
                        home, away = pair
                        if home_count[home] - home_count[away] >= 2:
                            home_count[home] -= 1
                            home_count[away] += 1
                            pair[0], pair[1] = away, home
                            improved = True
                for home, away in cross:
                    matches.append({"team1": home, "team2": away})

        pool_df = pd.DataFrame(matches, columns=["team1", "team2"])
        pool_df["status"] = "未割り当て"
        summary_rows = []
        for team in df["team"].tolist():
            home = int((pool_df["team1"] == team).sum())
            away = int((pool_df["team2"] == team).sum())
            league_name = df.loc[df["team"] == team, "league"].iloc[0]
            summary_rows.append({"チーム": team, "リーグ": league_name,
                                 "試合数": home + away, "ホーム": home, "アウェイ": away})
        summary_df = pd.DataFrame(summary_rows)
        return pool_df, summary_df, league_label

    with m_tab1:
        # 型の再キャスト（エラー回避）
        grounds_df["is_far"] = parse_bool_series(grounds_df["is_far"])
        grounds_df["maps_url"] = grounds_df["maps_url"].fillna("").astype(str)
        
        edited_grounds_df = st.data_editor(grounds_df, num_rows="dynamic", width="stretch", key="master_grounds_editor", column_config={
            "name": st.column_config.TextColumn("グラウンド名", required=True),
            "is_far": st.column_config.CheckboxColumn("遠方フラグ"),
            "maps_url": st.column_config.TextColumn("GoogleMap URL"),
            "active": st.column_config.CheckboxColumn("有効（使用中）")
        })
        if st.button("💾 グラウンドマスタを保存"):
            errors = validate_master_names(edited_grounds_df, "name", "グラウンド名")
            if errors:
                for e in errors:
                    st.error(e)
            else:
                conn.update(worksheet="grounds", data=edited_grounds_df.fillna(""))
                log_operation("グラウンドマスタ保存", f"{len(edited_grounds_df)}件")
                st.cache_data.clear()
                st.rerun()
            
    with m_tab2:
        # 型の再キャスト（エラー回避）
        teams_df["allow_far"] = parse_bool_series(teams_df["allow_far"])
        
        league_options = sorted(set(["", "A", "B"]) | set(teams_df["league"].fillna("").astype(str).str.strip().unique())) if "league" in teams_df.columns else ["", "A", "B"]
        edited_teams_df = st.data_editor(teams_df, num_rows="dynamic", width="stretch", key="master_teams_editor", column_config={
            "team": st.column_config.TextColumn("チーム名", required=True),
            "league": st.column_config.SelectboxColumn("リーグ", options=league_options),
            "allow_far": st.column_config.CheckboxColumn("遠方対応可否"),
            "active": st.column_config.CheckboxColumn("有効（参加中）")
        })
        if st.button("💾 チームマスタを保存"):
            errors = validate_master_names(edited_teams_df, "team", "チーム名")
            if errors:
                for e in errors:
                    st.error(e)
            else:
                conn.update(worksheet="teams", data=edited_teams_df.fillna(""))
                log_operation("チームマスタ保存", f"{len(edited_teams_df)}件")
                st.cache_data.clear()
                st.rerun()

    with m_tab3:
        st.subheader("📋 確保枠")
        if slots_df.empty:
            st.info("確保枠はありません。")
        else:
            slot_candidates = slots_df.copy()
            slot_candidates.insert(0, "削除", False)
            edited_slots = st.data_editor(
                slot_candidates, width="stretch", hide_index=True,
                disabled=[c for c in slot_candidates.columns if c != "削除"],
                key="delete_slots_editor",
            )
            selected_slots = edited_slots[edited_slots["削除"]]
            assigned_selected = selected_slots[selected_slots["status"] == "割り当て済み"] if "status" in selected_slots.columns else selected_slots.iloc[0:0]
            if not assigned_selected.empty:
                st.warning("割り当て済みの枠は削除できません。先に日程を削除してください。")
            deletable_ids = selected_slots[selected_slots["status"] != "割り当て済み"]["id"].tolist() if "status" in selected_slots.columns else selected_slots["id"].tolist()
            if st.button(f"🗑️ 選択した{len(deletable_ids)}件の枠を削除する", disabled=not deletable_ids):
                updated_slots_df = slots_df[~slots_df["id"].isin(deletable_ids)]
                conn.update(worksheet="available_slots", data=updated_slots_df)
                log_operation("確保枠削除", f"{len(deletable_ids)}件")
                st.cache_data.clear()
                st.session_state["flash_message"] = f"確保枠を{len(deletable_ids)}件削除しました。"
                st.rerun()

    with m_tab4:
        st.subheader("🗓️ シーズン設定")
        st.caption("設定はsettingsシートに保存されます。")
        season_year_input = st.text_input("対象年（例: 2027）", value=SETTINGS.get("season_year", ""))
        max_games_input = st.number_input(
            "月間最大試合数（1チームあたり）", min_value=1, max_value=10,
            value=MAX_GAMES_PER_MONTH, step=1,
        )
        target_month_input = st.text_input(
            "対象月（YYYY-MM、空欄なら翌月を自動対象）",
            value=SETTINGS.get("target_month", ""),
        )
        if st.button("💾 シーズン設定を保存", type="primary"):
            errors = []
            if not season_year_input.strip().isdigit():
                errors.append("対象年は数字で入力してください。")
            tm = target_month_input.strip()
            if tm:
                try:
                    datetime.strptime(tm, "%Y-%m")
                except ValueError:
                    errors.append("対象月は YYYY-MM 形式で入力してください（例: 2027-04）。")
            if errors:
                for e in errors:
                    st.error(e)
            else:
                new_settings = dict(SETTINGS)
                new_settings["season_year"] = season_year_input.strip()
                new_settings["max_games_per_month"] = str(int(max_games_input))
                new_settings["target_month"] = tm
                save_settings(new_settings)
                st.cache_data.clear()
                log_operation("シーズン設定保存", f"対象年={season_year_input.strip()}, 月間最大={max_games_input}, 対象月={tm or '自動'}")
                st.session_state["flash_message"] = ("シーズン設定を保存しました。")
                st.rerun()

    with m_tab5:
        st.subheader("💾 バックアップ／復元")
        st.caption("バックアップは自動作成され、直近5世代を保持します。ここでは復元と削除ができます。")
        # 削除直後の再描画で一覧に残らないよう、削除済みをセッションで除外する
        deleted_prefixes = st.session_state.get("deleted_backup_prefixes", set())
        try:
            backups = [b for b in list_backups() if b not in deleted_prefixes]
        except Exception as e:
            backups = []
            st.error(f"バックアップ一覧の取得に失敗しました: {e}")
        flash = st.session_state.get("backup_flash", None)
        if flash:
            st.success(flash)
        if not backups:
            st.info("バックアップはまだありません。")
        else:
            selected_backup = st.selectbox("復元するバックアップを選択", backups)
            st.warning("復元すると現在のデータが上書きされます。復元の直前に、現在の状態も自動でバックアップされます。")
            confirm_restore = st.checkbox("上書きして復元することに同意します。", key="confirm_restore")
            if st.button("♻️ 選択したバックアップから復元", disabled=not confirm_restore):
                with st.spinner("復元中..."):
                    safety_prefix, restored = restore_backup(selected_backup)
                st.cache_data.clear()
                st.session_state["flash_message"] = (f"復元しました（{', '.join(restored)}）。復元前の状態は {safety_prefix} に保存されています。")
                st.rerun()

            st.markdown("---")
            st.subheader("🗑️ バックアップの削除")
            delete_target = st.selectbox("削除するバックアップを選択", backups, key="delete_backup_select")
            confirm_delete_backup = st.checkbox(
                f"{delete_target} を削除することに同意します（元に戻せません）。",
                key="confirm_delete_backup",
            )
            st.button(
                "🗑️ 選択したバックアップを削除",
                disabled=not confirm_delete_backup,
                on_click=_delete_backup_callback,
                args=(delete_target,),
            )
            if flash:
                if "失敗" in flash:
                    st.error(flash)
                else:
                    st.success(flash)
                st.session_state.pop("backup_flash", None)
    with m_tab7:
        st.subheader("🔄 シーズン切り替え")
        st.caption("ステップ1で旧シーズンを保存・初期化し、ステップ2で新シーズンを開始します。実行前に自動バックアップします。")
        switch_flash = st.session_state.pop("switch_flash", None)
        if switch_flash:
            st.success(switch_flash)
        current_year = SETTINGS.get("season_year", "")

        st.markdown("### ステップ1: 保存と初期化")
        archive_year = st.text_input("アーカイブするシーズン（年）", value=str(current_year), key="archive_year")
        st.markdown(
            f"- 現在の schedule / results / teams / match_pool を `archive_{archive_year}_*` として保存\n"
            f"- schedule / results / NG日 / 確保枠 を初期化（teams / grounds はそのまま）"
        )
        if archive_year.strip() in list_archives():
            st.warning(f"{archive_year} 年のアーカイブは既に存在します。実行すると上書きされます。")
        confirm_step1 = st.checkbox("ステップ1を実行することに同意します。", key="confirm_switch_step1")
        if st.button("📦 ステップ1を実行（アーカイブ・初期化）", type="primary", disabled=not confirm_step1):
            if not archive_year.strip().isdigit():
                st.error("年は数字で入力してください。")
            else:
                with st.spinner("バックアップ・アーカイブ・初期化を実行中..."):
                    backup_prefix = create_backup()
                    archive_current_season(archive_year.strip(), current_dataframes())
                    for sheet_name, df in [("schedule", sched_df), ("results", res_df),
                                           ("unavailable_days", ng_df),
                                           ("available_slots", slots_df)]:
                        conn.update(worksheet=sheet_name, data=pd.DataFrame(columns=df.columns))
                    log_operation("シーズン切り替え ステップ1", f"{archive_year.strip()}年をアーカイブ・初期化")
                st.cache_data.clear()
                st.session_state["switch_flash"] = f"ステップ1が完了しました。{archive_year}年をアーカイブしました。実行前の状態は {backup_prefix} に保存されています。次にステップ2でチームマスタを整備してください。"
                st.rerun()

        st.markdown("---")
        st.markdown("### ステップ2: チーム整備と開始")
        st.caption("参加しないチームは「有効」を外してください。チーム名を変えると旧シーズンの履歴と一致しなくなります。")
        try:
            default_new_year = str(int(current_year) + 1)
        except Exception:
            default_new_year = ""
        new_year = st.text_input("新シーズン（年）", value=default_new_year, key="new_season_year")
        switch_cross_mode = st.radio(
            "新シーズンの方式（2リーグ制の場合）",
            ["1.5周", "2周"],
            horizontal=True,
            key="switch_cross_mode",
        )
        league_options = sorted(set(["", "A", "B"]) | set(teams_df["league"].fillna("").astype(str).str.strip().unique())) if "league" in teams_df.columns else ["", "A", "B"]
        edited_switch_teams = st.data_editor(
            teams_df, num_rows="dynamic", width="stretch", key="switch_teams_editor",
            column_config={
                "team": st.column_config.TextColumn("チーム名", required=True),
                "league": st.column_config.SelectboxColumn("リーグ", options=league_options),
                "allow_far": st.column_config.CheckboxColumn("遠方対応可否"),
                "active": st.column_config.CheckboxColumn("有効（参加中）"),
            },
        )
        # 整備内容の確認表示
        active_switch = edited_switch_teams[edited_switch_teams["active"].astype(bool)] if "active" in edited_switch_teams.columns else edited_switch_teams
        if "league" in active_switch.columns:
            league_counts = active_switch["league"].fillna("").astype(str).str.strip().value_counts()
            summary_text = "、".join(
                f"{league if league else '（リーグ未設定）'}: {count}チーム"
                for league, count in league_counts.items()
            )
            st.write(f"有効チーム {len(active_switch)}チーム（{summary_text}）")
            if (active_switch["league"].fillna("").astype(str).str.strip() == "").any() and league_counts.drop(labels=[""], errors="ignore").shape[0] >= 2:
                st.warning("リーグ未設定の有効チームがあります。2リーグ制の場合は全チームにリーグを設定してください。")
        try:
            preview_pool, preview_summary, preview_label = generate_match_pool(edited_switch_teams, switch_cross_mode)
            st.write(f"**プレビュー: {preview_label} ／ 全{len(preview_pool)}試合**")
            st.dataframe(preview_summary, width="stretch", hide_index=True)
        except Exception as e:
            st.warning(f"プレビューを生成できません: {e}")
        confirm_step2 = st.checkbox("上記のチームマスタで新シーズンを開始することに同意します。", key="confirm_switch_step2")
        if st.button("⚾ ステップ2を実行（マスタ保存・プール生成）", type="primary", disabled=not confirm_step2):
            errors = validate_master_names(edited_switch_teams, "team", "チーム名")
            if not new_year.strip().isdigit():
                errors.append("新シーズンの年は数字で入力してください。")
            if errors:
                for e in errors:
                    st.error(e)
            else:
                with st.spinner("バックアップ・マスタ保存・プール生成を実行中..."):
                    backup_prefix = create_backup()
                    conn.update(worksheet="teams", data=edited_switch_teams.fillna(""))
                    new_pool, new_summary, league_label = generate_match_pool(edited_switch_teams, switch_cross_mode)
                    conn.update(worksheet="match_pool", data=new_pool)
                    new_settings = dict(SETTINGS)
                    new_settings["season_year"] = new_year.strip()
                    new_settings["target_month"] = ""
                    save_settings(new_settings)
                    log_operation("シーズン切り替え ステップ2", f"{new_year.strip()}年開始（{league_label}、全{len(new_pool)}試合）")
                st.cache_data.clear()
                st.session_state["switch_flash"] = (
                    f"ステップ2が完了しました。{new_year}年シーズン（{league_label}、全{len(new_pool)}試合）を開始しました。"
                    f"実行前の状態は {backup_prefix} に保存されています。"
                )
                st.rerun()

    with m_tab8:
        st.subheader("📚 過去シーズン")
        archive_years = list_archives()
        if not archive_years:
            st.info("アーカイブ済みのシーズンはまだありません。")
        else:
            selected_year = st.selectbox("シーズンを選択", archive_years, key="archive_year_select")
            archive_data = load_archive(selected_year)
            arch_teams = archive_data.get("teams", pd.DataFrame())
            arch_sched = archive_data.get("schedule", pd.DataFrame())
            arch_res = archive_data.get("results", pd.DataFrame())
            if arch_teams.empty or arch_sched.empty:
                st.warning("このシーズンのデータが読み込めませんでした。")
            else:
                arch_matches = get_processed_matches(arch_sched, arch_res)
                arch_team_list = arch_teams["team"].tolist()
                arch_standings = pd.DataFrame(calculate_standings(arch_team_list, arch_matches))
                if "league" in arch_teams.columns:
                    league_map = dict(zip(arch_teams["team"], arch_teams["league"]))
                    arch_standings["リーグ"] = arch_standings["team"].map(league_map)
                display_cols = {
                    "rank": "順位", "team": "チーム名", "played": "試合数",
                    "wins": "勝", "losses": "敗", "draws": "分",
                    "win_pct": "勝率", "goals_for": "得点",
                    "goals_against": "失点", "goal_diff": "得失点差",
                }
                arch_display = arch_standings.rename(columns=display_cols)
                cols = [c for c in ["順位", "チーム名", "リーグ", "試合数", "勝", "敗", "分", "勝率", "得点", "失点", "得失点差"] if c in arch_display.columns]
                st.write(f"**{selected_year}年シーズン 順位表**")
                st.dataframe(arch_display[cols], width="stretch", hide_index=True)
                with st.expander("試合一覧を見る"):
                    match_rows = [{
                        "日付": m.get("date", ""), "ホーム": m["team1"], "アウェイ": m["team2"],
                        "スコア": m.get("score", "-"), "状態": m.get("status", ""),
                        "グラウンド": m.get("ground_name", ""),
                    } for m in arch_matches]
                    st.dataframe(pd.DataFrame(match_rows), width="stretch", hide_index=True)

    with m_tab10:
        st.subheader("🏆 順位ルール")
        st.caption("順位表の計算にだけ影響します。いつ変更しても大丈夫です。")
        ranking_labels = {
            "win_pct": "勝率", "wins": "勝ち数", "goal_diff": "得失点差",
            "goals_for": "総得点", "goals_against": "失点の少なさ",
            "losses": "負け数の少なさ", "draws": "引き分け数", "h2h": "直接対決",
        }
        current_ranking = [c for c in str(SETTINGS.get("ranking_order", "")).split(",") if c in ranking_labels]
        ranking_inputs = []
        for priority in range(1, 6):
            options = ["なし"] + list(ranking_labels.values())
            default_label = ranking_labels[current_ranking[priority - 1]] if priority - 1 < len(current_ranking) else "なし"
            selected = st.selectbox(
                f"優先{priority}", options, index=options.index(default_label),
                key=f"ranking_priority_{priority}",
            )
            if selected != "なし":
                ranking_inputs.append([k for k, v in ranking_labels.items() if v == selected][0])
        if st.button("💾 順位ルールを保存", type="primary"):
            new_settings = dict(SETTINGS)
            new_settings["ranking_order"] = ",".join(dict.fromkeys(ranking_inputs)) or "win_pct,wins,goal_diff,h2h"
            save_settings(new_settings)
            st.cache_data.clear()
            log_operation("順位ルール保存", new_settings["ranking_order"])
            st.session_state["flash_message"] = ("順位ルールを保存しました。")
            st.rerun()

    with m_tab9:
        st.subheader("📝 操作履歴")
        st.caption("直近500件の操作記録です。")
        try:
            operation_log_df = conn.read(worksheet="operation_log", ttl=600)
        except Exception:
            operation_log_df = pd.DataFrame()
        if operation_log_df is None or operation_log_df.empty:
            st.info("操作履歴はまだありません。")
        else:
            display_log = operation_log_df.rename(columns={
                "timestamp": "日時（日本時間）", "action": "操作", "detail": "詳細",
            })
            st.dataframe(display_log.iloc[::-1], width="stretch", hide_index=True)
