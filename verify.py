# -*- coding: utf-8 -*-
"""冒烟测试 + 两周对照演示数据生成（不会写入真实实验库 mvp.db）。

验证重点：摩擦是服务端强制的，实验组在提交回忆前拿不到答案。
最后一段生成的是**演示数据**，用于检验看板与判定链路，不构成任何效果证据。
"""
import json
import os
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PORT = 8791
BASE = f"http://127.0.0.1:{PORT}"
TMP_DB = ROOT / ".verify.db"


def call(method, path, body=None):
    data = json.dumps(body or {}, ensure_ascii=False).encode()
    req = urllib.request.Request(BASE + path, data=data if method == "POST" else None,
                                 method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def check(cond, msg):
    if not cond:
        print("FAIL:", msg)
        sys.exit(1)
    print("  ok:", msg)


def main():
    env = {**os.environ, "PORT": str(PORT), "REVEAL_DELAY": "0",
           "DB_PATH": str(TMP_DB), "MIN_RECALL_CHARS": "12"}
    if TMP_DB.exists():
        TMP_DB.unlink()
    proc = subprocess.Popen([sys.executable, str(ROOT / "app.py")], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(40):
            try:
                call("GET", "/api/config")
                break
            except Exception:
                time.sleep(0.15)
        else:
            raise RuntimeError("服务未启动")

        print("\n[1] 服务端强制摩擦")
        _, s = call("POST", "/api/session", {"name": "验证-实验", "grp": "recall_first",
                                              "domain": "middle_school"})
        uid = s["user"]["id"]
        _, d = call("GET", f"/api/items?user_id={uid}")
        it = d["items"][0]
        check(all(k not in it for k in ("answer", "key_points", "quiz_answer")),
              "知识点列表不泄漏答案/要点/正确答案")
        _, d = call("GET", f"/api/learn?user_id={uid}&item_id={it['id']}")
        check(d["answer"] is None, "实验组未提交回忆时服务端不返回答案")
        check("quiz_stem" not in d["item"], "学习卡片不提前暴露变式题")
        st, d = call("POST", "/api/recall", {"user_id": uid, "item_id": it["id"], "text": "随便写"})
        check(st == 400, "过短的复述被拒绝（摩擦门槛生效）")
        _, d = call("POST", "/api/recall",
                    {"user_id": uid, "item_id": it["id"],
                     "text": "等式两边同时减去5才能保持相等，所以移项要变号"})
        check(d["ok"] and len(d["hit_points"]) >= 2, "回忆封存并返回命中要点")
        _, d = call("GET", f"/api/learn?user_id={uid}&item_id={it['id']}")
        check(d["answer"] is not None and d["feedback"] is not None,
              "延迟后给标准答案 + 命中/漏掉要点的对照反馈")
        _, d = call("GET", f"/api/quiz?user_id={uid}&item_id={it['id']}")
        check(all(k not in json.dumps(d, ensure_ascii=False) for k in ("quiz_answer", "answer")),
              "撤回测试题面不含答案")
        _, d = call("POST", "/api/quiz", {"user_id": uid, "item_id": it["id"], "choice": 1})
        check("correct" not in d and d["ok"], "独立答题不反馈对错，提交即封存")
        st, _ = call("POST", "/api/recall", {"user_id": uid, "item_id": it["id"], "text": "尝试改写回忆内容"})
        check(st == 409, "回忆不可改写（防事后补写）")
        _, s2 = call("POST", "/api/session", {"name": "验证-对照", "grp": "direct_answer",
                                               "domain": "middle_school"})
        _, d = call("GET", f"/api/learn?user_id={s2['user']['id']}&item_id={it['id']}")
        check(d["answer"] is not None, "对照组进入即给答案")

        print("\n[2] 生成两周对照演示数据（仅用于验证看板，不是效果证据）")
        call("POST", "/api/reset", {})
        random.seed(8)
        # 直接从题库文件读取要点，仅用于生成模拟回忆文本
        sys.path.insert(0, str(ROOT))
        from seed_data import ITEMS
        ms = [x for x in ITEMS if x["domain"] == "middle_school"]
        for grp, rate in (("recall_first", 0.85), ("direct_answer", 0.45)):
            for n in range(8):
                _, s = call("POST", "/api/session",
                            {"name": f"演示{grp[:2]}{n}", "grp": grp, "domain": "middle_school"})
                u = s["user"]["id"]
                for idx, m in enumerate(ms, 1):
                    call("GET", f"/api/learn?user_id={u}&item_id={idx}")
                    if grp == "recall_first":
                        call("POST", "/api/recall",
                             {"user_id": u, "item_id": idx,
                              "text": "我的解释：" + "，".join(m["key_points"][:3]) + "，所以结论成立"})
                        call("GET", f"/api/learn?user_id={u}&item_id={idx}")
                    _, q = call("GET", f"/api/quiz?user_id={u}&item_id={idx}")
                    ans = m["quiz_answer"] if random.random() < rate else (m["quiz_answer"] + 1) % len(m["quiz_options"])
                    call("POST", "/api/quiz", {"user_id": u, "item_id": idx, "choice": ans})

        _, d = call("GET", "/api/dashboard?domain=middle_school")
        for g in d["groups"]:
            print(f"  {g['label']}: 人数 {g['users']}, 暴露 {g['exposed']}, "
                  f"独立答对 {g['independent_correct']}, 留存率 {g['retention_rate']*100:.1f}%, "
                  f"回忆命中 {g['avg_recall_hit']}")
        print(f"  差值 {d['diff']*100:+.1f}pp, z={d['z']}, p={d['p']}")
        print("  判定：", d["verdict"])
        check(d["groups"][0]["exposed"] > 0 and d["verdict_tone"] in ("good", "warn", "bad"),
              "看板与最小验证判定链路可运行")
        print("\n说明：以上为固定随机种子的演示数据，只用于验证链路；真实结论必须来自两周真人对照实验。")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        if TMP_DB.exists():
            TMP_DB.unlink()


if __name__ == "__main__":
    main()
