#!/usr/bin/env python3
"""Pham Learning Online Classroom — public website version.

Python 3 standard library only. Run:  python3 server.py
Port: env PORT, default 8765.

Pages:  /         student home (join a class with the teacher's code)
        /teacher  teacher console (PIN protected)

In class mode the teacher releases the lesson ONE SLIDE AT A TIME
(opener, passage, teach, picture, example, then the 10 questions);
students only ever receive the currently released slide.

Class state is held in memory. The teacher PIN and the saved Zoom link
live in config.json next to this file.
"""

import json
import os
import re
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
#   code, lesson_id, zoom,
#   slide (int: -1 = lobby / not started; 0..N-1 = the slide the teacher
#          has currently released; N = finished, where N = number of
#          slides in the lesson — see lesson_slides()),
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


# Activity kinds. "mc" is the default for lessons written before the
# interactive activities existed. Answer-bearing fields must NEVER reach
# a student: public_question() strips them for every payload.
ANSWER_KEYS = {"answer", "answer_text", "answer_map", "correct_pairs"}
KIND_LABELS = {
    "mc": "Multiple choice",
    "type": "Typing",
    "drag": "Drag & drop",
    "match": "Matching",
}


def question_kind(q):
    return q.get("kind", "mc")


def public_question(q):
    """The student-safe form of one activity: everything the student
    needs to play it, with every answer field removed."""
    return {k: v for k, v in q.items() if k not in ANSWER_KEYS}


def public_lesson(lesson):
    """The student-safe form of a whole lesson: no 'say' scripts, no
    'prompts', and no answer field on any activity."""
    safe = {k: v for k, v in lesson.items() if k not in ("prompts", "say")}
    safe["questions"] = [public_question(q) for q in lesson["questions"]]
    return safe


def split_sentences(text):
    """Same sentence split the student page used for teach panels."""
    parts = re.split(r"(?<=[.!?])\s+", str(text).strip())
    return [p.strip() for p in parts if p.strip()]


def lesson_slides(lesson):
    """The full slide sequence of a lesson, in teaching order. The
    teacher releases these ONE AT A TIME in class mode; students only
    ever see the currently released slide."""
    slides = []
    opener = lesson.get("opener") or []
    for i in range(len(opener)):
        slides.append({"kind": "opener", "index": i})
    if opener:
        slides.append({"kind": "connect"})
    if lesson.get("passage"):
        slides.append({"kind": "passage"})
    for i in range(len(split_sentences(lesson["teach"]))):
        slides.append({"kind": "teach", "index": i})
    if lesson.get("graphic"):
        slides.append({"kind": "graphic"})
    slides.append({"kind": "example"})
    for qi in range(len(lesson["questions"])):
        slides.append({"kind": "question", "index": qi})
    return slides


def slide_label(lesson, slides, idx):
    if idx < 0:
        return "Not started"
    if idx >= len(slides):
        return "Finished"
    sl = slides[idx]
    kind = sl["kind"]
    if kind == "opener":
        return f"Opener question {sl['index'] + 1} of {len(lesson.get('opener') or [])}"
    if kind == "connect":
        return "Your guesses — the reveal"
    if kind == "passage":
        return "The passage"
    if kind == "teach":
        n = len(split_sentences(lesson["teach"]))
        return f"Teach {sl['index'] + 1} of {n}"
    if kind == "graphic":
        return "The picture"
    if kind == "example":
        return "The example"
    if kind == "question":
        base = f"Question {sl['index'] + 1} of {len(lesson['questions'])}"
        qkind = question_kind(lesson["questions"][sl["index"]])
        if qkind != "mc":
            base += f" — {KIND_LABELS.get(qkind, qkind)}"
        return base
    return kind


def class_phase(cls, lesson):
    """Derived phase for display/compat: lobby | teach | question | done."""
    idx = cls["slide"]
    if idx < 0:
        return "lobby"
    slides = lesson_slides(lesson)
    if idx >= len(slides):
        return "done"
    return "question" if slides[idx]["kind"] == "question" else "teach"


def class_current_q(cls, lesson):
    """Index of the current question slide, or -1 when not on one."""
    idx = cls["slide"]
    slides = lesson_slides(lesson)
    if 0 <= idx < len(slides) and slides[idx]["kind"] == "question":
        return slides[idx]["index"]
    return -1


def slide_say(lesson, slide):
    """The 'Say this' script step for one slide, chosen from the
    lesson's say scripts (opener / teach steps / per-question / closing)."""
    s = lesson.get("say") or {}
    steps = s.get("teach", [])
    kind = slide["kind"]

    def step(i, fallback_label):
        if 0 <= i < len(steps):
            return {"label": steps[i]["label"] + " — say this",
                    "lines": steps[i]["lines"]}
        return {"label": fallback_label, "lines": []}

    if kind in ("opener", "connect"):
        return {"label": "Opening — say this", "lines": s.get("opener", [])}
    if kind == "passage":
        return step(0, "The passage — say this")
    if kind == "teach":
        # Reading lessons: teach steps are [passage, words, example];
        # other lessons: [idea, picture, example].
        return step(1 if lesson.get("passage") else 0, "Teach — say this")
    if kind == "graphic":
        return step(1, "The picture — say this")
    if kind == "example":
        if steps:
            return {"label": steps[-1]["label"] + " — say this",
                    "lines": steps[-1]["lines"]}
        return {"label": "The example — say this", "lines": []}
    if kind == "question":
        qs = s.get("questions", [])
        qi = slide["index"]
        lines = list(qs[qi]) if 0 <= qi < len(qs) else []
        if lesson.get("passage"):
            # The students can see the story on their question slide, so
            # remind the teacher to point them at it.
            lines.append("Point to the story panel at the top of their "
                         "screen — the answer is right there in the "
                         "passage. Say: 'Look back at the story and "
                         "find it!'")
        kind_label = KIND_LABELS.get(
            question_kind(lesson["questions"][qi]), "Question")
        return {"label": f"Question {qi + 1} — {kind_label} — say this",
                "lines": lines}
    return {"label": "", "lines": []}


def current_say(cls, lesson):
    """Teacher-only word-for-word 'Say this' script for the CURRENT
    slide: the opening script in the lobby, the current slide's script
    while the lesson runs (it follows the teacher forward AND back),
    and the closing script when the class is done. Only ever included
    in the teacher board payload — never in any student-facing
    response."""
    s = lesson.get("say") or {}
    slides = lesson_slides(lesson)
    idx = cls["slide"]
    if idx < 0:
        if s.get("opener"):
            return [{"label": "Opening — say this", "lines": s["opener"]}]
        return []
    if idx >= len(slides):
        if s.get("closing"):
            return [{"label": "Closing — say this", "lines": s["closing"]}]
        return []
    return [slide_say(lesson, slides[idx])]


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


def question_stats(cls, lesson, qi):
    """How the whole class is doing on ONE activity: how many tried it,
    finished it, and got it first try. The teacher board shows this for
    the activity on the currently released slide."""
    students = list(cls["students"].values())
    attempted = sum(1 for st in students if qi in st["per_q"])
    done = sum(1 for st in students
               if st["per_q"].get(qi, {}).get("done"))
    first = sum(1 for st in students
                if st["per_q"].get(qi, {}).get("first_correct"))
    return {
        "index": qi,
        "kind": question_kind(lesson["questions"][qi]),
        "kind_label": KIND_LABELS.get(
            question_kind(lesson["questions"][qi]), "Question"),
        "q": lesson["questions"][qi]["q"],
        "students": len(students),
        "attempted": attempted,
        "done": done,
        "first_try": first,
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
            # Full lesson — used by solo practice only. The teacher
            # 'say' scripts are teacher-only, and every activity's
            # answer fields are never sent to a student client, so
            # strip them here just like the class state does.
            return self.send_json({"lesson": public_lesson(lesson)})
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
                    "slide": -1,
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
                total_slides = len(lesson_slides(lesson))
                # The TEACHER alone advances the lesson, one slide at a
                # time. Stepping back or forward again never touches
                # recorded answers: a student who already answered keeps
                # that result (the answer endpoint returns "already" for
                # them), while a student who has not answered yet can
                # answer while the question slide is re-shown.
                if action == "show_lesson":
                    if cls["slide"] < 0:
                        cls["slide"] = 0
                elif action in ("next_slide", "release"):
                    if cls["slide"] < total_slides:
                        cls["slide"] += 1
                elif action in ("prev_slide", "back"):
                    if cls["slide"] > 0:
                        cls["slide"] -= 1
                elif action == "end":
                    del CLASSES[code]
                    return self.send_json({"ok": True, "ended": True})
                else:
                    return self.send_json({"error": "unknown action"}, 400)
            return self.send_json({"ok": True, "slide": cls["slide"],
                                   "phase": class_phase(cls, lesson),
                                   "current_q": class_current_q(cls, lesson)})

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
            with LOCK:
                cls = CLASSES.get(code)
                if not cls:
                    return self.send_json({"error": "no such class"}, 404)
                st = cls["students"].get(sid)
                if st is None:
                    return self.send_json({"error": "student not in class"}, 403)
                # Server-side gate: only the activity on the slide the
                # teacher has currently released can be answered. A
                # student can never fetch or answer a later activity
                # early — there is no endpoint that returns one.
                lesson = LESSON_BY_ID[cls["lesson_id"]]
                slides = lesson_slides(lesson)
                idx = cls["slide"]
                if (not (0 <= idx < len(slides))
                        or slides[idx]["kind"] != "question"
                        or slides[idx]["index"] != qi):
                    return self.send_json(
                        {"error": "that question is not open yet"}, 400)
                question = lesson["questions"][qi]
                qkind = question_kind(question)
                rec = st["per_q"].setdefault(
                    qi, {"attempts": 0, "first_correct": False, "done": False})
                if rec["done"]:
                    return self.send_json({"ok": True, "correct": True,
                                           "already": True,
                                           "explain": question["explain"]})
                # Validate the answer for this activity kind. A malformed
                # or incomplete submission is rejected WITHOUT counting
                # as an attempt — only a real try counts.
                correct = False
                extra = {}
                if qkind == "mc":
                    choice = body.get("choice")
                    if not isinstance(choice, int) or not (
                            0 <= choice < len(question["options"])):
                        return self.send_json({"error": "bad choice"}, 400)
                    correct = choice == question["answer"]
                elif qkind == "type":
                    text = body.get("text")
                    if not isinstance(text, str):
                        return self.send_json({"error": "bad text"}, 400)
                    # Spelling is checked case-insensitively; extra
                    # spaces do not count against a young speller.
                    correct = (text.strip().lower()
                               == question["answer_text"].strip().lower())
                elif qkind == "drag":
                    placement = body.get("placement")
                    if question.get("mode") == "letters":
                        want = question["answer_text"].lower()
                        if (not isinstance(placement, list)
                                or len(placement) != len(want)
                                or any(not isinstance(x, str)
                                       or len(x) != 1 for x in placement)
                                or sorted(x.lower() for x in placement)
                                != sorted(t.lower()
                                          for t in question["tiles"])):
                            return self.send_json(
                                {"error": "bad placement"}, 400)
                        joined = "".join(placement).lower()
                        correct = joined == want
                        extra["correct_count"] = sum(
                            1 for a, b in zip(joined, want) if a == b)
                        extra["total"] = len(want)
                    else:  # word-picture: tile -> target id
                        amap = question["answer_map"]
                        if (not isinstance(placement, dict)
                                or set(placement) != set(amap)):
                            return self.send_json(
                                {"error": "bad placement"}, 400)
                        correct = all(placement[k] == v
                                      for k, v in amap.items())
                        extra["correct_count"] = sum(
                            1 for k, v in amap.items()
                            if placement.get(k) == v)
                        extra["total"] = len(amap)
                elif qkind == "match":
                    pairs = body.get("pairs")
                    want = {tuple(p) for p in question["correct_pairs"]}
                    left_ids = {it["id"] for it in question["left"]}
                    right_ids = {it["id"] for it in question["right"]}
                    if (not isinstance(pairs, list)
                            or len(pairs) != len(want)
                            or any(not isinstance(p, list) or len(p) != 2
                                   or not all(isinstance(x, str) for x in p)
                                   for p in pairs)
                            or {p[0] for p in pairs} != left_ids
                            or {p[1] for p in pairs} != right_ids):
                        return self.send_json({"error": "bad pairs"}, 400)
                    got = {tuple(p) for p in pairs}
                    correct = got == want
                    extra["correct_count"] = len(got & want)
                    extra["total"] = len(want)
                else:
                    return self.send_json({"error": "unknown activity"}, 400)
                rec["attempts"] += 1
                if correct:
                    rec["done"] = True
                    rec["first_correct"] = rec["attempts"] == 1
                return self.send_json({
                    "ok": True,
                    "correct": correct,
                    "explain": question["explain"] if correct else "",
                    "attempts": rec["attempts"],
                    **extra,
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
            slides = lesson_slides(lesson)
            current_activity = None
            cq = class_current_q(cls, lesson)
            if cq >= 0:
                current_activity = question_stats(cls, lesson, cq)
            return self.send_json({
                "code": code,
                "lesson_title": lesson["title"],
                "phase": class_phase(cls, lesson),
                "current_q": cq,
                "total_questions": len(lesson["questions"]),
                "slide": cls["slide"],
                "total_slides": len(slides),
                "slide_label": slide_label(lesson, slides, cls["slide"]),
                "students": students,
                "current_activity": current_activity,
                "say": current_say(cls, lesson),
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
            slides = lesson_slides(lesson)
            idx = cls["slide"]
            phase = class_phase(cls, lesson)
            # Students receive ONLY the slide the teacher has currently
            # released — never later teach content, never later
            # questions, and never the teacher's "say" scripts.
            out = {
                "phase": phase,
                "lesson_title": lesson["title"],
                "zoom": cls["zoom"],
                "total_questions": len(lesson["questions"]),
                "current_q": class_current_q(cls, lesson),
                "slide": idx,
                "total_slides": len(slides),
                "slide_kind": None,
                "my_stats": student_stats(cls, st),
            }
            if 0 <= idx < len(slides):
                slide = slides[idx]
                out["slide_kind"] = slide["kind"]
                kind = slide["kind"]
                if kind == "opener":
                    out["opener_item"] = lesson["opener"][slide["index"]]
                    out["opener_index"] = slide["index"]
                elif kind == "passage":
                    out["passage"] = lesson["passage"]
                    if lesson.get("passage_graphic"):
                        out["passage_graphic"] = lesson["passage_graphic"]
                elif kind == "teach":
                    sentences = split_sentences(lesson["teach"])
                    out["teach_item"] = sentences[slide["index"]]
                elif kind == "graphic":
                    out["graphic"] = lesson["graphic"]
                elif kind == "example":
                    out["example"] = lesson["example"]
                elif kind == "question":
                    qi = slide["index"]
                    q = lesson["questions"][qi]
                    rec = st["per_q"].get(qi, {"attempts": 0, "done": False})
                    # Student-safe activity: no answer fields of any kind.
                    pq = public_question(q)
                    pq["index"] = qi
                    pq["my_attempts"] = rec["attempts"]
                    pq["my_done"] = rec["done"]
                    pq["explain"] = q["explain"] if rec["done"] else ""
                    out["question"] = pq
                    if lesson.get("fact"):
                        out["fact"] = lesson["fact"]
                    # Reading lessons: the passage (text + scene picture)
                    # stays on screen as a reference while the student
                    # works through every question. Reference only — it
                    # carries no controls and no later questions or
                    # answers.
                    if lesson.get("passage"):
                        out["passage_ref"] = {
                            "passage": lesson["passage"],
                            "graphic": lesson.get("passage_graphic", ""),
                        }
            if phase == "done":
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
