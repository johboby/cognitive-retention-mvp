# -*- coding: utf-8 -*-
"""认知留存 MVP · 零依赖后端（Python 标准库 + SQLite）

核心机制（服务端强制，不是前端遮罩）：
  1. direct_answer 组：进入学习卡片即看到标准答案（模拟"拍照搜题/答疑助手"）。
  2. recall_first 组：必须先提交复述/预测/解释，且经过 REVEAL_DELAY 秒，
     才从服务端拿到标准答案与"命中/漏掉要点"的对照反馈。
  3. 撤回测试：独立变式题，不给任何提示、不给对错、不给答案，提交即封存。
  4. 看板只报"撤回 AI 后能独立完成的知识点"，不报做题量。

启动：python3 app.py  （可选环境变量 PORT / REVEAL_DELAY / MIN_RECALL_CHARS）
"""
import json
import math
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from seed_data import DOMAINS, ITEMS

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("DB_PATH", str(ROOT / "mvp.db")))
STATIC = ROOT / "static"

PORT = int(os.environ.get("PORT", "8765"))
# 提交回忆后仍需等待的秒数（"延迟给答案"）。生产可设为更大值；对照实验演示可设 0。
REVEAL_DELAY = int(os.environ.get("REVEAL_DELAY", "8"))
MIN_RECALL_CHARS = int(os.environ.get("MIN_RECALL_CHARS", "12"))
MIN_N_PER_GROUP = 5  # 判定所需的每组最少用户数

CST = timezone(timedelta(hours=8))
LOCK = threading.RLock()

GROUPS = {
    "direct_answer": "对照组 · 直接给答案",
    "recall_first": "实验组 · 延迟答案 + 主动回忆",
}


def now():
    return datetime.now(CST)


def ts():
    return now().isoformat(timespec="seconds")


def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with LOCK, db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS items (
            id INTEGER PRIMARY KEY, domain TEXT, concept TEXT, learn_prompt TEXT,
            answer TEXT, key_points TEXT, quiz_stem TEXT, quiz_options TEXT, quiz_answer INTEGER
        );
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY, name TEXT, grp TEXT, domain TEXT, created_at TEXT,
            UNIQUE(name, domain)
        );
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY, user_id INTEGER, item_id INTEGER, kind TEXT,
            payload TEXT, created_at TEXT, UNIQUE(user_id, item_id, kind)
        );
        CREATE TABLE IF NOT EXISTS recalls (
            id INTEGER PRIMARY KEY, user_id INTEGER, item_id INTEGER, text TEXT,
            hit_points TEXT, hit_rate REAL, created_at TEXT, UNIQUE(user_id, item_id)
        );
        CREATE TABLE IF NOT EXISTS quiz_attempts (
            id INTEGER PRIMARY KEY, user_id INTEGER, item_id INTEGER, choice INTEGER,
            correct INTEGER, created_at TEXT, UNIQUE(user_id, item_id)
        );
        """)
        if c.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0:
            for i, it in enumerate(ITEMS, 1):
                c.execute(
                    "INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?)",
                    (i, it["domain"], it["concept"], it["learn_prompt"], it["answer"],
                     json.dumps(it["key_points"], ensure_ascii=False), it["quiz_stem"],
                     json.dumps(it["quiz_options"], ensure_ascii=False), it["quiz_answer"]),
                )


def log_event(c, user_id, item_id, kind, payload=None):
    c.execute("INSERT OR IGNORE INTO events VALUES (NULL,?,?,?,?,?)",
              (user_id, item_id, kind, json.dumps(payload or {}, ensure_ascii=False), ts()))


def rowdict(r):
    return dict(r) if r else None


def get_user(c, uid):
    return rowdict(c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())


def get_item(c, iid):
    return rowdict(c.execute("SELECT * FROM items WHERE id=?", (iid,)).fetchone())


def hit_feedback(text, key_points):
    """轻量自动对照：命中哪些要点、漏掉哪些要点。MVP 不上 LLM 判分。"""
    hits = [k for k in key_points if k.lower() in text.lower()]
    missed = [k for k in key_points if k.lower() not in text.lower()]
    rate = len(hits) / len(key_points) if key_points else 0.0
    return hits, missed, round(rate, 3)


def public_item(it):
    """绝不向客户端泄漏答案 / 要点 / 正确答案。"""
    return {"id": it["id"], "domain": it["domain"], "concept": it["concept"],
            "learn_prompt": it["learn_prompt"], "quiz_stem": it["quiz_stem"],
            "quiz_options": json.loads(it["quiz_options"])}


def week_start(d):
    d = d - timedelta(days=d.weekday())
    return d.date().isoformat()


def parse_dt(s):
    return datetime.fromisoformat(s).astimezone(CST)


def two_prop_z(x1, n1, x2, n2):
    """实验组 vs 对照组的双比例 z 检验（双侧 p）。样本过小返回 None。"""
    if n1 == 0 or n2 == 0:
        return None, None
    p1, p2 = x1 / n1, x2 / n2
    p = (x1 + x2) / (n1 + n2)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2))
    if se == 0:
        return None, None
    z = (p1 - p2) / se
    pval = math.erfc(abs(z) / math.sqrt(2))
    return round(z, 3), round(pval, 4)


def dashboard(domain=None, user_id=None):
    """教师/实验者看板：分组留存对照 + 判定；user_id 存在时切换为家长视图。"""
    with LOCK, db() as c:
        domain = domain or "middle_school"
        users = [rowdict(r) for r in c.execute(
            "SELECT * FROM users WHERE domain=? ORDER BY id", (domain,))]
        items = {r["id"]: rowdict(r) for r in c.execute(
            "SELECT * FROM items WHERE domain=?", (domain,))}

        # 家长视图：只给"本周新增可独立完成的知识点"
        if user_id:
            u = get_user(c, user_id)
            if not u:
                return {"error": "用户不存在"}
            wk = week_start(now())
            mastered = [rowdict(r) for r in c.execute(
                "SELECT q.item_id, q.created_at FROM quiz_attempts q "
                "WHERE q.user_id=? AND q.correct=1", (user_id,))]
            weekly = []
            for m in mastered:
                if m["item_id"] in items and week_start(parse_dt(m["created_at"])) == wk:
                    weekly.append(items[m["item_id"]]["concept"])
            exposed = c.execute(
                "SELECT COUNT(*) FROM events WHERE user_id=? AND kind='exposed'", (user_id,)).fetchone()[0]
            correct = c.execute(
                "SELECT COUNT(*) FROM quiz_attempts WHERE user_id=? AND correct=1", (user_id,)).fetchone()[0]
            return {"view": "parent", "user": {"id": u["id"], "name": u["name"], "grp": u["grp"]},
                    "week": wk, "weekly_new_mastered": weekly,
                    "independent_mastered": [items[m["item_id"]]["concept"] for m in mastered
                                             if m["item_id"] in items],
                    "retention_rate": round(correct / exposed, 3) if exposed else 0.0,
                    "note": "家长视图只报「可独立完成的知识点」，不报做题量。"}

        groups = []
        for grp, label in GROUPS.items():
            us = [u for u in users if u["grp"] == grp]
            uids = [u["id"] for u in us]
            exposed = correct = quiz_taken = 0
            hit_sum, hit_n = 0.0, 0
            for uid in uids:
                e = c.execute("SELECT item_id FROM events WHERE user_id=? AND kind='exposed'", (uid,))
                eids = [r[0] for r in e]
                exposed += len(eids)
                qs = [rowdict(r) for r in c.execute(
                    "SELECT * FROM quiz_attempts WHERE user_id=?", (uid,))]
                quiz_taken += len(qs)
                correct += sum(1 for q in qs if q["correct"] == 1 and q["item_id"] in eids)
                for r in c.execute("SELECT hit_rate FROM recalls WHERE user_id=?", (uid,)):
                    hit_sum += r[0]
                    hit_n += 1
            groups.append({
                "grp": grp, "label": label, "users": len(us),
                "exposed": exposed, "quiz_taken": quiz_taken,
                "independent_correct": correct,
                "retention_rate": round(correct / exposed, 3) if exposed else 0.0,
                "avg_recall_hit": round(hit_sum / hit_n, 3) if hit_n else None,
            })

        t = next(g for g in groups if g["grp"] == "recall_first")
        d = next(g for g in groups if g["grp"] == "direct_answer")
        diff = round(t["retention_rate"] - d["retention_rate"], 3)
        z, p = two_prop_z(t["independent_correct"], t["exposed"],
                          d["independent_correct"], d["exposed"])
        if t["users"] < MIN_N_PER_GROUP or d["users"] < MIN_N_PER_GROUP or t["exposed"] == 0:
            verdict, tone = f"样本不足（每组需 ≥{MIN_N_PER_GROUP} 人且完成学习），暂不判定产品是否成立。", "warn"
        elif diff <= 0:
            verdict, tone = "撤回 AI 后独立答题留存率未高于直接给答案组 —— 按最小验证判据，产品不成立或需重构摩擦设计。", "bad"
        elif p is not None and p >= 0.05:
            verdict, tone = "方向为正但差异未达统计显著，尚不能证明「卖认知留存」成立；继续跑满两周对照。", "warn"
        else:
            verdict, tone = "实验组撤回 AI 后独立答题留存率显著更高，认知留存的摩擦设计初步成立。", "good"

        # 周趋势（用于两周对照观察）
        weekly = []
        for grp in GROUPS:
            uids = [u["id"] for u in users if u["grp"] == grp]
            buckets = {}
            for uid in uids:
                for q in c.execute("SELECT created_at, item_id FROM quiz_attempts "
                                   "WHERE user_id=? AND correct=1", (uid,)):
                    w = week_start(parse_dt(q["created_at"]))
                    buckets.setdefault(w, set()).add(q["item_id"])
            for w, s in sorted(buckets.items()):
                weekly.append({"week": w, "grp": grp, "new_mastered": len(s)})

        return {"view": "teacher", "domain": domain, "domains": DOMAINS,
                "groups": groups, "diff": diff, "z": z, "p": p,
                "verdict": verdict, "verdict_tone": tone, "weekly": weekly,
                "min_n": MIN_N_PER_GROUP, "reveal_delay": REVEAL_DELAY,
                "metric_def": "留存率 = 撤回 AI 后独立变式测验答对的知识点数 / 已暴露（学习过）的知识点数；未参加测验按未留存计。"}


# ---------------------------------------------------------------- API

def api(method, path, query, body):
    q = {k: v[0] for k, v in query.items()}
    uid = int(q.get("user_id") or body.get("user_id") or 0)
    iid = int(q.get("item_id") or body.get("item_id") or 0)

    with LOCK, db() as c:
        if path == "/api/config" and method == "GET":
            return 200, {"domains": DOMAINS, "groups": GROUPS,
                         "reveal_delay": REVEAL_DELAY,
                         "min_recall_chars": MIN_RECALL_CHARS,
                         "metric": "撤回 AI 后的独立答题留存率"}

        if path == "/api/session" and method == "POST":
            name = (body.get("name") or "").strip()
            grp = body.get("grp")
            domain = body.get("domain")
            if not name or grp not in GROUPS or domain not in DOMAINS:
                return 400, {"error": "需要 name / grp / domain"}
            c.execute("INSERT OR IGNORE INTO users VALUES (NULL,?,?,?,?)",
                      (name, grp, domain, ts()))
            u = rowdict(c.execute("SELECT * FROM users WHERE name=? AND domain=?",
                                  (name, domain)).fetchone())
            return 200, {"user": u}

        if path == "/api/users" and method == "GET":
            domain = q.get("domain", "middle_school")
            return 200, {"users": [rowdict(r) for r in c.execute(
                "SELECT id, name, grp, domain FROM users WHERE domain=? ORDER BY id", (domain,))]}

        if path == "/api/items" and method == "GET":
            u = get_user(c, uid)
            if not u:
                return 400, {"error": "先创建会话"}
            out = []
            for it in c.execute("SELECT * FROM items WHERE domain=? ORDER BY id", (u["domain"],)):
                p = public_item(rowdict(it))
                p["recall_done"] = bool(c.execute(
                    "SELECT 1 FROM recalls WHERE user_id=? AND item_id=?", (uid, it["id"])).fetchone())
                p["quiz_done"] = bool(c.execute(
                    "SELECT 1 FROM quiz_attempts WHERE user_id=? AND item_id=?", (uid, it["id"])).fetchone())
                out.append(p)
            return 200, {"items": out}

        if path == "/api/learn" and method == "GET":
            u, it = get_user(c, uid), get_item(c, iid)
            if not u or not it or it["domain"] != u["domain"]:
                return 400, {"error": "会话或知识点无效"}
            log_event(c, uid, iid, "exposed")
            # 学习卡片刻意不含变式题，避免独立测验被提前看到
            base = {"item": {"id": it["id"], "concept": it["concept"],
                             "learn_prompt": it["learn_prompt"]},
                    "grp": u["grp"], "group_label": GROUPS[u["grp"]]}
            if u["grp"] == "direct_answer":
                log_event(c, uid, iid, "answer_revealed")
                return 200, {**base, "mode": "direct", "answer": it["answer"],
                             "feedback": None, "reveal_in": 0,
                             "hint": "对照组：答案在进入时即给出（模拟现有答疑/搜题产品）。"}
            rec = rowdict(c.execute("SELECT * FROM recalls WHERE user_id=? AND item_id=?",
                                    (uid, iid)).fetchone())
            if not rec:
                return 200, {**base, "mode": "recall", "answer": None, "feedback": None,
                             "reveal_in": 0,
                             "hint": "先写下你的复述 / 预测 / 解释，提交后经过延迟才给对照。"}
            elapsed = (now() - parse_dt(rec["created_at"])).total_seconds()
            remain = max(0, REVEAL_DELAY - int(elapsed))
            if remain > 0:
                return 200, {**base, "mode": "recall", "answer": None, "feedback": None,
                             "reveal_in": remain,
                             "hint": f"回忆已封存，延迟给答案中：还需 {remain} 秒。"}
            log_event(c, uid, iid, "answer_revealed")
            return 200, {**base, "mode": "recall", "answer": it["answer"],
                         "reveal_in": 0,
                         "feedback": {"hit_points": json.loads(rec["hit_points"]),
                                      "missed_points": [k for k in json.loads(it["key_points"])
                                                        if k not in json.loads(rec["hit_points"])],
                                      "hit_rate": rec["hit_rate"],
                                      "your_recall": rec["text"]},
                         "hint": "对照反馈：只看你真正命中/漏掉的要点，不判「答对没答对」。"}

        if path == "/api/recall" and method == "POST":
            u, it = get_user(c, uid), get_item(c, iid)
            if not u or not it or it["domain"] != u["domain"]:
                return 400, {"error": "会话或知识点无效"}
            if u["grp"] != "recall_first":
                return 403, {"error": "对照组无需提交回忆"}
            if c.execute("SELECT 1 FROM recalls WHERE user_id=? AND item_id=?", (uid, iid)).fetchone():
                return 409, {"error": "该知识点的回忆已封存，不能改写"}
            text = (body.get("text") or "").strip()
            if len(text) < MIN_RECALL_CHARS:
                return 400, {"error": f"请先写下至少 {MIN_RECALL_CHARS} 字的复述 / 预测 / 解释"}
            hits, missed, rate = hit_feedback(text, json.loads(it["key_points"]))
            c.execute("INSERT INTO recalls VALUES (NULL,?,?,?,?,?,?)",
                      (uid, iid, text, json.dumps(hits, ensure_ascii=False), rate, ts()))
            log_event(c, uid, iid, "recall_submit", {"hit_rate": rate})
            return 200, {"ok": True, "reveal_in": REVEAL_DELAY,
                         "hit_points": hits, "missed_points": missed, "hit_rate": rate,
                         "hint": f"回忆已封存，{REVEAL_DELAY} 秒后给标准答案与对照。"}

        if path == "/api/quiz" and method == "GET":
            u, it = get_user(c, uid), get_item(c, iid)
            if not u or not it or it["domain"] != u["domain"]:
                return 400, {"error": "会话或知识点无效"}
            if not c.execute("SELECT 1 FROM events WHERE user_id=? AND item_id=? AND kind='exposed'",
                             (uid, iid)).fetchone():
                return 403, {"error": "该知识点尚未学习"}
            if c.execute("SELECT 1 FROM quiz_attempts WHERE user_id=? AND item_id=?",
                         (uid, iid)).fetchone():
                return 409, {"error": "该变式题已封存"}
            return 200, {"item": {"id": it["id"], "concept": it["concept"],
                                  "quiz_stem": it["quiz_stem"],
                                  "quiz_options": json.loads(it["quiz_options"])},
                         "rule": "撤回 AI：无提示、无解析、无答案，提交后不反馈对错。"}

        if path == "/api/quiz" and method == "POST":
            u, it = get_user(c, uid), get_item(c, iid)
            if not u or not it or it["domain"] != u["domain"]:
                return 400, {"error": "会话或知识点无效"}
            choice = body.get("choice")
            if not isinstance(choice, int) or not (0 <= choice < len(json.loads(it["quiz_options"]))):
                return 400, {"error": "选项无效"}
            if c.execute("SELECT 1 FROM quiz_attempts WHERE user_id=? AND item_id=?",
                         (uid, iid)).fetchone():
                return 409, {"error": "该变式题已封存"}
            correct = 1 if choice == it["quiz_answer"] else 0
            c.execute("INSERT INTO quiz_attempts VALUES (NULL,?,?,?,?,?)",
                      (uid, iid, choice, correct, ts()))
            log_event(c, uid, iid, "quiz_submit")
            # 撤回模式：刻意不返回 correct / 正确答案，避免形成新的答案喂养
            return 200, {"ok": True, "hint": "已封存。独立答题不反馈对错，结果只汇入留存看板。"}

        if path == "/api/dashboard" and method == "GET":
            return 200, dashboard(q.get("domain"), int(q["user_id"]) if q.get("user_id") else None)

        if path == "/api/reset" and method == "POST":
            for t in ("events", "recalls", "quiz_attempts", "users"):
                c.execute(f"DELETE FROM {t}")
            return 200, {"ok": True, "hint": "实验数据已清空，题库保留。"}

        return 404, {"error": "接口不存在"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path.startswith("/api/"):
            try:
                code, obj = api("GET", u.path, parse_qs(u.query), {})
            except Exception as e:
                code, obj = 500, {"error": "服务端异常", "detail": str(e)}
            return self.send_json(code, obj)
        rel = "index.html" if u.path in ("/", "") else u.path.lstrip("/")
        f = (STATIC / rel).resolve()
        if not str(f).startswith(str(STATIC.resolve())) or not f.is_file():
            return self.send_json(404, {"error": "not found"})
        self.send_response(200)
        types = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".ico": "image/x-icon"}
        self.send_header("Content-Type", types.get(f.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(f.stat().st_size))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(f.read_bytes())

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}
        try:
            code, obj = api("POST", u.path, parse_qs(u.query), body)
        except Exception as e:
            code, obj = 500, {"error": "服务端异常", "detail": str(e)}
        self.send_json(code, obj)


if __name__ == "__main__":
    init_db()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"认知留存 MVP 已启动： http://localhost:{PORT}")
    print(f"延迟给答案 = {REVEAL_DELAY}s ｜ 回忆最小字数 = {MIN_RECALL_CHARS} ｜ 数据库 = {DB_PATH}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
