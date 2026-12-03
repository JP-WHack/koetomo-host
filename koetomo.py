#!/usr/bin/env python3

import argparse
import collections
import csv
import datetime as dt
import json
import logging
import os
import random
import re
import shutil
import string
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser

try:
    import readline
except ImportError:
    pass


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")
STATE_PATH = os.path.join(SCRIPT_DIR, "state.json")
LOG_PATH = os.path.join(SCRIPT_DIR, "room.log")

API_BASE = "https://a.koetomo.fun/api"
ROOM_URL = "https://koetomo.fun/rooms/{}"
NOTICE_STATE_FILE = os.path.expanduser("~/.koetomo_seen_notices.json")
ARRIVAL_STATE_FILE = os.path.expanduser("~/.koetomo_last_arrival.txt")
HISTORY_FILE = os.path.expanduser("~/.koetomo_room_history.csv")
JST = dt.timezone(dt.timedelta(hours=9))

MIN_INTERVAL = 60
MIN_POLL = 5.0
WRITE_GAP = 1.5
COMMENT_DELAY = 0.5
NEWCOMER_INTERVAL = 1.5
REQUEST_TIMEOUT = 15

RETRY_WAIT = 10.0
RETRY_BACKOFF = 2.0
RETRY_WAIT_MAX = 60.0
MAX_RETRIES = 4

ERROR_BACKOFF_BASE = 15.0
ERROR_BACKOFF_MAX = 120.0

COLOR_INFO, COLOR_SUCCESS, COLOR_NOTICE = "info", "success", "notice"
COLOR_WARN, COLOR_ERROR, COLOR_MUTED = "warn", "error", "muted"

DEFAULT_WELCOME = (
    "🎉 {name}さんが入室しました！\n"
    "🎂 年齢: {age}\n"
    "📝 自己紹介: {comment}\n"
    "👍 いいね: {liked}\n"
    "🕐 最終ログイン: {login}\n"
    "⚠️ 警告数: {warning}回\n"
    "🚫 ペナルティ: {penalty}"
)

DEFAULT_CONFIG = {
    "uid": "",
    "auth_token": "",
    "session_id": "",
    "user_agent": "Mozilla/5.0 (personal notifier script)",
    "bot": {
        "poll_min": 5.0,
        "poll_max": 6.0,
        "welcome_comment": True,
        "welcome_template": DEFAULT_WELCOME,
        "welcome_cooldown_min": 30,
        "auto_speaker": True,
        "speaker_skip_penalty": True,
        "speaker_max_warnings": 3,
        "blocklist": [],
        "auto_kick_blocklist": False,
    },
}


ENV_KEYS = {"uid": "KOETOMO_UID", "auth_token": "KOETOMO_TOKEN",
            "session_id": "KOETOMO_SESSION_ID"}


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            user = json.load(f)
    except FileNotFoundError:
        user = {}
    except json.JSONDecodeError as e:
        sys.exit(f"{CONFIG_PATH} の書式が正しくありません: {e}")
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    for key, env in ENV_KEYS.items():
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    cfg["uid"] = str(cfg["uid"])
    return cfg


def save_bot_config() -> None:
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data["bot"] = CFG["bot"]
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def require_auth() -> None:
    if not CFG["uid"] or not CFG["auth_token"]:
        if not os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_CONFIG, f, ensure_ascii=False, indent=2)
            sys.exit(f"{CONFIG_PATH} を作成しました。uid と auth_token を書き込んでから再実行してください。")
        sys.exit(f"{CONFIG_PATH} の uid と auth_token を設定してください。")


CFG = load_config()
UID = CFG["uid"]


def load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def remember_room(room_id: int, title: str = "", connection: str = "") -> None:
    st = load_state()
    recent = [r for r in st.get("recent", []) if r.get("id") != room_id]
    old = next((r for r in st.get("recent", []) if r.get("id") == room_id), {})
    title = title or old.get("title", "")
    recent.insert(0, {"id": room_id, "title": title,
                      "at": dt.datetime.now(JST).strftime("%Y-%m-%d %H:%M")})
    st.update(last_room=room_id, recent=recent[:8])
    if title:
        st["last_title"] = title
    if connection:
        st["connection_type"] = connection
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


def last_room() -> tuple[int | None, str]:
    st = load_state()
    rid = st.get("last_room")
    title = next((r.get("title", "") for r in st.get("recent", []) if r.get("id") == rid), "")
    return (rid if isinstance(rid, int) else None), title


USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
ESC = "\x1b"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[78]")


def _sgr(code: str) -> str:
    return f"{ESC}[{code}m" if USE_COLOR else ""


def fg(n: int) -> str:
    return _sgr(f"38;5;{n}")


def bg(n: int) -> str:
    return _sgr(f"48;5;{n}")


RESET, BOLD, DIM = _sgr("0"), _sgr("1"), _sgr("2")
ACCENT, SUB, OK_C, WARN_C, ERR_C, GRAY, WHITE = fg(213), fg(87), fg(84), fg(221), fg(203), fg(244), fg(255)
BAND = bg(236)
BAND2 = bg(234)

CARD_COLORS = {COLOR_INFO: 105, COLOR_SUCCESS: 84, COLOR_NOTICE: 205,
               COLOR_WARN: 221, COLOR_ERROR: 203, COLOR_MUTED: 247}


def width(text: str) -> int:
    return sum(0 if unicodedata.combining(ch) or ch in "️‍⁠​"
               else 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in ANSI_RE.sub("", str(text)))


def pad(text: str, w: int) -> str:
    return f"{text}{' ' * max(w - width(text), 0)}"


def trunc(text: str, w: int) -> str:
    text = str(text)
    if width(text) <= w:
        return text
    outp, used = "", 0
    for ch in text:
        cw = width(ch)
        if used + cw > w - 1:
            break
        outp += ch
        used += cw
    return outp + "…"


def pill(text: str, bg_n: int, fg_n: int = 16) -> str:
    if not USE_COLOR:
        return f"[{text}]"
    return f"{bg(bg_n)}{fg(fg_n)}{BOLD} {text} {RESET}"


def render_segs(segs: list[tuple[str, str]], cols: int, base: str = "") -> str:
    parts, used = [], 0
    for text, style in segs:
        room = cols - used
        if room <= 0:
            break
        if width(text) > room:
            text = trunc(text, room)
        parts.append(f"{base}{style}{text}{RESET}")
        used += width(text)
    parts.append(f"{base}{' ' * max(cols - used, 0)}{RESET}")
    return "".join(parts)


def term_size() -> tuple[int, int]:
    try:
        s = os.get_terminal_size(sys.__stdout__.fileno())
        return s.columns, s.lines
    except (OSError, ValueError, AttributeError):
        s = shutil.get_terminal_size((80, 24))
        return s.columns, s.lines


def clear_screen() -> None:
    if USE_COLOR:
        print(f"{ESC}[2J{ESC}[H", end="")


_SCREEN = None


def out(text: str = "") -> None:
    if _SCREEN is not None and _SCREEN.active:
        _SCREEN.emit(str(text))
    else:
        print(text, flush=True)


def ask(label: str) -> str:
    if _SCREEN is not None and _SCREEN.active:
        return _SCREEN.input(ANSI_RE.sub("", label) + " ❯ ").strip()
    return input(f"  {SUB}›{RESET} {label} › ").strip()


def confirm(question: str) -> bool:
    try:
        if _SCREEN is not None and _SCREEN.active:
            ans = _SCREEN.input(f"? {question.strip()} よろしいですか (y/N) ❯ ")
        else:
            ans = input(f"  {WARN_C}?{RESET} {question.strip()} よろしいですか？ {GRAY}(y/N){RESET} › ")
        return ans.strip().lower() == "y"
    except (KeyboardInterrupt, EOFError):
        return False


logger = logging.getLogger("koetomo")

TAGS = {
    "入室": (35, 16), "退室": (240, 255), "歓迎": (205, 16), "昇格": (141, 16),
    "操作": (75, 16), "キック": (203, 16), "注意": (221, 16), "失敗": (160, 255),
    "情報": (238, 252), "待機": (180, 16), "開始": (45, 16), "終了": (240, 255),
}
LEVEL_TAG = {logging.WARNING: "注意", logging.ERROR: "失敗", logging.CRITICAL: "失敗"}


def log(tag: str, msg: str, *args, level: int = logging.INFO) -> None:
    logger.log(level, msg, *args, extra={"tag": tag})


class _ScreenFormatter(logging.Formatter):
    def format(self, record):
        msg = record.getMessage()
        if record.exc_info:
            msg += "\n" + self.formatException(record.exc_info)
        tag = getattr(record, "tag", None) or LEVEL_TAG.get(record.levelno, "情報")
        bgc, fgc = TAGS.get(tag, TAGS["情報"])
        color = {logging.WARNING: WARN_C, logging.ERROR: ERR_C}.get(record.levelno, "")
        t = time.strftime("%H:%M:%S", time.localtime(record.created))
        label = pill(pad(tag, 6), bgc, fgc)
        lines = msg.split("\n")
        indent = " " * (width(t) + 3 + 8 + 1)
        return "\n".join([f" {GRAY}{t}{RESET}  {label} {color}{lines[0]}{RESET}"]
                         + [f"{indent}{color}{line}{RESET}" for line in lines[1:]])


class _FileFormatter(logging.Formatter):
    def format(self, record):
        record.tagtext = f"[{getattr(record, 'tag', '') or LEVEL_TAG.get(record.levelno, '情報')}] "
        return ANSI_RE.sub("", super().format(record))


class _OutHandler(logging.Handler):
    def emit(self, record):
        try:
            out(self.format(record))
        except Exception:
            self.handleError(record)


def setup_logging() -> None:
    if logger.handlers:
        return
    screen = _OutHandler()
    screen.setFormatter(_ScreenFormatter())
    file = logging.FileHandler(LOG_PATH, encoding="utf-8")
    file.setFormatter(_FileFormatter("%(asctime)s [%(levelname)s] %(tagtext)s%(message)s",
                                     "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(screen)
    logger.addHandler(file)
    logger.setLevel(logging.INFO)
    logger.propagate = False


NET_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError)

_session = {"id": CFG.get("session_id", "")}
_write_lock = threading.Lock()
_last_write = [0.0]


def _req_id() -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=8))


def _headers(has_body: bool = False) -> dict:
    h = {
        "accept": "application/json, text/plain, */*",
        "auth-token": CFG["auth_token"],
        "uid": UID,
        "x-koetomo-request-id": str(uuid.uuid4()),
        "origin": "https://koetomo.fun",
        "referer": "https://koetomo.fun/",
        "user-agent": CFG["user_agent"],
    }
    if _session["id"]:
        h["cookie"] = f"_session_id={_session['id']}"
    if has_body:
        h["content-type"] = "application/json"
    return h


def _update_session(headers) -> None:
    for c in headers.get_all("set-cookie") or []:
        m = re.match(r"\s*_session_id=([^;]+)", c)
        if m:
            _session["id"] = m.group(1)


def _throttle() -> None:
    with _write_lock:
        gap = WRITE_GAP - (time.monotonic() - _last_write[0])
        if gap > 0:
            time.sleep(gap)
        _last_write[0] = time.monotonic()


def api(method: str, path: str, params: list | dict | None = None,
        body: dict | None = None, retry: bool = False):
    if isinstance(params, dict):
        params = list(params.items())
    attempts = MAX_RETRIES if retry else 1
    wait = RETRY_WAIT
    status, text = 0, ""
    for attempt in range(1, attempts + 1):
        q = [("req_id", _req_id())] + list(params or [])
        url = f"{API_BASE}{path}?" + urllib.parse.urlencode(q, safe="[]:")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, headers=_headers(data is not None), method=method)
        if method != "GET":
            _throttle()
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as res:
                status, text = res.status, res.read().decode("utf-8", errors="replace")
                _update_session(res.headers)
        except urllib.error.HTTPError as e:
            status, text = e.code, e.read().decode("utf-8", errors="replace")
        except NET_ERRORS as e:
            timed_out = isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError)
            if timed_out and attempt < attempts:
                log("待機", "タイムアウト %s %s (%d/%d) → %.0f秒待機", method, path, attempt, attempts, wait,
                    level=logging.WARNING)
                time.sleep(wait)
                wait = min(wait * RETRY_BACKOFF, RETRY_WAIT_MAX)
                continue
            raise
        if status == 429 and attempt < attempts:
            log("待機", "429 アクセス過多 %s %s (%d/%d) → %.0f秒待機", method, path, attempt, attempts, wait,
                level=logging.WARNING)
            time.sleep(wait)
            wait = min(wait * RETRY_BACKOFF, RETRY_WAIT_MAX)
            continue
        break
    try:
        return status, json.loads(text) if text else {}
    except json.JSONDecodeError:
        return status, text


def _ok(status) -> bool:
    return isinstance(status, int) and 200 <= status < 300


def api_create_room(description: str, connection_type: str):
    return api("POST", "/rooms", body={"description": description, "is_public": True,
                                       "connection_type": connection_type})


def api_change_role(room_id: int, user_id: int, role: str):
    return api("POST", f"/rooms/{room_id}/change_role",
               body={"id": room_id, "role_type": role, "target_id": user_id}, retry=True)


def api_kick(room_id: int, user_id: int):
    return api("POST", f"/rooms/{room_id}/kick",
               body={"id": room_id, "target_id": user_id}, retry=True)


def api_comment(room_id: int, text: str):
    return api("POST", f"/rooms/{room_id}/comment",
               body={"room_id": room_id, "comment": text}, retry=True)


def api_join(room_id: int):
    return api("POST", f"/rooms/{room_id}/join", body={"id": room_id})


def api_leave(room_id: int):
    return api("DELETE", f"/rooms/{room_id}/leave")


def fetch_profiles(user_ids: list) -> tuple[int, list[dict]]:
    status, data = api("GET", "/users", [("ids[]", u) for u in user_ids])
    if not _ok(status):
        return status, []
    data = _unwrap(data)
    users = data if isinstance(data, list) else [data]
    return status, [u for u in users if isinstance(u, dict)]


def fetch_profile(user_id: int) -> dict | None:
    try:
        _, users = fetch_profiles([user_id])
    except NET_ERRORS as e:
        log("失敗", "プロフィール取得失敗 user_id=%d: %s", user_id, e, level=logging.ERROR)
        return None
    return users[0] if users else None


LABELS = {
    "id": "ID", "uid": "ユーザーID", "user_id": "ユーザーID", "owner_id": "オーナーID",
    "room_id": "ルームID", "target_id": "対象ユーザーID", "name": "名前", "nickname": "ニックネーム",
    "display_name": "表示名", "screen_name": "ユーザー名", "title": "タイトル",
    "introduction": "自己紹介", "profile": "プロフィール", "bio": "自己紹介",
    "description": "説明", "comment": "コメント", "message": "メッセージ",
    "gender": "性別", "sex": "性別", "age": "年齢", "birthday": "誕生日",
    "prefecture": "都道府県", "area": "地域", "status": "状態", "role": "役割",
    "role_type": "役割", "category": "カテゴリ", "tags": "タグ", "tag": "タグ",
    "room_type": "ルームの種類", "max_users": "最大人数", "capacity": "定員",
    "users_count": "参加人数", "user_count": "参加人数", "member_count": "参加人数",
    "members_count": "参加人数", "listeners_count": "リスナー数",
    "speakers_count": "スピーカー数",
    "followers_count": "フォロワー数", "follower_count": "フォロワー数",
    "follows_count": "フォロー数", "following_count": "フォロー数",
    "friends_count": "フレンド数", "likes_count": "いいね数", "liked_count": "いいね数",
    "warning_count": "警告数", "is_in_penalty_period": "ペナルティ期間中",
    "login_status_with_unit": "ログイン状況",
    "unread_count": "未読数", "unread_notices_count": "未読お知らせ数",
    "notices_count": "お知らせ数", "count": "件数", "level": "レベル",
    "is_online": "オンライン中", "online": "オンライン中",
    "is_public": "公開ルーム", "public": "公開ルーム",
    "is_private": "非公開", "private": "非公開", "locked": "鍵付き", "is_locked": "鍵付き",
    "users": "参加者", "members": "参加者", "listeners": "リスナー",
    "speakers": "スピーカー", "owner": "オーナー", "owner_user": "オーナー",
    "speaker_applicants": "スピーカー申請中", "applicants": "申請中",
    "connection_type": "接続方式",
    "opened_at": "開始日時", "closed_at": "終了日時", "close_at": "終了予定",
    "created_at": "作成日時", "updated_at": "更新日時", "started_at": "開始日時",
    "ended_at": "終了日時", "last_login_at": "最終ログイン",
    "last_logged_in_at": "最終ログイン", "last_read_notice_at": "お知らせ最終既読",
}

WORDS = {
    "is": "", "has": "", "id": "ID", "ids": "ID", "url": "URL", "user": "ユーザー",
    "users": "ユーザー", "room": "ルーム", "rooms": "ルーム", "owner": "オーナー",
    "speaker": "スピーカー", "speakers": "スピーカー", "listener": "リスナー",
    "listeners": "リスナー", "applicant": "申請者", "applicants": "申請者",
    "member": "メンバー", "members": "メンバー", "public": "公開", "private": "非公開",
    "connection": "接続", "type": "種類", "kind": "種類", "mode": "モード",
    "opened": "開始", "open": "開始", "closed": "終了", "close": "終了予定",
    "start": "開始", "started": "開始", "end": "終了", "ended": "終了",
    "at": "日時", "time": "時間", "date": "日付", "duration": "時間", "expires": "期限",
    "last": "最終", "first": "最初", "read": "既読", "unread": "未読",
    "notice": "お知らせ", "notices": "お知らせ", "count": "数", "total": "合計",
    "max": "最大", "min": "最小", "limit": "上限", "image": "画像", "icon": "アイコン",
    "avatar": "アイコン", "thumbnail": "サムネイル", "voice": "ボイス", "call": "通話",
    "follow": "フォロー", "follows": "フォロー", "followed": "フォロー済み",
    "following": "フォロー中", "follower": "フォロワー", "followers": "フォロワー",
    "friend": "フレンド", "friends": "フレンド", "like": "いいね", "likes": "いいね",
    "liked": "いいね", "warning": "警告", "warnings": "警告", "penalty": "ペナルティ",
    "period": "期間", "in": "", "with": "", "unit": "",
    "block": "ブロック", "blocked": "ブロック済み", "mute": "ミュート", "muted": "ミュート中",
    "verified": "認証済み", "premium": "プレミアム", "point": "ポイント", "points": "ポイント",
    "rank": "ランク", "level": "レベル", "enabled": "有効", "visible": "表示",
    "online": "オンライン", "status": "状態", "name": "名前", "title": "タイトル",
    "message": "メッセージ", "comment": "コメント", "comments": "コメント",
    "description": "説明", "profile": "プロフィール", "age": "年齢", "gender": "性別",
    "area": "地域", "prefecture": "都道府県", "tag": "タグ", "tags": "タグ",
    "created": "作成", "updated": "更新", "deleted": "削除", "password": "パスワード",
    "role": "役割", "category": "カテゴリ", "number": "番号", "num": "数",
    "invite": "招待", "invited": "招待済み", "kick": "キック", "kicked": "キック済み",
    "ban": "BAN", "banned": "BAN済み", "new": "新規", "recent": "最近",
    "chat": "チャット", "text": "テキスト", "audio": "音声", "video": "ビデオ",
    "mic": "マイク", "sound": "音", "share": "共有", "link": "リンク", "code": "コード",
    "reply": "返信", "report": "通報", "view": "閲覧", "views": "閲覧数",
    "visit": "訪問", "visits": "訪問数", "score": "スコア", "setting": "設定",
    "settings": "設定", "notification": "通知", "notifications": "通知",
    "push": "プッシュ", "email": "メール", "phone": "電話", "birth": "誕生",
    "job": "職業", "hobby": "趣味", "location": "場所", "language": "言語",
    "official": "公式", "event": "イベント", "events": "イベント", "gift": "ギフト",
    "gifts": "ギフト", "coin": "コイン", "coins": "コイン", "login": "ログイン",
    "allow": "許可", "allowed": "許可", "only": "限定", "age_limit": "年齢制限",
    "password_protected": "パスワード付き", "protected": "保護", "hidden": "非表示",
    "anonymous": "匿名", "guest": "ゲスト", "host": "ホスト", "permission": "権限",
}

HIDDEN_KEYS = {"token", "auth_token", "access_token", "skyway_token", "password",
               "secret", "session_id", "api_key"}

VALUES = {
    "p2p": "P2P（参加者どうしで直接接続）", "sfu": "SFU（サーバー経由で接続）",
    "male": "男性", "female": "女性", "other": "その他", "unknown": "不明",
    "owner": "オーナー", "speaker": "スピーカー", "listener": "リスナー",
    "admin": "管理者", "moderator": "モデレーター", "member": "メンバー",
    "public": "公開", "private": "非公開", "open": "開催中", "opened": "開催中",
    "closed": "終了", "active": "有効", "inactive": "無効", "online": "オンライン",
    "offline": "オフライン", "pending": "保留中", "approved": "承認済み",
    "rejected": "却下",
}

IMAGE_KEYS = ("icon_url", "image_url", "avatar_url", "avatar", "profile_image_url",
              "thumbnail_url", "icon", "image")
TITLE_KEYS = ("nickname", "display_name", "name", "screen_name", "title")

_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


def _jst_str(value: str) -> str:
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return t.astimezone(JST).strftime("%Y年%m月%d日 %H:%M")
    except ValueError:
        return value


def _norm(key: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", str(key)).lower()


def _label(key: str) -> str:
    k = _norm(key)
    if k in LABELS:
        return LABELS[k]
    words = [w for w in re.split(r"[_\-\s]+", k) if w]
    if words and all(w in WORDS for w in words):
        text = "".join(WORDS[w] for w in words)
        if text:
            return text
    return f"未分類の項目（{key}）"


def _is_hidden(key: str) -> bool:
    k = _norm(key)
    return k in HIDDEN_KEYS or k.endswith("_token") or k.endswith("_secret")


def _value_str(value) -> str:
    if value is None or value == "":
        return "なし"
    if isinstance(value, bool):
        return "はい" if value else "いいえ"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        if _ISO_RE.match(value):
            return _jst_str(value)
        return VALUES.get(value.lower(), value)
    if isinstance(value, list):
        if not value:
            return "なし"
        if all(not isinstance(v, (dict, list)) for v in value):
            text = "、".join(_value_str(v) for v in value[:15])
            return text + (f" ほか{len(value) - 15}件" if len(value) > 15 else "")
        names = [_pick_title(v) for v in value if isinstance(v, dict)]
        names = [n for n in names if n]
        if names:
            text = "、".join(names[:15])
            return f"{len(value)}人（{text}{' ほか' if len(names) > 15 else ''}）"
        return f"{len(value)}件"
    if isinstance(value, dict):
        who = _pick_title(value)
        if who:
            uid = value.get("id") or value.get("user_id")
            return f"{who}（ID: {uid}）" if uid else who
        return f"{len(value)}項目"
    return str(value)


def _pick_title(d: dict) -> str | None:
    for k in TITLE_KEYS:
        if d.get(k):
            return str(d[k])
    return None


def _pick_image(d: dict) -> str | None:
    for k in IMAGE_KEYS:
        v = d.get(k)
        if isinstance(v, str) and v.startswith("http"):
            return v
        if isinstance(v, dict):
            u = v.get("url")
            if isinstance(u, str) and u.startswith("http"):
                return u
    return None


def _flatten(d: dict, prefix: str = "") -> list[tuple[str, object]]:
    items = []
    for k, v in d.items():
        if _is_hidden(k):
            continue
        name = f"{prefix}{_label(k)}"
        if isinstance(v, dict) and v and len(v) <= 8 and not _pick_title(v):
            items.extend(_flatten(v, prefix=f"{name} / "))
        else:
            items.append((name, v))
    return items


def _unwrap(data):
    while isinstance(data, dict) and len(data) == 1:
        inner = next(iter(data.values()))
        if isinstance(inner, (dict, list)):
            data = inner
        else:
            break
    return data


def dict_to_card(d: dict, title: str, color: str = COLOR_INFO) -> dict:
    fields, long_texts = [], []
    for name, value in _flatten(d):
        if isinstance(value, str) and value.startswith("http"):
            continue
        text = _value_str(value)
        if len(text) > 60:
            long_texts.append(f"**{name}**\n{text[:900]}")
        else:
            fields.append((name, text[:300]))
    c = {"title": title, "color": color, "fields": fields[:30]}
    if len(fields) > 30:
        c["fields"].append(("その他", f"ほか {len(fields) - 30} 項目"))
    if long_texts:
        c["text"] = "\n\n".join(long_texts)[:3500]
    return c


def print_card(c: dict) -> None:
    col = fg(CARD_COLORS.get(c.get("color"), 105))
    bar = f"  {col}▌{RESET} "
    out("")
    out(f"{bar}{col}{BOLD}{c.get('title', '')}{RESET}")
    if c.get("text"):
        text = re.sub(r"\*\*(.+?)\*\*", lambda m: f"{BOLD}{m.group(1)}{RESET}", c["text"])
        out(bar)
        for line in text.splitlines():
            out(bar + line)
    fields = c.get("fields") or []
    if fields:
        out(bar)
        nw = min(max(width(n) for n, _ in fields), 24)
        for name, value in fields:
            lines = str(value).splitlines() or [""]
            out(f"{bar}{GRAY}{pad(trunc(name, nw), nw)}{RESET}  {lines[0]}")
            for more in lines[1:]:
                out(f"{bar}{' ' * nw}  {more}")


def card(title: str, text: str = "", color: str = COLOR_INFO,
         fields: list[tuple[str, object]] | None = None) -> None:
    print_card({"title": title, "text": text, "color": color,
                "fields": [(n, str(v) if str(v) else "なし") for n, v in (fields or [])]})


def error_card(title: str, status, data) -> None:
    detail = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    card(f"{title}に失敗しました", color=COLOR_ERROR,
         fields=[("HTTPステータス", status), ("考えられる原因", _status_hint(status))],
         text=f"サーバーの応答:\n{detail[:500]}" if detail and detail != "{}" else "")


def _status_hint(status) -> str:
    if not isinstance(status, int):
        return "通信エラー"
    return {
        400: "送信内容が正しくありません（文字数オーバー・ルーム終了など）",
        401: "トークンが無効です。ログインし直してトークンを更新してください",
        403: "権限がありません（ホスト権限がない、またはトークンが無効です）",
        404: "指定したIDが見つかりません（ルームが終了した可能性もあります）",
        422: "送信内容が受け付けられませんでした（対象がルームにいない等）",
        429: "アクセスが多すぎます。しばらく待ってください",
    }.get(status, "サーバー側の一時的な問題の可能性があります" if status >= 500 else "不明")


def result_line(ok: bool, text: str, status=None) -> str:
    mark = f"{OK_C}✔{RESET}" if ok else f"{ERR_C}✘{RESET}"
    tail = "" if ok else f"  {GRAY}({status}) {_status_hint(status)}{RESET}"
    return f"{mark} {text}{tail}"


def parse_room_id(raw) -> int | None:
    raw = str(raw or "").strip()
    if "/" in raw:
        raw = raw.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def parse_ids(args: list[str]) -> list[int]:
    ids: list[int] = []
    for token in args:
        for part in str(token).replace("、", ",").split(","):
            part = part.strip()
            if not part:
                continue
            if part.isdigit() and int(part) > 0:
                if int(part) not in ids:
                    ids.append(int(part))
            else:
                out(f"  {WARN_C}⚠{RESET}  '{part}' はユーザーIDとして不正です（スキップ）")
    return ids


def prompt_room_id() -> int | None:
    rid, title = last_room()
    hint = f"{GRAY}[Enterで前回の {rid}{'「' + trunc(title, 16) + '」' if title else ''} / q でやめる]{RESET}" \
        if rid else f"{GRAY}[Enterでやめる]{RESET}"
    while True:
        try:
            raw = ask(f"ルームID またはURL {hint}")
        except (KeyboardInterrupt, EOFError):
            return None
        if raw.lower() in ("q", "-"):
            return None
        if not raw:
            return rid
        room_id = parse_room_id(raw)
        if room_id:
            return room_id
        out(f"  {WARN_C}⚠{RESET}  '{raw}' はルームIDとして不正です。正の整数かルームのURLを入力してください。")


ROLE_ALIASES = {"s": "speaker", "speaker": "speaker", "スピーカー": "speaker",
                "l": "listener", "listener": "listener", "リスナー": "listener"}
CONNECTION_ALIASES = {"s": "sfu", "sfu": "sfu", "p": "p2p", "p2p": "p2p"}


def check_session() -> bool:
    status, _ = api("GET", "/auth/sessions")
    if status == 200:
        card("ログイン状態：有効", "トークンは正常に使えます。", COLOR_SUCCESS, [("ユーザーID", UID)])
        return True
    card("ログイン状態：無効の可能性", f"ログインし直して、{os.path.basename(CONFIG_PATH)} のトークンを更新してください。",
         COLOR_WARN, [("HTTPステータス", status), ("原因", _status_hint(status))])
    return False


def _extract_ids(data) -> set:
    if isinstance(data, list):
        ids = set()
        for item in data:
            if isinstance(item, (int, str)):
                ids.add(str(item))
            elif isinstance(item, dict) and "id" in item:
                ids.add(str(item["id"]))
        return ids
    if isinstance(data, dict):
        for key in ("ids", "notices", "notice_ids", "data", "items"):
            if key in data:
                return _extract_ids(data[key])
        lists = [v for v in data.values() if isinstance(v, list)]
        if len(lists) == 1:
            return _extract_ids(lists[0])
    return set()


def fetch_notice_ids():
    status, data = api("GET", "/notices", {"only_id": "true"})
    if status != 200:
        raise RuntimeError(f"HTTP {status}")
    return _extract_ids(data)


def _load_seen() -> set:
    try:
        with open(NOTICE_STATE_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()


def _save_seen(ids: set) -> None:
    with open(NOTICE_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(ids), f)


def show_notices() -> None:
    status, data = api("GET", "/notices", {"only_id": "true"})
    if status != 200:
        error_card("お知らせの取得", status, data)
        return
    ids = _extract_ids(data)
    nums = sorted(int(i) for i in ids if str(i).isdigit())
    if not nums:
        card("お知らせ", "お知らせはありませんでした。", COLOR_MUTED)
        return
    seen = _load_seen()
    fields = [("お知らせの件数", f"{len(nums)} 件"), ("最新のお知らせ番号", f"No.{nums[-1]}"),
              ("番号の範囲", f"No.{nums[0]} ～ No.{nums[-1]}")]
    if seen:
        fields.append(("前回の監視以降の新着", f"{len(ids - seen)} 件"))
    card("お知らせの概要", "運営からのお知らせ（告知・イベント情報など）の状況です。\n"
         "内容はアプリの「お知らせ」画面で確認できます。", COLOR_INFO, fields)


def _load_last_arrival() -> str:
    try:
        with open(ARRIVAL_STATE_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)
        return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def show_arrival() -> None:
    since = _load_last_arrival()
    status, data = api("GET", "/arrival", {"last_read_notice_at": since})
    if status != 200:
        error_card("未読・新着状況の取得", status, data)
        return
    data = _unwrap(data)
    title = f"未読・新着状況（{_jst_str(since)} 以降）"
    if isinstance(data, dict) and data:
        print_card(dict_to_card(data, title, COLOR_NOTICE))
    elif isinstance(data, list) and data:
        card(title, f"{len(data)} 件の新着があります。", COLOR_NOTICE, [("内容", _value_str(data)[:1000])])
    else:
        card(title, "新着はありません。", COLOR_MUTED)
    now = dt.datetime.now(dt.timezone.utc)
    with open(ARRIVAL_STATE_FILE, "w", encoding="utf-8") as f:
        f.write(now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z")


def watch(interval: int) -> None:
    interval = max(interval, MIN_INTERVAL)
    seen = _load_seen()
    first_run = not seen
    net_error_notified = False
    card("お知らせの監視を開始しました", "止めるときは Ctrl+C を押してください。", COLOR_MUTED,
         [("チェック間隔", f"{interval} 秒（約{max(interval // 60, 1)}分）")])
    while True:
        try:
            ids = fetch_notice_ids()
            if net_error_notified:
                card("通信が復旧しました", "監視を続けています。", COLOR_SUCCESS)
                net_error_notified = False
            new = ids - seen
            if first_run:
                card("監視の準備ができました", "現在のお知らせを記録しました。これ以降に届いたものだけを通知します。",
                     COLOR_MUTED, [("記録した件数", f"{len(ids)} 件")])
                first_run = False
            elif new:
                nums = sorted((int(i) for i in new if i.isdigit()), reverse=True)
                card("新しいお知らせが届きました", "アプリの「お知らせ」画面で内容を確認してください。", COLOR_NOTICE,
                     [("新着の件数", f"{len(new)} 件"), ("お知らせ番号", "、".join(f"No.{n}" for n in nums[:10]))])
            seen |= ids
            _save_seen(seen)
        except RuntimeError as e:
            if "401" in str(e) or "403" in str(e):
                card("ログインが切れました", f"ログインし直して {os.path.basename(CONFIG_PATH)} のトークンを更新し、"
                     "もう一度起動してください。\n監視は停止しました。", COLOR_ERROR)
                return
            card("お知らせの取得に失敗しました", "次回のチェックで再試行します。", COLOR_WARN, [("内容", str(e))])
        except NET_ERRORS as e:
            if not net_error_notified:
                card("通信エラーが発生しました", "復旧するまで自動で再試行します。", COLOR_WARN,
                     [("内容", str(getattr(e, "reason", e))[:200])])
                net_error_notified = True
        time.sleep(interval + random.randint(0, 15))


def run_watch(interval: int) -> None:
    try:
        watch(interval)
    except KeyboardInterrupt:
        card("お知らせの監視を終了しました", color=COLOR_MUTED)


def room_members(data) -> dict[int, dict] | None:
    if not isinstance(data, dict):
        return None
    sources = [data] + [v for k, v in data.items() if _norm(k) == "room" and isinstance(v, dict)]
    members: dict[int, dict] = {}
    found = False
    for key, role in (("speakers", "speaker"), ("listeners", "listener"),
                      ("members", ""), ("users", "")):
        for src in sources:
            for k, v in src.items():
                if _norm(k) != key or not isinstance(v, list):
                    continue
                found = True
                for x in v:
                    uid = (x.get("id") or x.get("user_id")) if isinstance(x, dict) else x
                    if not str(uid).isdigit():
                        continue
                    info = members.setdefault(int(uid), {"role": role, "name": ""})
                    if isinstance(x, dict):
                        info["name"] = info["name"] or _pick_title(x) or ""
                        if not info["role"] and (x.get("role") or x.get("roleType")):
                            info["role"] = str(x.get("role") or x.get("roleType"))
    return members if found else None


def room_owner_id(data) -> str:
    if not isinstance(data, dict):
        return ""
    owner = next((v for k, v in data.items() if _norm(k) in ("owner_user", "owner")
                  and isinstance(v, dict)), {})
    return str(owner.get("id") or data.get("owner_id") or data.get("ownerId") or "")


def show_room(room_id) -> None:
    room_id = parse_room_id(room_id)
    if not room_id:
        out("ルームIDは数字（またはルームのURL）で指定してください。")
        return
    status, data = api("GET", f"/rooms/{room_id}")
    if status != 200:
        error_card(f"ルーム {room_id} の取得", status, data)
        return
    data = _unwrap(data)
    if not isinstance(data, dict):
        card(f"ルーム {room_id}", str(data)[:1500])
        return
    name = _pick_title(data) or data.get("description") or f"ルーム {room_id}"
    c = dict_to_card(data, f"ルーム情報：{name}", COLOR_INFO)
    c["fields"].insert(0, ("URL", ROOM_URL.format(room_id)))
    print_card(c)

    members = room_members(data) or {}
    owner_id = room_owner_id(data)
    for key, v in data.items():
        if isinstance(v, list) and v and isinstance(v[0], dict):
            lines = []
            for i, u in enumerate(v[:30], 1):
                who = _pick_title(u) or "名前なし"
                uid = str(u.get("id") or u.get("user_id") or "")
                tags = []
                if uid and uid == owner_id:
                    tags.append("オーナー")
                role = members.get(int(uid), {}).get("role") if uid.isdigit() else ""
                if role:
                    tags.append(_value_str(role))
                elif u.get("status"):
                    tags.append(_value_str(u.get("status")))
                if uid == UID:
                    tags.append("自分")
                lines.append(f"{i:2}. {who}" + (f"（{'・'.join(tags)}）" if tags else "")
                             + (f"  {GRAY}ID {uid}{RESET}" if uid else ""))
            more = f"\nほか {len(v) - 30} 人" if len(v) > 30 else ""
            print_card({"title": f"{_label(key)}（{len(v)}）", "color": COLOR_INFO,
                        "text": "\n".join(lines) + more})


def show_users(user_ids: list, title_prefix: str = "ユーザー情報") -> None:
    ids = [str(u) for u in user_ids if str(u).isdigit()]
    if not ids:
        out("ユーザーIDを数字で指定してください。")
        return
    status, users = fetch_profiles(ids)
    if not _ok(status):
        error_card("ユーザー情報の取得", status, "")
        return
    if not users:
        card(title_prefix, "該当するユーザーが見つかりませんでした。", COLOR_MUTED, [("指定したID", "、".join(ids))])
        return
    for u in users:
        print_card(dict_to_card(u, f"{title_prefix}：{_pick_title(u) or 'ID ' + str(u.get('id', '?'))}"))


def dump_room(room_id: int, find_id: int | None = None) -> None:
    status, data = api("GET", f"/rooms/{room_id}")
    if status != 200:
        out(result_line(False, f"ルーム {room_id} の取得", status))
        return
    for line in json.dumps(data, ensure_ascii=False, indent=2)[:4000].splitlines():
        out(f"  {GRAY}{line}{RESET}")
    if find_id is None:
        return
    hits: list[str] = []

    def walk(node, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}")
        elif isinstance(node, list):
            for idx, v in enumerate(node):
                walk(v, f"{path}[{idx}]")
        elif str(node) == str(find_id):
            hits.append(path)

    walk(data, "room")
    out("")
    if hits:
        out(f"  🔎 {find_id} は以下に残っています:")
        for h in hits:
            out(f"     {h}")
    else:
        out(f"  🔎 {find_id} はこのルームデータ内に見つかりませんでした。")


def create_room(title: str | None = None, connection: str | None = None,
                skip_confirm: bool = False) -> int | None:
    st = load_state()
    if title is None:
        default = st.get("last_title", "")
        title = ask("ルームのタイトル" + (f" {GRAY}[Enterで「{trunc(default, 24)}」]{RESET}" if default else ""))
        title = title or default
    title = (title or "").strip()
    if not title:
        out("  中止しました（タイトルが空です）。")
        return None
    if connection is None:
        dflt = st.get("connection_type", "sfu")
        raw = ask(f"接続方式  s=SFU（サーバー経由・安定） / p=P2P（直接接続） {GRAY}[Enterで{dflt.upper()}]{RESET}")
        connection = CONNECTION_ALIASES.get(raw.lower(), dflt)
    connection = CONNECTION_ALIASES.get(connection.lower(), "sfu")

    card("この内容でルームを作成します", color=COLOR_INFO,
         fields=[("タイトル", title), ("接続方式", _value_str(connection)), ("公開設定", "公開")])
    if not skip_confirm and not confirm(""):
        out("  中止しました。")
        return None
    try:
        status, data = api_create_room(title, connection)
    except NET_ERRORS as e:
        card("ルーム作成の応答がありませんでした", "実は作成済みのことがあります。続けて作成せず、"
             "声とも側のルーム一覧を確認してください。", COLOR_WARN, [("内容", str(getattr(e, "reason", e))[:200])])
        return None
    room = _unwrap(data)
    if not _ok(status) or not isinstance(room, dict) or not str(room.get("id", "")).isdigit():
        error_card("ルームの作成", status, data)
        return None
    room_id = int(room["id"])
    remember_room(room_id, title, connection)
    log("開始", "ルーム作成: %d「%s」(%s)", room_id, title, connection.upper())
    card("ルームを作成しました 🎉", "アプリやブラウザでこのURLを開いて入室してください。", COLOR_SUCCESS,
         [("ルームID", room_id), ("URL", ROOM_URL.format(room_id)), ("タイトル", title),
          ("接続方式", _value_str(connection))])
    return room_id


def join_room(room_id) -> None:
    room_id = parse_room_id(room_id)
    if not room_id or not confirm(f"ルーム {room_id} に参加します。"):
        out("  中止しました。")
        return
    status, data = api_join(room_id)
    if _ok(status):
        remember_room(room_id)
        card("ルームに参加しました", color=COLOR_SUCCESS, fields=[("ルームID", room_id)])
    else:
        error_card("ルームへの参加", status, data)


def leave_room(room_id) -> None:
    room_id = parse_room_id(room_id)
    if not room_id or not confirm(f"ルーム {room_id} から退出します。"):
        out("  中止しました。")
        return
    status, data = api_leave(room_id)
    if _ok(status):
        card("ルームから退出しました", color=COLOR_SUCCESS, fields=[("ルームID", room_id)])
    else:
        error_card("ルームからの退出", status, data)


def kick_users(room_id, user_ids: list[str]) -> None:
    room_id = parse_room_id(room_id)
    ids = [u for u in parse_ids(user_ids) if str(u) != UID]
    if not room_id or not ids:
        out("ルームIDとユーザーID（自分以外）を数字で指定してください。")
        return
    if not confirm(f"ルーム {room_id} から {len(ids)} 人（{'、'.join(map(str, ids))}）をキックします。"):
        out("  中止しました。")
        return
    for uid in ids:
        status, _ = api_kick(room_id, uid)
        out(result_line(_ok(status), f"ユーザー {uid} をキック", status))


def change_role(room_id, user_id, role: str) -> None:
    room_id, ids = parse_room_id(room_id), parse_ids([str(user_id)])
    role = ROLE_ALIASES.get(role.strip().lower(), role.strip())
    if not room_id or not ids or role not in ("speaker", "listener"):
        out("ルームID・ユーザーID・役割（speaker / listener）を指定してください。")
        return
    if not confirm(f"ルーム {room_id} のユーザー {ids[0]} の役割を「{_value_str(role)}」に変更します。"):
        out("  中止しました。")
        return
    status, _ = api_change_role(room_id, ids[0], role)
    out(result_line(_ok(status), f"ユーザー {ids[0]} → {_value_str(role)}", status))


def say(room_id, text: str) -> None:
    room_id = parse_room_id(room_id)
    if not room_id or not text.strip():
        out("ルームIDとコメントを指定してください。")
        return
    status, _ = api_comment(room_id, text)
    out(result_line(_ok(status), "コメントを送信", status))


_history_lock = threading.Lock()


def record_history(room_id: int, event: str, user_id: int, name: str) -> None:
    with _history_lock:
        new = not os.path.exists(HISTORY_FILE)
        with open(HISTORY_FILE, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["日時", "ルームID", "イベント", "ユーザーID", "名前"])
            w.writerow([dt.datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S"), room_id, event, user_id, name])


def show_history(n: int = 20, room_id: int | None = None) -> None:
    try:
        with open(HISTORY_FILE, encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    except FileNotFoundError:
        out("まだ履歴がありません（ルームモードで監視すると記録されます）。")
        return
    if room_id:
        rows = [r for r in rows if r["ルームID"] == str(room_id)]
    if not rows:
        out("該当する履歴がありません。")
        return
    out(f"\n  {ACCENT}{BOLD}入退室の履歴{RESET}  {GRAY}新しい順に {min(n, len(rows))} 件 / 全 {len(rows)} 件{RESET}\n")
    for r in reversed(rows[-n:]):
        mark = pill("入室", *TAGS["入室"]) if r["イベント"] == "入室" else pill("退室", *TAGS["退室"])
        out(f"   {GRAY}{r['日時']}{RESET}  {mark}  {r['名前'] or '名前不明'}"
            f" {GRAY}ID {r['ユーザーID']} · ルーム {r['ルームID']}{RESET}")

    counts: dict[str, list] = {}
    for r in rows:
        if r["イベント"] == "入室":
            c = counts.setdefault(r["ユーザーID"], [0, r["名前"]])
            c[0] += 1
            c[1] = r["名前"] or c[1]
    if counts:
        out(f"\n  {ACCENT}{BOLD}よく来る人 TOP10{RESET}\n")
        top = sorted(counts.items(), key=lambda kv: kv[1][0], reverse=True)[:10]
        most = top[0][1][0]
        for i, (uid, (cnt, name)) in enumerate(top, 1):
            bar = "█" * max(1, round(cnt / most * 14))
            out(f"   {GRAY}{i:2}{RESET}  {pad(trunc(name or '名前不明', 18), 18)} {SUB}{pad(bar, 14)}{RESET}"
                f" {cnt:3} 回  {GRAY}ID {uid}{RESET}")


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def build_welcome_message(user: dict, template: str | None = None) -> str:
    def num(key):
        return user.get(key) if user.get(key) is not None else 0
    values = _SafeDict(
        id=user.get("id", ""),
        name=str(user.get("name") or user.get("nickname") or user.get("username")
                 or user.get("id", "???")).strip(),
        age=f"{user['age']}歳" if user.get("age") is not None else "不明",
        comment=(user.get("comment") or "").strip() or "なし",
        liked=num("likedCount"),
        login=(user.get("loginStatusWithUnit") or "").strip() or "不明",
        warning=num("warningCount"),
        penalty="あり 🚫" if user.get("isInPenaltyPeriod") else "なし",
    )
    try:
        return (template or DEFAULT_WELCOME).format_map(values)
    except (ValueError, IndexError):
        return DEFAULT_WELCOME.format_map(values)


_ANSI_SPLIT = re.compile(f"({ANSI_RE.pattern})")
_LOG_HEAD = re.compile(r"^ \d\d:\d\d:\d\d  ")


def wrap_ansi(line: str, w: int) -> list[str]:
    if w <= 0:
        return [""]
    plain = ANSI_RE.sub("", line)
    if width(plain) <= w:
        return [line]
    indent = 20 if _LOG_HEAD.match(plain) else len(plain) - len(plain.lstrip(" ")) + 2
    indent = min(indent, w // 2)
    rows, cur, used, sgr = [], "", 0, []
    for tok in _ANSI_SPLIT.split(line):
        if not tok:
            continue
        if ANSI_RE.fullmatch(tok):
            cur += tok
            if tok.endswith("m"):
                sgr = [] if tok in (f"{ESC}[0m", f"{ESC}[m") else sgr + [tok]
            continue
        for ch in tok:
            cw = width(ch)
            if used + cw > w and used > indent:
                rows.append(cur + RESET)
                cur, used = " " * indent + "".join(sgr), indent
            cur += ch
            used += cw
    rows.append(cur)
    return rows


class RoomScreen:

    HEADER_H = 3
    FOOTER_H = 2
    SPLIT_MIN_COLS = 90
    LEFT_RATIO = 0.5
    TITLES = {"cmd": "📝 コマンド", "mon": "👀 監視", "all": "ログ"}

    def __init__(self, bot: "RoomBot"):
        self.bot = bot
        self.lock = threading.RLock()
        self.logs = {k: collections.deque(maxlen=1500) for k in ("cmd", "mon", "all")}
        self.panes: dict[str, tuple[int, int]] = {}
        self.sep_col = 0
        self.active = False
        self.size = (0, 0)
        self.top = self.bottom = 0
        self.header_sig = None
        self.closed = threading.Event()

    @staticmethod
    def supported() -> bool:
        if not (USE_COLOR and sys.stdin.isatty() and sys.stdout.isatty()):
            return False
        cols, rows = term_size()
        return cols >= 40 and rows >= 12

    def _w(self, s: str) -> None:
        sys.__stdout__.write(s)

    def _flush(self) -> None:
        sys.__stdout__.flush()


    def start(self) -> None:
        global _SCREEN
        with self.lock:
            self._w(f"{ESC}[?1049h")
            self.active = True
            _SCREEN = self
            self.relayout()
        threading.Thread(target=self._ticker, daemon=True).start()

    def close(self) -> None:
        global _SCREEN
        self.closed.set()
        with self.lock:
            if not self.active:
                return
            self.active = False
            _SCREEN = None
            self._w(f"{RESET}{ESC}[?7h{ESC}[r{ESC}[?1049l")
            self._flush()


    def relayout(self) -> None:
        with self.lock:
            cols, rows = term_size()
            self.size = (cols, rows)
            self.top = self.HEADER_H + 1
            self.bottom = max(rows - self.FOOTER_H, self.top + 1)
            if cols >= self.SPLIT_MIN_COLS:
                lw = int(cols * self.LEFT_RATIO)
                self.sep_col = lw + 1
                self.panes = {"cmd": (1, lw), "mon": (lw + 2, cols - lw - 2)}
            else:
                self.sep_col = 0
                self.panes = {"all": (1, cols - 1)}
            self._w(f"{RESET}{ESC}[2J{ESC}[{self.top};{self.bottom}r")
            for key in self.panes:
                self._w(self._render_pane(key))
            self.header_sig = None
            self._draw_header()
            self._draw_footer()
            self._w(f"{ESC}[{rows};1H{ESC}[2K")
            self._flush()

    def _pane_of_caller(self) -> str:
        mon = self.bot.mon_thread
        return "mon" if mon is not None and threading.current_thread() is mon else "cmd"

    def emit(self, text: str, pane: str | None = None) -> None:
        with self.lock:
            pane = pane or self._pane_of_caller()
            for line in text.split("\n"):
                self.logs[pane].append(line)
                self.logs["all"].append(line)
            key = pane if pane in self.panes else "all"
            if key in self.panes:
                self._w(f"{ESC}7" + self._render_pane(key) + f"{ESC}8")
                self._flush()

    def clear(self, which: str = "cmd") -> None:
        with self.lock:
            for k in (("cmd", "mon", "all") if which == "all" else (which,)):
                self.logs[k].clear()
            if which != "all":
                self.logs["all"] = collections.deque(
                    [ln for k in ("cmd", "mon") for ln in self.logs[k]], maxlen=1500)
            self.relayout()

    def _visible(self, key: str, w: int, h: int) -> list[str]:
        rows: list[str] = []
        for line in reversed(self.logs[key]):
            rows[:0] = wrap_ansi(line, w)
            if len(rows) >= h:
                break
        if not rows and key == "mon":
            rows = [f"  {GRAY}入室・退室・歓迎・昇格がここに表示されます{RESET}"]
            if self.bot.mon_state in ("off", "stopped"):
                rows.append(f"  {GRAY}監視していません（{RESET}{ACCENT}mon{RESET}{GRAY} で開始）{RESET}")
        return rows[-h:]

    def _render_pane(self, key: str) -> str:
        col, w = self.panes[key]
        h = self.bottom - self.top + 1
        rows = self._visible(key, w, h)
        blank = h - len(rows)
        buf = [f"{ESC}[?7l"]
        for i in range(h):
            r = self.top + i
            text = rows[i - blank] if i >= blank else ""
            buf.append(f"{ESC}[{r};{col}H{RESET}{pad(text + RESET, w)}{RESET}")
            if self.sep_col and key == "cmd":
                buf.append(f"{ESC}[{r};{self.sep_col}H{GRAY}│{RESET}")
        buf.append(f"{ESC}[?7h")
        return "".join(buf)

    def _titles(self) -> str:
        cols = self.size[0]

        def seg(key: str, w: int) -> str:
            label = self.TITLES[key]
            fill = max(w - width(label) - 3, 0)
            return f"{GRAY}─ {RESET}{SUB}{BOLD}{label}{RESET}{GRAY} {'─' * fill}{RESET}"
        if "all" in self.panes:
            return seg("all", cols)
        lw = self.panes["cmd"][1]
        return seg("cmd", lw) + f"{GRAY}┬{RESET}" + seg("mon", cols - lw - 1)

    def _draw_header(self) -> None:
        cols = self.size[0]
        left, right, row2 = self.bot.header()
        sig = (cols, tuple(left), tuple(right), tuple(row2))
        if sig == self.header_sig:
            return
        self.header_sig = sig
        lw, rw = sum(width(t) for t, _ in left), sum(width(t) for t, _ in right)
        if lw + rw <= cols:
            row1 = left + [(" " * (cols - lw - rw), "")] + right
        else:
            row1 = left
        self._w(f"{ESC}7{ESC}[?7l{ESC}[1;1H" + render_segs(row1, cols, BAND)
                + f"{ESC}[2;1H" + render_segs(row2, cols)
                + f"{ESC}[3;1H{self._titles()}{ESC}[?7h{ESC}8")
        if "mon" in self.panes and not self.logs["mon"]:
            self._w(f"{ESC}7" + self._render_pane("mon") + f"{ESC}8")

    def _draw_footer(self) -> None:
        cols, rows = self.size
        segs: list[tuple[str, str]] = [(" ", "")]
        for key, desc in self.bot.hints():
            segs += [(key, f"{ACCENT}{BOLD}"), (f" {desc}   ", GRAY)]
        self._w(f"{ESC}7{ESC}[?7l{ESC}[{rows - 1};1H" + render_segs(segs, cols, BAND2) + f"{ESC}[?7h{ESC}8")

    def _ticker(self) -> None:
        while not self.closed.wait(0.5):
            with self.lock:
                if not self.active:
                    return
                if term_size() != self.size:
                    self.relayout()
                else:
                    self._draw_header()
                    self._flush()


    def input(self, prompt: str = "❯ ") -> str:
        with self.lock:
            rows = self.size[1]
            self._w(f"{ESC}[{rows};1H{ESC}[2K{ACCENT}{BOLD}")
            self._flush()
        line = ""
        try:
            line = input(prompt)
        finally:
            with self.lock:
                self._w(RESET)
                if self.active:
                    if width(prompt) + width(line) >= self.size[0] - 1:
                        self.relayout()
                    else:
                        self.header_sig = None
                        self._draw_header()
                        self._draw_footer()
                        self._w(f"{ESC}[{rows};1H{ESC}[2K")
                    self._flush()
        return line


HELP = [
    ("参加者の操作", [
        ("s <対象…>", "スピーカーに変更"),
        ("l <対象…>", "リスナーに変更"),
        ("k <対象…>", "キック（確認つき）"),
        ("u <対象…>", "ユーザー情報を表示"),
    ]),
    ("ルーム", [
        ("c <本文>", "コメントを送信"),
        ("w", "参加者を番号つきで一覧表示"),
        ("i", "ルーム情報をカード表示"),
        ("open", "ルームをブラウザで開く"),
        ("d [ID]", "ルームの生データ / ID探索"),
    ]),
    ("自動化", [
        ("auto on|off", "スピーカー自動昇格の切り替え"),
        ("welcome on|off", "歓迎コメントの切り替え"),
        ("mon", "入室監視を開始 / 再開"),
        ("block [対象…]", "要注意リストに追加（なしで一覧）"),
        ("unblock <対象…>", "要注意リストから外す"),
    ]),
    ("その他", [
        ("stats", "この起動中の集計"),
        ("cls [mon|all]", "コマンド欄を消去（mon=監視欄 all=両方）"),
        ("h", "このヘルプ"),
        ("q", "終了（Ctrl+C / Ctrl+D でも可）"),
    ]),
]


class RoomBot:
    def __init__(self, room_id: int, monitoring: bool = True):
        self.room_id = room_id
        self.opt = CFG["bot"]
        self.title = last_room()[1] if last_room()[0] == room_id else ""
        self.members: dict[int, dict] = {}
        self.names: dict[int, str] = {}
        self.picks: list[int] = []
        self.welcomed: dict[int, float] = {}
        self.visitors: set[int] = set()
        self.stats = {"入室": 0, "退室": 0, "歓迎コメント": 0, "自動昇格": 0, "自動キック": 0}
        self.started = time.time()
        self.quit = threading.Event()
        self.want_monitor = monitoring
        self.mon_thread: threading.Thread | None = None
        self.mon_state = "off"
        self.mon_reason = ""
        self.screen: RoomScreen | None = None


    def blocklist(self) -> set[int]:
        return {int(x) for x in self.opt["blocklist"] if str(x).isdigit()}

    def header(self):
        title = f"「{self.title}」" if self.title else ""
        left = [(" ◆ KOETOMO ", f"{ACCENT}{BOLD}"), (f" ROOM {self.room_id} ", f"{WHITE}{BOLD}"),
                (title, GRAY)]
        state = {"running": ("● 監視中 ", OK_C), "starting": ("◌ 起動中 ", WARN_C),
                 "stopped": (f"■ 監視停止（{self.mon_reason}）", ERR_C),
                 "off": ("○ 監視なし ", GRAY)}[self.mon_state]
        right = [state]
        sp = sum(1 for i in self.members.values() if i["role"] == "speaker")
        ls = sum(1 for i in self.members.values() if i["role"] == "listener")
        mins = int(time.time() - self.started) // 60

        def onoff(flag):
            return ("ON", f"{OK_C}{BOLD}") if flag else ("OFF", GRAY)
        row2 = [(" 参加 ", GRAY), (f"{len(self.members)}人", f"{WHITE}{BOLD}"),
                (f"（スピーカー {sp} · リスナー {ls}）", GRAY),
                ("  │ 歓迎 ", GRAY), onoff(self.opt["welcome_comment"]),
                ("  自動昇格 ", GRAY), onoff(self.opt["auto_speaker"]),
                ("  要注意 ", GRAY), (str(len(self.blocklist())), WARN_C if self.blocklist() else GRAY),
                ("  │ 入室 ", GRAY), (str(self.stats["入室"]), ""),
                ("  退室 ", GRAY), (str(self.stats["退室"]), ""),
                ("  │ 経過 ", GRAY), (f"{mins // 60}:{mins % 60:02d}", "")]
        return left, right, row2

    def hints(self):
        items = [("s/l", "役割"), ("k", "キック"), ("c", "コメント"), ("w", "参加者"), ("i", "情報")]
        if self.mon_state in ("off", "stopped"):
            items.append(("mon", "監視開始"))
        items += [("h", "ヘルプ"), ("q", "終了")]
        return items

    def print_help(self) -> None:
        out("")
        out(f"  {ACCENT}{BOLD}コマンド一覧{RESET}  {GRAY}<対象> は ユーザーID / #番号（w の一覧の番号）/ @名前の一部 で指定できます{RESET}")
        for group, cmds in HELP:
            out(f"  {SUB}{group}{RESET}")
            for cmd, desc in cmds:
                out(f"     {WHITE}{pad(cmd, 18)}{RESET}{GRAY}{desc}{RESET}")
        out(f"  {GRAY}例: s #2 #5   /   k @荒らし   /   c こんばんは！{RESET}")


    def _poll_interval(self, errors: int) -> float:
        lo = max(float(self.opt["poll_min"]), MIN_POLL)
        hi = max(float(self.opt["poll_max"]), lo)
        interval = random.uniform(lo, hi)
        if errors:
            extra = min(ERROR_BACKOFF_BASE * (2 ** (errors - 1)), ERROR_BACKOFF_MAX)
            log("待機", "連続エラー%d回 → 追加で %.0f秒待機", errors, extra)
            interval += extra
        return interval

    def _fetch_members(self) -> tuple[int, dict[int, dict] | None]:
        try:
            status, data = api("GET", f"/rooms/{self.room_id}")
        except NET_ERRORS as e:
            log("失敗", "ルーム情報取得 通信エラー: %s", e, level=logging.ERROR)
            return 0, None
        if status != 200:
            log("失敗", "ルーム情報取得失敗 (%d) %s", status, _status_hint(status), level=logging.ERROR)
            return status, None
        data = _unwrap(data)
        if isinstance(data, dict) and not self.title and data.get("description"):
            self.title = str(data["description"])
        members = room_members(data)
        if members is None:
            log("注意", "参加者を読み取れませんでした (keys=%s)",
                list(data.keys()) if isinstance(data, dict) else type(data).__name__, level=logging.WARNING)
            return status, None
        for uid, info in members.items():
            if info["name"]:
                self.names[uid] = info["name"]
        return status, members

    def start_monitor(self) -> None:
        if self.mon_thread and self.mon_thread.is_alive():
            out(f"  {GRAY}入室監視はすでに動いています。{RESET}")
            return
        self.mon_state, self.mon_reason = "starting", ""
        self.mon_thread = threading.Thread(target=self._monitor_safe, daemon=True)
        self.mon_thread.start()

    def _monitor_safe(self) -> None:
        try:
            self._monitor()
        except Exception:
            logger.exception("監視スレッドが異常終了しました")
            self.mon_state, self.mon_reason = "stopped", "内部エラー"

    def _monitor(self) -> None:
        o = self.opt
        log("開始", "入室監視を開始  間隔 %.0f〜%.0f秒 · 歓迎 %s · 自動昇格 %s · 要注意 %d人（自動キック%s）",
            max(float(o["poll_min"]), MIN_POLL), max(float(o["poll_max"]), float(o["poll_min"]), MIN_POLL),
            "オン" if o["welcome_comment"] else "オフ", "オン" if o["auto_speaker"] else "オフ",
            len(self.blocklist()), "オン" if o["auto_kick_blocklist"] else "オフ")
        _, initial = self._fetch_members()
        self.members = initial or {}
        ready = initial is not None
        if ready:
            log("情報", "初期メンバー %d人: %s", len(self.members),
                "、".join(self.names.get(u, str(u)) for u in sorted(self.members)) or "なし")
        else:
            log("注意", "初期メンバーを取得できませんでした。次回取得分を基準にします。", level=logging.WARNING)
        self.mon_state = "running"
        errors = empty_streak = 0

        while not self.quit.wait(self._poll_interval(errors)):
            status, latest = self._fetch_members()
            if status in (401, 403):
                log("失敗", "ログインが切れました。%s のトークンを更新して mon で再開してください。",
                    os.path.basename(CONFIG_PATH), level=logging.ERROR)
                self.mon_state, self.mon_reason = "stopped", "ログイン切れ"
                return
            if status == 404:
                log("注意", "ルームが見つかりません（終了した可能性）。監視を停止しました。", level=logging.WARNING)
                self.mon_state, self.mon_reason = "stopped", "ルーム終了"
                return
            if latest is None:
                errors += 1
                continue
            errors = 0
            if not ready:
                self.members, ready = latest, True
                log("情報", "基準メンバー: %d人", len(latest))
                continue
            if not latest and self.members and empty_streak < 1:
                empty_streak += 1
                continue
            empty_streak = 0

            prev, self.members = self.members, latest
            for uid in sorted(prev.keys() - latest.keys()):
                self.on_leave(uid)
            for i, uid in enumerate(sorted(latest.keys() - prev.keys())):
                if self.quit.is_set():
                    break
                if i:
                    self.quit.wait(NEWCOMER_INTERVAL)
                self.on_join(uid, latest[uid])
        self.mon_state = "off"

    def on_join(self, uid: int, info: dict) -> None:
        if str(uid) == UID:
            return
        self.stats["入室"] += 1
        self.visitors.add(uid)
        profile = fetch_profile(uid)
        name = (profile and (profile.get("name") or _pick_title(profile))) or info.get("name") or str(uid)
        self.names[uid] = name
        record_history(self.room_id, "入室", uid, name)
        if profile:
            warn = profile.get("warningCount") or 0
            age = profile.get("age")
            detail = (f"{age}歳" if age is not None else "年齢不明") + f" · いいね {profile.get('likedCount') or 0}" \
                + f" · 警告 {warn}" + (" · ペナルティ中" if profile.get("isInPenaltyPeriod") else "")
            log("入室", "%s%s%s  %sID %d · %s%s", BOLD, name, RESET, GRAY, uid, detail, RESET)
        else:
            log("入室", "%s%s%s  %sID %d（プロフィール取得失敗）%s", BOLD, name, RESET, GRAY, uid, RESET)

        if uid in self.blocklist():
            log("注意", "要注意リストのユーザーです: %s (ID: %d)", name, uid, level=logging.WARNING)
            if self.opt["auto_kick_blocklist"]:
                status, _ = api_kick(self.room_id, uid)
                ok = _ok(status)
                self.stats["自動キック"] += ok
                log("キック", "自動キック: %s", "成功" if ok else f"失敗 ({status})",
                    level=logging.INFO if ok else logging.ERROR)
        else:
            self._welcome(uid, profile)
            self._auto_speaker(uid, info, profile)

    def _welcome(self, uid: int, profile: dict | None) -> None:
        if not self.opt["welcome_comment"]:
            return
        last = self.welcomed.get(uid)
        if last and time.time() - last < float(self.opt["welcome_cooldown_min"]) * 60:
            log("歓迎", "%s再入室のため歓迎コメントは省略%s", GRAY, RESET)
            return
        message = (build_welcome_message(profile, self.opt["welcome_template"]) if profile
                   else f"🎉 {self.names.get(uid, uid)}さんが入室しました！")
        self.quit.wait(COMMENT_DELAY)
        try:
            status, _ = api_comment(self.room_id, message)
        except NET_ERRORS as e:
            log("失敗", "歓迎コメント 通信エラー: %s", e, level=logging.ERROR)
            return
        if _ok(status):
            self.welcomed[uid] = time.time()
            self.stats["歓迎コメント"] += 1
            log("歓迎", "歓迎コメントを送信しました")
        else:
            log("失敗", "歓迎コメント失敗 (%s) %s", status, _status_hint(status), level=logging.ERROR)

    def _speaker_block_reason(self, info: dict, profile: dict | None) -> str:
        if info.get("role") == "speaker":
            return "すでにスピーカー"
        if profile is None:
            return "プロフィールを確認できない" if self.opt["speaker_skip_penalty"] else ""
        if self.opt["speaker_skip_penalty"] and profile.get("isInPenaltyPeriod"):
            return "ペナルティ期間中"
        limit = int(self.opt["speaker_max_warnings"])
        warnings = profile.get("warningCount") or 0
        if limit >= 0 and isinstance(warnings, int) and warnings > limit:
            return f"警告{warnings}回（上限{limit}回）"
        return ""

    def _auto_speaker(self, uid: int, info: dict, profile: dict | None) -> None:
        if not self.opt["auto_speaker"]:
            return
        reason = self._speaker_block_reason(info, profile)
        if reason:
            log("昇格", "%sスピーカー昇格を見送り: %s%s", GRAY, reason, RESET)
            return
        try:
            status, _ = api_change_role(self.room_id, uid, "speaker")
        except NET_ERRORS as e:
            log("失敗", "スピーカー昇格 通信エラー: %s", e, level=logging.ERROR)
            return
        if _ok(status):
            self.stats["自動昇格"] += 1
            if uid in self.members:
                self.members[uid]["role"] = "speaker"
            log("昇格", "🎤 スピーカーに昇格しました")
        else:
            log("失敗", "スピーカー昇格失敗 (%s) %s", status, _status_hint(status), level=logging.ERROR)

    def on_leave(self, uid: int) -> None:
        if str(uid) == UID:
            return
        self.stats["退室"] += 1
        name = self.names.get(uid, "")
        record_history(self.room_id, "退室", uid, name)
        log("退室", "%s  %sID %d%s", name or "名前不明", GRAY, uid, RESET)


    def resolve(self, args: list[str]) -> list[int]:
        ids: list[int] = []

        def add(u):
            if u not in ids:
                ids.append(u)
        for tok in " ".join(args).replace("、", " ").replace(",", " ").split():
            if tok.startswith("#") and tok[1:].isdigit():
                n = int(tok[1:])
                if 1 <= n <= len(self.picks):
                    add(self.picks[n - 1])
                else:
                    out(f"  {WARN_C}⚠{RESET}  {tok} はありません（w で一覧を表示してから番号を指定してください）")
            elif tok.startswith("@") and len(tok) > 1:
                key = tok[1:].lower()
                pool = self.members.keys() | set(self.picks)
                hits = [u for u in pool if key in self.names.get(u, "").lower()]
                if len(hits) == 1:
                    add(hits[0])
                elif not hits:
                    out(f"  {WARN_C}⚠{RESET}  「{tok[1:]}」に一致する参加者がいません")
                else:
                    out(f"  {WARN_C}⚠{RESET}  「{tok[1:]}」に {len(hits)} 人が一致: "
                        + "、".join(f"{self.names.get(u, '')}({u})" for u in hits[:8]))
            else:
                for u in parse_ids([tok]):
                    add(u)
        return ids

    def who(self, uid: int) -> str:
        return f"{self.names.get(uid) or '名前不明'}({uid})"

    def console(self) -> None:
        self.print_help()
        while not self.quit.is_set():
            try:
                line = self.screen.input() if self.screen else input(f"  {ACCENT}room {self.room_id}{RESET} › ")
            except (KeyboardInterrupt, EOFError):
                break
            line = line.strip()
            if not line:
                continue
            out(f" {GRAY}❯ {line}{RESET}")
            cmd, _, rest = line.partition(" ")
            try:
                if self.handle(cmd.lower(), rest.strip()) is False:
                    break
            except NET_ERRORS as e:
                out(result_line(False, f"通信エラー: {e}"))
            except KeyboardInterrupt:
                out(f"  {GRAY}中断しました。{RESET}")
        self.quit.set()

    def _toggle(self, key: str, label: str, arg: str) -> None:
        if arg in ("on", "off"):
            self.opt[key] = arg == "on"
            log("操作", "%s を %s にしました", label, "オン" if self.opt[key] else "オフ")
        else:
            out(f"  {label}: {'オン' if self.opt[key] else 'オフ'}  {GRAY}（on / off で切り替え）{RESET}")

    def handle(self, cmd: str, rest: str):
        args = rest.split()
        rid = self.room_id
        if cmd in ("q", "quit", "exit"):
            return False
        if cmd in ("h", "help", "?"):
            self.print_help()
        elif cmd in ROLE_ALIASES:
            role = ROLE_ALIASES[cmd]
            ids = self.resolve(args)
            if not ids:
                out(f"  {WARN_C}⚠{RESET}  対象を指定してください。例: {cmd} 1234567 / {cmd} #2 / {cmd} @名前")
            for uid in ids:
                status, _ = api_change_role(rid, uid, role)
                if _ok(status) and uid in self.members:
                    self.members[uid]["role"] = role
                log("操作" if _ok(status) else "失敗", result_line(_ok(status), f"{self.who(uid)} → {_value_str(role)}",
                                                                  status))
        elif cmd in ("k", "kick"):
            ids = [u for u in self.resolve(args) if str(u) != UID]
            if not ids:
                out(f"  {WARN_C}⚠{RESET}  キックする対象（自分以外）を指定してください。")
            elif confirm(f"{'、'.join(self.who(u) for u in ids)} をキックします。"):
                for uid in ids:
                    status, _ = api_kick(rid, uid)
                    log("キック" if _ok(status) else "失敗", result_line(_ok(status), f"{self.who(uid)} をキック", status))
            else:
                out("  中止しました。")
        elif cmd in ("c", "say", "comment"):
            if not rest:
                out(f"  {WARN_C}⚠{RESET}  本文を入力してください。例: c こんにちは")
            else:
                status, _ = api_comment(rid, rest)
                log("操作" if _ok(status) else "失敗", result_line(_ok(status), f"コメント送信: {trunc(rest, 40)}", status))
        elif cmd in ("w", "who"):
            self.show_members()
        elif cmd in ("i", "info"):
            show_room(rid)
        elif cmd in ("u", "user", "users"):
            ids = self.resolve(args)
            if ids:
                show_users([str(u) for u in ids])
            else:
                out(f"  {WARN_C}⚠{RESET}  対象を指定してください。")
        elif cmd in ("d", "dump"):
            ids = self.resolve(args)
            dump_room(rid, ids[0] if ids else None)
        elif cmd == "open":
            webbrowser.open(ROOM_URL.format(rid))
            out(f"  🌐 {ROOM_URL.format(rid)} を開きました")
        elif cmd in ("mon", "monitor", "restart"):
            self.start_monitor()
        elif cmd == "auto":
            self._toggle("auto_speaker", "スピーカー自動昇格", rest.lower())
        elif cmd == "welcome":
            self._toggle("welcome_comment", "歓迎コメント", rest.lower())
        elif cmd in ("block", "unblock"):
            current = sorted(self.blocklist())
            ids = self.resolve(args)
            if cmd == "block":
                current += [u for u in ids if u not in current]
            else:
                current = [u for u in current if u not in ids]
            if ids:
                self.opt["blocklist"] = current
                save_bot_config()
            out(f"  要注意リスト（{len(current)} 人）: " + ("、".join(self.who(u) for u in current) or "なし"))
        elif cmd == "stats":
            for line in self.stats_lines():
                out(line)
        elif cmd in ("cls", "clear"):
            if self.screen:
                which = rest.lower()
                self.screen.clear(which if which in ("mon", "all") else "cmd")
        else:
            out(f"  {WARN_C}⚠{RESET}  不明なコマンド: '{cmd}'  {GRAY}（h でヘルプ）{RESET}")

    def show_members(self) -> None:
        _, members = self._fetch_members()
        if members is None:
            out(result_line(False, "参加者を取得できませんでした"))
            return
        self.members = members if self.mon_state != "running" else self.members
        order = {"speaker": 0, "listener": 1}
        rows = sorted(members.items(), key=lambda kv: (order.get(kv[1]["role"], 2), kv[0]))
        self.picks = [uid for uid, _ in rows]
        block = self.blocklist()
        out("")
        out(f"  {ACCENT}{BOLD}参加者 {len(members)} 人{RESET}  {GRAY}#番号 で操作できます（例: s #3）{RESET}")
        for i, (uid, info) in enumerate(rows, 1):
            role = info["role"]
            label = pad(_value_str(role) if role else "不明", 10)
            badge = pill(label, 141) if role == "speaker" else pill(label, 240, 255) if role == "listener" \
                else pill(label, 238, 252)
            tags = []
            if str(uid) == UID:
                tags.append(f"{SUB}自分{RESET}")
            if uid in block:
                tags.append(f"{WARN_C}⚠ 要注意{RESET}")
            name = pad(trunc(self.names.get(uid) or "名前不明", 22), 22)
            out(f"   {GRAY}#{i:<3}{RESET}{badge} {name} {GRAY}ID {uid}{RESET}  {' '.join(tags)}")

    def stats_lines(self) -> list[str]:
        mins = int(time.time() - self.started) // 60
        lines = [f"  {ACCENT}{BOLD}集計{RESET}  {GRAY}{mins // 60}時間{mins % 60}分 · ルーム {self.room_id}{RESET}"]
        for k, v in list(self.stats.items()) + [("来訪者（重複なし）", len(self.visitors)),
                                                ("現在の参加者", len(self.members))]:
            lines.append(f"   {GRAY}{pad(k, 20)}{RESET}{BOLD}{v}{RESET}")
        return lines


def run_room_mode(room_id, monitoring: bool = True, console: bool = True) -> None:
    room_id = parse_room_id(room_id)
    if not room_id:
        out("ルームIDは数字（またはルームのURL）で指定してください。")
        return
    setup_logging()
    remember_room(room_id)
    console = console and sys.stdin.isatty()
    bot = RoomBot(room_id, monitoring)
    if console and RoomScreen.supported():
        bot.screen = RoomScreen(bot)
        bot.screen.start()
    log("開始", "ルームモード起動  ROOM %d  %s", room_id, ROOM_URL.format(room_id))
    if monitoring:
        bot.start_monitor()
    try:
        if console:
            bot.console()
        else:
            while bot.mon_thread and bot.mon_thread.is_alive():
                bot.mon_thread.join(1)
    except KeyboardInterrupt:
        pass
    finally:
        bot.quit.set()
        if bot.screen:
            bot.screen.close()
        log("終了", "ルームモードを終了しました  ROOM %d", room_id)
        if bot.stats["入室"] or monitoring:
            out("")
            for line in bot.stats_lines():
                out(line)


def _menu_create() -> None:
    room_id = create_room()
    if room_id and confirm("このままルームモード（入室監視＋操作）を開始します。"):
        run_room_mode(room_id)


def _menu_resume() -> None:
    rid, title = last_room()
    if not rid:
        out("  前回のルームの記録がありません。p でルームを作るか、h でルームIDを指定してください。")
        return
    out(f"  前回のルーム {BOLD}{rid}{RESET} {GRAY}{title}{RESET} で再開します。")
    run_room_mode(rid)


def _menu_watch() -> None:
    raw = ask(f"チェック間隔（秒、最短{MIN_INTERVAL}）{GRAY}[Enterで300]{RESET}")
    run_watch(int(raw) if raw.isdigit() else 300)


def _menu_history() -> None:
    raw = ask(f"ルームIDで絞り込み {GRAY}[Enterで全部]{RESET}")
    show_history(30, parse_room_id(raw) if raw else None)


def _with_room(fn):
    def run():
        room_id = prompt_room_id()
        if room_id:
            fn(room_id)
    return run


def _split_ids(text: str) -> list[str]:
    return text.replace(",", " ").replace("、", " ").split()


MENU_GROUPS = [
    ("ルーム運営", [
        ("p", "✨", "ルームを作成して監視開始", _menu_create),
        ("h", "🤖", "ルームモード（監視＋操作）", _with_room(run_room_mode)),
        ("r", "⏪", "前回のルームで再開", _menu_resume),
        ("i", "🎮", "操作のみ（監視なし）", _with_room(lambda r: run_room_mode(r, monitoring=False))),
    ]),
    ("ルーム操作", [
        ("k", "🚪", "ルームに参加", _with_room(join_room)),
        ("n", "👋", "ルームから退出", _with_room(leave_room)),
        ("l", "🥾", "ユーザーをキック", _with_room(lambda r: kick_users(r, _split_ids(ask("キックするユーザーID（複数可）"))))),
        ("m", "🎤", "役割を変更", _with_room(lambda r: change_role(
            r, ask("対象ユーザーID"), ask(f"新しい役割 {GRAY}(s=スピーカー / l=リスナー){RESET}")))),
        ("o", "💬", "コメントを送信", _with_room(lambda r: say(r, ask("コメント")))),
    ]),
    ("情報", [
        ("a", "🔑", "ログイン状態を確認", check_session),
        ("b", "📢", "お知らせの概要", show_notices),
        ("c", "📬", "未読・新着状況", show_arrival),
        ("d", "🏠", "ルーム情報", _with_room(show_room)),
        ("e", "👥", "ユーザー情報", lambda: show_users(_split_ids(ask("ユーザーID（複数可）")))),
        ("f", "🙋", "自分のプロフィール", lambda: show_users([UID], "自分のプロフィール")),
    ]),
    ("記録・通知", [
        ("g", "⏰", "お知らせを定期チェック", _menu_watch),
        ("j", "📜", "入退室の履歴・常連", _menu_history),
    ]),
]

_LOGO_K = ["██╗  ██╗", "██║ ██╔╝", "█████╔╝ ", "██╔═██╗ ", "██║  ██╗", "╚═╝  ╚═╝"]
_LOGO_O = [" ██████╗ ", "██╔═══██╗", "██║   ██║", "██║   ██║", "╚██████╔╝", " ╚═════╝ "]
_LOGO_E = ["███████╗", "██╔════╝", "█████╗  ", "██╔══╝  ", "███████╗", "╚══════╝"]
_LOGO_T = ["████████╗", "╚══██╔══╝", "   ██║   ", "   ██║   ", "   ██║   ", "   ╚═╝   "]
_LOGO_M = ["███╗   ███╗", "████╗ ████║", "██╔████╔██║", "██║╚██╔╝██║", "██║ ╚═╝ ██║", "╚═╝     ╚═╝"]
LOGO = [_LOGO_K, _LOGO_O, _LOGO_E, _LOGO_T, _LOGO_O, _LOGO_M, _LOGO_O]
GRADIENT = (213, 177, 141, 105, 75, 45, 51)


def banner() -> None:
    cols = term_size()[0]
    print()
    if cols >= 68:
        for row in range(6):
            print("  " + "".join(f"{fg(c)}{BOLD}{letter[row]}" for letter, c in zip(LOGO, GRADIENT)) + RESET)
    else:
        print(f"  {ACCENT}{BOLD}K O E T O M O{RESET}")
    rid, title = last_room()
    info = f"  {GRAY}声とも ホストツール{RESET}   {pill('USER', 238, 252)} {BOLD}{UID}{RESET}"
    if rid:
        info += f"   {pill('前回', 238, 252)} {BOLD}{rid}{RESET} {GRAY}{trunc(title, 20)}{RESET}"
    print(info)


def _menu_block(group: str, items) -> list[str]:
    lines = [f"  {ACCENT}{BOLD}{group}{RESET} {GRAY}{'─' * max(32 - width(group), 4)}{RESET}"]
    for key, icon, label, _ in items:
        lines.append(f"   {pill(key, 213)}  {icon}  {label}")
    return lines + [""]


def render_menu(message: str = "") -> None:
    clear_screen()
    banner()
    print()
    blocks = [_menu_block(g, items) for g, items in MENU_GROUPS]
    if term_size()[0] >= 92:
        left = blocks[0] + blocks[1]
        right = blocks[2] + blocks[3]
        for i in range(max(len(left), len(right))):
            a = left[i] if i < len(left) else ""
            b = right[i] if i < len(right) else ""
            print(pad(a, 46) + b)
    else:
        for b in blocks:
            print("\n".join(b))
    print(f"   {pill('q', 240, 255)}  🔚  終了")
    print()
    if message:
        print(f"  {message}\n")


def pause() -> None:
    try:
        input(f"\n  {GRAY}Enter でメニューに戻る{RESET}")
    except (KeyboardInterrupt, EOFError):
        pass


def menu() -> None:
    actions = {k: fn for _, items in MENU_GROUPS for k, _, _, fn in items}
    message = ""
    while True:
        render_menu(message)
        message = ""
        try:
            choice = input(f"  {ACCENT}▸{RESET} キーを入力 {GRAY}(p で作成 / h でルームモード / q で終了){RESET} › ")
        except (KeyboardInterrupt, EOFError):
            choice = "q"
        choice = choice.strip().strip("=").lower()
        if choice == "q":
            print(f"\n  {ACCENT}またね 👋{RESET}\n")
            return
        if not choice:
            continue
        if choice not in actions:
            message = f"{WARN_C}⚠  「{choice}」はありません。表示されているキーを入力してください。{RESET}"
            continue
        print()
        try:
            actions[choice]()
        except (KeyboardInterrupt, EOFError):
            print(f"\n  {GRAY}中断しました。{RESET}")
        except NET_ERRORS as e:
            print(f"  {ERR_C}✘ 通信エラー: {e}{RESET}")
        pause()


def main() -> None:
    setup_logging()
    if len(sys.argv) == 1:
        require_auth()
        menu()
        return

    p = argparse.ArgumentParser(description="声とも ホストツール（ターミナル版）")
    sub = p.add_subparsers(dest="cmd", required=True)
    cr = sub.add_parser("create", help="ルームを作成（そのままルームモードへ）")
    cr.add_argument("title", nargs="+")
    cr.add_argument("--p2p", action="store_true", help="P2P で作成（既定は SFU）")
    cr.add_argument("--no-bot", action="store_true", help="作成だけしてルームモードに入らない")
    cr.add_argument("-y", "--yes", action="store_true", help="確認を省略")
    b = sub.add_parser("bot", help="ルームモード（入室監視 + コマンド入力）")
    b.add_argument("room_id", nargs="?", help="省略すると前回のルーム")
    b.add_argument("--auto-speaker", action=argparse.BooleanOptionalAction, default=None,
                   help="入室者を自動でスピーカーにする")
    b.add_argument("--welcome", action=argparse.BooleanOptionalAction, default=None, help="歓迎コメントを送る")
    b.add_argument("--no-console", action="store_true", help="コマンド入力を使わず監視だけする")
    c = sub.add_parser("console", help="ルームのコマンド入力のみ（監視なし）")
    c.add_argument("room_id", nargs="?", help="省略すると前回のルーム")
    sub.add_parser("session", help="ログイン状態を確認")
    sub.add_parser("notices", help="お知らせの概要を表示")
    sub.add_parser("arrival", help="未読・新着状況を確認")
    r = sub.add_parser("room", help="ルーム情報を表示")
    r.add_argument("room_id")
    u = sub.add_parser("users", help="ユーザー情報を表示")
    u.add_argument("user_ids", nargs="+")
    sub.add_parser("me", help="自分のプロフィールを表示")
    w = sub.add_parser("watch", help="新着お知らせを定期チェック")
    w.add_argument("--interval", type=int, default=300, help="秒（最短60）")
    s = sub.add_parser("say", help="コメントを1件送信")
    s.add_argument("room_id")
    s.add_argument("text", nargs="+")
    d = sub.add_parser("dump", help="ルームの生データを表示")
    d.add_argument("room_id")
    d.add_argument("--find", type=int, help="このIDがJSON内のどこにあるか探す")
    h = sub.add_parser("history", help="入退室の履歴と常連ランキング")
    h.add_argument("-n", type=int, default=20, help="表示する件数")
    h.add_argument("--room", help="ルームIDで絞り込み")
    j = sub.add_parser("join", help="ルームに参加（確認つき）")
    j.add_argument("room_id")
    k = sub.add_parser("kick", help="ユーザーをキック（確認つき・複数可）")
    k.add_argument("room_id")
    k.add_argument("user_ids", nargs="+")
    ro = sub.add_parser("role", help="ユーザーの役割を変更（確認つき）")
    ro.add_argument("room_id")
    ro.add_argument("user_id")
    ro.add_argument("role", help="speaker / listener（s / l でも可）")
    lv = sub.add_parser("leave", help="ルームから退出（確認つき）")
    lv.add_argument("room_id")
    args = p.parse_args()

    if args.cmd == "history":
        show_history(args.n, parse_room_id(args.room) if args.room else None)
        return
    require_auth()

    def room_or_last(raw):
        rid = parse_room_id(raw) if raw else last_room()[0]
        if not rid:
            sys.exit("ルームIDを指定してください（前回のルームの記録もありません）。")
        return rid

    try:
        if args.cmd == "create":
            rid = create_room(" ".join(args.title), "p2p" if args.p2p else "sfu", skip_confirm=args.yes)
            if rid and not args.no_bot:
                run_room_mode(rid)
        elif args.cmd == "bot":
            if args.auto_speaker is not None:
                CFG["bot"]["auto_speaker"] = args.auto_speaker
            if args.welcome is not None:
                CFG["bot"]["welcome_comment"] = args.welcome
            run_room_mode(room_or_last(args.room_id), console=not args.no_console)
        elif args.cmd == "console":
            run_room_mode(room_or_last(args.room_id), monitoring=False)
        elif args.cmd == "session":
            sys.exit(0 if check_session() else 1)
        elif args.cmd == "notices":
            show_notices()
        elif args.cmd == "arrival":
            show_arrival()
        elif args.cmd == "room":
            show_room(args.room_id)
        elif args.cmd == "users":
            show_users(args.user_ids)
        elif args.cmd == "me":
            show_users([UID], "自分のプロフィール")
        elif args.cmd == "watch":
            run_watch(args.interval)
        elif args.cmd == "say":
            say(args.room_id, " ".join(args.text))
        elif args.cmd == "dump":
            room_id = parse_room_id(args.room_id)
            if room_id:
                dump_room(room_id, args.find)
        elif args.cmd == "join":
            join_room(args.room_id)
        elif args.cmd == "kick":
            kick_users(args.room_id, args.user_ids)
        elif args.cmd == "role":
            change_role(args.room_id, args.user_id, args.role)
        elif args.cmd == "leave":
            leave_room(args.room_id)
    except NET_ERRORS as e:
        sys.exit(f"通信エラー: {e}")
    except KeyboardInterrupt:
        print("\n中断しました。")


if __name__ == "__main__":
    main()
