#!/usr/bin/env python3
"""Pham Learning Online Classroom — public website version.

Python 3 standard library only. Run:  python3 server.py
Port: env PORT, default 8765.

Pages:  /         student home (join a class + solo practice)
        /teacher  teacher console (PIN protected)

Class state is held in memory. The teacher PIN and the saved Zoom link
live in config.json next to this file.
"""

import json
import os
import secrets
import string
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")

LOCK = threading.Lock()


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    cfg.setdefault("teacher_pin", "1234")
    cfg.setdefault("zoom_link", "")
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


CONFIG = load_config()

with open(os.path.join(BASE, "lessons.json"), "r", encoding="utf-8") as f:
    LESSONS = json.load(f)["lessons"]
LESSON_BY_ID = {lesson["id"]: lesson for lesson in LESSONS}

# Teacher login tokens: token -> True
TEACHER_TOKENS = set()

# Classes: code -> {
#   code, lesson_id, zoom, phase ('lobby'|'teach'|'question'|'done'),
#   current_q (int, valid when phase == 'question'),
#   students: { sid: {name, per_q: {qi: {attempts, first_correct, done}},
#                      finished: bool} }
# }
CLASSES = {}

CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ"  # no I, L, O — easy to read aloud


def new_code():
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(4))
        if code not in CLASSES:
            return code


def lesson_meta(lesson):
    return {
        "id": lesson["id"],
        "group": lesson["group"],
        "title": lesson["title"],
        "codes": lesson.get("codes", ""),
        "words": lesson.get("words", []),
        "num_questions": len(lesson["questions"]),
    }


def current_prompts(cls, lesson):
    """Teacher-only Say/Ask prompts for the class's current step.
    Only ever included in the teacher board payload — never in any
    student-facing response."""
    p = lesson.get("prompts") or {}
    items = []
    if cls["phase"] in ("lobby", "teach"):
        items += [{"label": "Opener — ask", "text": t} for t in p.get("opener", [])]
        items += [{"label": "Teach — say / ask", "text": t} for t in p.get("teach", [])]
    elif cls["phase"] == "question":
        qs = p.get("questions", [])
        qi = cls["current_q"]
        if 0 <= qi < len(qs):
            items = [{"label": f"Question {qi + 1} — say / ask", "text": t}
                     for t in qs[qi]]
    return items


def student_stats(cls, st):
    lesson = LESSON_BY_ID[cls["lesson_id"]]
    total = len(lesson["questions"])
    answered = 0
    first_try = 0
    wrong = 0
    for qi, rec in st["per_q"].items():
        wrong += rec["attempts"] - (1 if rec["done"] else 0)
        if rec["done"]:
            answered += 1
            if rec["first_correct"]:
                first_try += 1
    denom = answered if answered else 0
    score = round(100 * first_try / denom) if denom else 0
    return {
        "name": st["name"],
        "answered": answered,
        "total_questions": total,
        "first_try_correct": first_try,
        "wrong_picks": wrong,
        "score_pct": score,
        "finished": answered >= total,
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---------- helpers ----------
    def log_message(self, *args):
        pass

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, filename, content_type):
        path = os.path.join(BASE, filename)
        try:
            with open(path, "rb") as f:
                body = f.read()
        except FileNotFoundError:
            self.send_json({"error": "not found"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def is_teacher(self):
        token = self.headers.get("X-Teacher-Token", "")
        return token in TEACHER_TOKENS

    # ---------- routing ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            return self.send_file("index.html", "text/html; charset=utf-8")
        if path == "/teacher" or path == "/teacher.html":
            return self.send_file("teacher.html", "text/html; charset=utf-8")
        if path == "/api/lessons":
            return self.send_json({"lessons": [lesson_meta(l) for l in LESSONS]})
        if path.startswith("/api/lesson/"):
            lid = path[len("/api/lesson/"):]
            lesson = LESSON_BY_ID.get(lid)
            if not lesson:
                return self.send_json({"error": "no such lesson"}, 404)
            # Full lesson incl. answer keys — used by solo practice only.
            # Teacher talk prompts are teacher-only: never send them to a
            # student client, so strip them here just like the class state.
            safe = {k: v for k, v in lesson.items() if k != "prompts"}
            return self.send_json({"lesson": safe})
        if path == "/api/teacher/board":
            return self.api_board(qs)
        if path == "/api/student/state":
            return self.api_student_state(qs)
        return self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        body = self.read_body()

        if path == "/api/teacher/login":
            pin = str(body.get("pin", ""))
            if pin == str(CONFIG.get("teacher_pin", "1234")):
                token = secrets.token_hex(16)
                TEACHER_TOKENS.add(token)
                return self.send_json({"ok": True, "token": token,
                                       "zoom_link": CONFIG.get("zoom_link", "")})
            return self.send_json({"error": "wrong PIN"}, 403)

        if path == "/api/teacher/create":
            if not self.is_teacher():
                return self.send_json({"error": "teacher login required"}, 403)
            lesson = LESSON_BY_ID.get(body.get("lesson_id", ""))
            if not lesson:
                return self.send_json({"error": "no such lesson"}, 400)
            zoom = (body.get("zoom_link") or "").strip()
            with LOCK:
                if zoom:
                    CONFIG["zoom_link"] = zoom
                    save_config(CONFIG)
                code = new_code()
                CLASSES[code] = {
                    "code": code,
                    "lesson_id": lesson["id"],
                    "zoom": zoom or CONFIG.get("zoom_link", ""),
                    "phase": "lobby",
                    "current_q": -1,
                    "students": {},
                }
            return self.send_json({"ok": True, "code": code})

        if path == "/api/teacher/control":
            if not self.is_teacher():
                return self.send_json({"error": "teacher login required"}, 403)
            code = (body.get("code") or "").upper()
            action = body.get("action", "")
            with LOCK:
                cls = CLASSES.get(code)
                if not cls:
                    return self.send_json({"error": "no such class"}, 404)
                lesson = LESSON_BY_ID[cls["lesson_id"]]
                total = len(lesson["questions"])
                if action == "show_lesson":
                    if cls["phase"] == "lobby":
                        cls["phase"] = "teach"
                elif action == "release":
                    if cls["phase"] == "teach":
                        cls["phase"] = "question"
                        cls["current_q"] = 0
                    elif cls["phase"] == "question" and cls["current_q"] < total - 1:
                        cls["current_q"] += 1
                    elif cls["phase"] == "question":
                        cls["phase"] = "done"
                elif action == "back":
                    # Step back to re-teach an earlier question. Recorded
                    # answers are never touched: a student who already
                    # answered keeps that result (the answer endpoint
                    # returns "already" for them), while a student who has
                    # not answered yet can answer while it is re-shown.
                    if cls["phase"] == "question" and cls["current_q"] > 0:
                        cls["current_q"] -= 1
                    elif cls["phase"] == "done":
                        cls["phase"] = "question"
                        cls["current_q"] = total - 1
                elif action == "end":
                    del CLASSES[code]
                    return self.send_json({"ok": True, "ended": True})
                else:
                    return self.send_json({"error": "unknown action"}, 400)
            return self.send_json({"ok": True, "phase": cls["phase"],
                                   "current_q": cls["current_q"]})

        if path == "/api/student/join":
            code = (body.get("code") or "").strip().upper()
            name = (body.get("name") or "").strip()
            if not name:
                return self.send_json({"error": "please enter a first name"}, 400)
            with LOCK:
                cls = CLASSES.get(code)
                if not cls:
                    return self.send_json({"error": "that class code was not found"}, 404)
                sid = secrets.token_hex(8)
                cls["students"][sid] = {"name": name[:30], "per_q": {}}
            return self.send_json({"ok": True, "student_id": sid, "code": code})

        if path == "/api/student/answer":
            code = (body.get("code") or "").strip().upper()
            sid = body.get("student_id", "")
            qi = body.get("q_index")
            choice = body.get("choice")
            with LOCK:
                cls = CLASSES.get(code)
                if not cls:
                    return self.send_json({"error": "no such class"}, 404)
                st = cls["students"].get(sid)
                if st is None:
                    return self.send_json({"error": "student not in class"}, 403)
                # Server-side gate: only the currently released question
                # can be answered.
                if cls["phase"] != "question" or qi != cls["current_q"]:
                    return self.send_json(
                        {"error": "that question is not open yet"}, 400)
                lesson = LESSON_BY_ID[cls["lesson_id"]]
                question = lesson["questions"][qi]
                if not isinstance(choice, int) or not (0 <= choice < len(question["options"])):
                    return self.send_json({"error": "bad choice"}, 400)
                rec = st["per_q"].setdefault(
                    qi, {"attempts": 0, "first_correct": False, "done": False})
                if rec["done"]:
                    return self.send_json({"ok": True, "correct": True,
                                           "already": True,
                                           "explain": question["explain"]})
                rec["attempts"] += 1
                correct = choice == question["answer"]
                if correct:
                    rec["done"] = True
                    rec["first_correct"] = rec["attempts"] == 1
                return self.send_json({
                    "ok": True,
                    "correct": correct,
                    "explain": question["explain"] if correct else "",
                    "attempts": rec["attempts"],
                })

        return self.send_json({"error": "not found"}, 404)

    # ---------- polled views ----------
    def api_board(self, qs):
        if not self.is_teacher():
            return self.send_json({"error": "teacher login required"}, 403)
        code = (qs.get("code", [""])[0]).upper()
        with LOCK:
            cls = CLASSES.get(code)
            if not cls:
                return self.send_json({"error": "no such class"}, 404)
            lesson = LESSON_BY_ID[cls["lesson_id"]]
            students = [student_stats(cls, st) for st in cls["students"].values()]
            students.sort(key=lambda s: s["name"].lower())
            return self.send_json({
                "code": code,
                "lesson_title": lesson["title"],
                "phase": cls["phase"],
                "current_q": cls["current_q"],
                "total_questions": len(lesson["questions"]),
                "students": students,
                "say_ask": current_prompts(cls, lesson),
            })

    def api_student_state(self, qs):
        code = (qs.get("code", [""])[0]).upper()
        sid = qs.get("student_id", [""])[0]
        with LOCK:
            cls = CLASSES.get(code)
            if not cls:
                return self.send_json({"error": "class has ended"}, 404)
            st = cls["students"].get(sid)
            if st is None:
                return self.send_json({"error": "student not in class"}, 403)
            lesson = LESSON_BY_ID[cls["lesson_id"]]
            out = {
                "phase": cls["phase"],
                "lesson_title": lesson["title"],
                "zoom": cls["zoom"],
                "total_questions": len(lesson["questions"]),
                "current_q": cls["current_q"],
                "my_stats": student_stats(cls, st),
            }
            if cls["phase"] in ("teach", "question", "done"):
                out["teach"] = lesson["teach"]
                out["example"] = lesson["example"]
                if lesson.get("passage"):
                    out["passage"] = lesson["passage"]
                if lesson.get("opener"):
                    out["opener"] = lesson["opener"]
                if lesson.get("graphic"):
                    out["graphic"] = lesson["graphic"]
                if lesson.get("fact"):
                    out["fact"] = lesson["fact"]
            if cls["phase"] == "question":
                qi = cls["current_q"]
                q = lesson["questions"][qi]
                rec = st["per_q"].get(qi, {"attempts": 0, "done": False})
                out["question"] = {
                    "index": qi,
                    "q": q["q"],
                    "options": q["options"],
                    "my_attempts": rec["attempts"],
                    "my_done": rec["done"],
                    "explain": q["explain"] if rec["done"] else "",
                }
                if q.get("graphic"):
                    out["question"]["graphic"] = q["graphic"]
            if cls["phase"] == "done":
                out["final"] = student_stats(cls, st)
            return self.send_json(out)


def main():
    port = int(os.environ.get("PORT", "8765"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Pham Learning Online Classroom running at http://localhost:{port}/")
    print(f"Teacher console: http://localhost:{port}/teacher")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
