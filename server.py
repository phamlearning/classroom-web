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

import copy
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

# Grade 1 worksheets add-on (Dec 22, 2026): two worksheets (A Practice,
# B Challenge) for each Grade 1 lesson, in printable and online form.
# The data file is an add-on — if it is missing or unreadable the
# classroom runs exactly as before, just without worksheets.
WORKSHEETS_BY_ID = {}
for _ws_name in ("g1-worksheets.json", "g3-worksheets.json"):
    try:
        with open(os.path.join(BASE, "worksheets", _ws_name),
                  "r", encoding="utf-8") as f:
            _ws_data = json.load(f)
        for _e in _ws_data.get("lessons", []):
            WORKSHEETS_BY_ID[_e["lesson_id"]] = _e
    except Exception as _ws_err:  # never let the add-on break the room
        print(f"worksheets not loaded ({_ws_name}): {_ws_err}")

# Teacher login tokens: token -> True
TEACHER_TOKENS = set()

# Classes: code -> {
#   code, lesson_id, zoom,
#   slide (int: -1 = lobby / not started; 0..N-1 = the slide the teacher
#          has currently released; N = finished, where N = number of
#          slides in the lesson — see lesson_slides()),
#   students: { sid: {name, per_q: {qi: {attempts, first_correct, done}},
#                      marks: {stars, good, bad}, seen_seq: int} },
#   boards: {slide_index: [stroke, ...]} — the teacher's marker-board
#          drawings, kept per slide; a stroke is
#          {color, width, points: [[x, y], ...]} with x/y normalized
#          to 0..1 across the slide stage,
#   board_open: bool — students see the board layer only while open,
#   board_rev: int — bumped on every board change so clients can tell
#          when to redraw,
#   events: [{seq, kind, celebration, target}] — celebrations and
#          per-student stars waiting to be shown on student screens;
#          each student receives every event once (seen_seq),
#   event_seq: int — the last event sequence number issued,
#   mark_log: [{student_id, mark}] — every teacher-given star / good /
#          bad mark, in order (the tallies live on each student),
#   ended: bool — set by End class; the class stays readable on the
#          teacher board (final summary) but students can no longer
#          join or poll it.
#   lesson_ids: [lesson_id, ...] — every lesson this class has been
#          switched through, in order (the last one is lesson_id).
#   saved: {lesson_id: {"per_q": {sid: per_q}, "boards": {...}}} —
#          when the teacher switches lesson mid-class, the outgoing
#          lesson's answers and marker boards are parked here and
#          restored if the teacher switches back, so no work is lost.
# }
CLASSES = {}

# Marker-board pen colours the teacher can pick from.
BOARD_COLORS = {"#c0392b", "#1d4e89", "#233044", "#2e7d32", "#e67e22",
                "#8e44ad"}
BOARD_MAX_STROKES = 300        # per slide
BOARD_MAX_POINTS = 1000        # per stroke
# Whole-class celebrations the teacher can send to every screen.
CELEBRATIONS = {"great-job", "applause", "hearts"}
# Teacher-given per-student marks (distinct from answer scores).
MARKS = {"star", "good", "bad"}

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
        "subject": lesson.get("subject", ""),
        "grade": lesson.get("grade", ""),
        "topic": lesson.get("topic", ""),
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


def public_worksheet(entry):
    """The student-safe form of a lesson's worksheets: the full entry
    with every item's 'answer' removed. Students never receive the
    key — the same rule public_lesson() follows for lessons."""
    safe = copy.deepcopy(entry)
    for ws in safe.get("worksheets", []):
        for item in ws.get("items", []):
            item.pop("answer", None)
    return safe


def _norm_answer_text(s):
    return re.sub(r"\s+", " ", str(s).strip().lower()).rstrip(".")


def _simple_answer(answer):
    """A worksheet key that can be auto-checked exactly: a number, a
    word, a short phrase. Longer keys are model/descriptive answers
    (e.g. 'Any number from 41 to 49 with its correct word…') — those
    are self-marked, like draw-or-circle items."""
    a = str(answer)
    return len(a) <= 30 and len(a.split()) <= 3


def _text_answer_equal(given, answer):
    g, a = _norm_answer_text(given), _norm_answer_text(answer)
    if g == a:
        return True
    try:
        return float(g) == float(a)
    except (TypeError, ValueError):
        return False


def worksheet_check(entry, kind, index, response):
    """Check ONE worksheet item server-side (the key never leaves the
    server). Mirrors /api/student/answer semantics: returns
    {"correct": True|False}, or {"correct": None} for items a child
    marks themself (draw-or-circle, and write-ins whose key is a
    model/descriptive answer). Returns None for a malformed request.
    """
    ws = next((w for w in entry.get("worksheets", [])
               if w.get("kind") == kind), None)
    if (ws is None or not isinstance(index, int)
            or isinstance(index, bool)
            or not (0 <= index < len(ws.get("items", [])))):
        return None
    item = ws["items"][index]
    t = item.get("type")
    if t == "draw-or-circle":
        return {"correct": None}
    if t == "multiple-choice":
        if not isinstance(response, str):
            return None
        return {"correct": response == item["answer"]}
    if t in ("write-in", "count-and-write"):
        if not _simple_answer(item["answer"]):
            return {"correct": None}
        if not isinstance(response, str):
            return None
        return {"correct": _text_answer_equal(response, item["answer"])}
    if t == "match":
        if not isinstance(response, list):
            return None
        got = set()
        for p in response:
            if (not isinstance(p, (list, tuple)) or len(p) != 2
                    or not all(isinstance(x, str) for x in p)):
                return None
            got.add(tuple(p))
        want = {tuple(p) for p in item["pairs"]}
        return {"correct": got == want}
    return None


def split_sentences(text):
    """Same sentence split the student page used for teach panels."""
    parts = re.split(r"(?<=[.!?])\s+", str(text).strip())
    return [p.strip() for p in parts if p.strip()]


# Decorative header graphic for the "Watch together" video slide
# (Dec 22, 2026 — Grade 1 YouTube videos): Buzzy beside a TV with a
# play button, in the same SVG house style as the lesson graphics.
# The slide's real content is the embedded video; this graphic keeps
# the every-slide-has-a-graphic channel model intact.
VIDEO_SLIDE_GRAPHIC = (
    '<svg viewBox="0 0 220 130" xmlns="http://www.w3.org/2000/svg" '
    'role="img" aria-label="Buzzy the Bee with a video screen">'
    '<line x1="85" y1="26" x2="66" y2="8" stroke="#233044" '
    'stroke-width="3" stroke-linecap="round"/>'
    '<line x1="135" y1="26" x2="154" y2="8" stroke="#233044" '
    'stroke-width="3" stroke-linecap="round"/>'
    '<circle cx="64" cy="7" r="4" fill="#f39c12" stroke="#233044" '
    'stroke-width="2"/>'
    '<circle cx="156" cy="7" r="4" fill="#f39c12" stroke="#233044" '
    'stroke-width="2"/>'
    '<rect x="42" y="24" width="136" height="88" rx="10" '
    'fill="#2d9cdb" stroke="#233044" stroke-width="3"/>'
    '<rect x="54" y="36" width="112" height="64" rx="6" fill="#fff6e9"/>'
    '<path d="M98 50 L98 86 L130 68 Z" fill="#e74c3c" stroke="#233044" '
    'stroke-width="3" stroke-linejoin="round"/>'
    '<rect x="96" y="112" width="28" height="6" rx="3" fill="#233044"/>'
    '<circle cx="196" cy="98" r="15" fill="#ffd93b" stroke="#233044" '
    'stroke-width="3"/>'
    '<path d="M188 86 Q192 98 188 110" stroke="#233044" '
    'stroke-width="3" fill="none"/>'
    '<path d="M200 84 Q204 98 200 112" stroke="#233044" '
    'stroke-width="3" fill="none"/>'
    '<ellipse cx="188" cy="80" rx="9" ry="5" fill="#ffffff" '
    'opacity="0.85" stroke="#233044" stroke-width="2"/>'
    '<circle cx="192" cy="95" r="2" fill="#233044"/></svg>'
)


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
    if lesson.get("video"):
        # "Watch together" (Dec 22, 2026): one curated YouTube video
        # per Grade 1 lesson, as a reinforcement step AFTER the
        # teaching and the worked example, before the questions.
        slides.append({"kind": "video"})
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
    if kind == "video":
        return "Watch together — the video"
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


# Teacher-only pointers appended to reading-lesson question scripts:
# the students can see the story on their question slide, so the
# teacher is reminded to point them at it. The wording rotates and
# names the question, so consecutive question slides never show the
# identical line (the pre-Dec-7 server appended one fixed sentence to
# all ten). {n} is the 1-based question number.
STORY_POINTERS = [
    "Point to the story panel at the top of their screen — the answer "
    "to question {n} is right there in the passage. Say: 'Look back "
    "at the story and find it!'",
    "For question {n}, the story panel at the top of their screen has "
    "the answer hiding in it. Say: 'Check the story — who can find "
    "the line that helps us?'",
    "Question {n} is a story question: point up at the story panel "
    "and say: 'Read the story again in your head — the answer is "
    "sitting right there.'",
    "Remind them for question {n}: 'The story is still on your "
    "screen — scroll your eyes over it and find the part that "
    "answers me.'",
    "The answer to question {n} lives in the passage at the top of "
    "their screen. Say: 'Point to the words in the story that tell "
    "you — then tap your answer.'",
]


def slide_say(lesson, slide):
    """The 'Say this' script step for ONE slide. The say scripts are
    written as ordered line sequences that follow the slide order, so
    each slide displays its OWN line(s) — the prompt changes every
    time the teacher presses Next:

    - say.opener = [greeting, opener-Q1 line, opener-Q2 line,
      connect/reveal line, transition line(s)...]. The greeting is
      shown in the lobby (see current_say); opener question slide i
      shows line i+1; the connect slide shows the reveal line and
      everything after it.
    - Reading lessons: the passage slide shows teach step 1 whole
      (the read-together step); teach sentence slide i shows line i
      of the words step (one line per sentence, in order); the
      picture slide shows that step's LAST line (the picture line);
      the example slide shows the example step whole.
    - Other lessons: teach sentence slide i shows line i of the idea
      step; the picture slide shows the picture step whole; the
      example slide shows the example step whole. (A few Grade 6
      lessons have fewer idea-step lines than teach sentences — their
      extra slides repeat the step's last line; the say-uniqueness
      test flags exactly those.)
    - Question slides show their own per-question script; reading
      lessons also get a story-panel pointer that varies per
      question (STORY_POINTERS).
    """
    s = lesson.get("say") or {}
    steps = s.get("teach", [])
    kind = slide["kind"]

    def step(i, fallback_label):
        if 0 <= i < len(steps):
            return {"label": steps[i]["label"] + " — say this",
                    "lines": list(steps[i]["lines"])}
        return {"label": fallback_label, "lines": []}

    def step_line(i, line_idx, fallback_label):
        """A single line of teach step i — the line written for this
        slide (clamped to the step's last line)."""
        if 0 <= i < len(steps):
            lines = steps[i].get("lines") or []
            if lines:
                j = max(0, min(line_idx, len(lines) - 1))
                return {"label": steps[i]["label"] + " — say this",
                        "lines": [lines[j]]}
        return {"label": fallback_label, "lines": []}

    if kind == "opener":
        lines = s.get("opener", [])
        j = slide["index"] + 1  # line 0 is the lobby greeting
        return {"label": f"Opening question {slide['index'] + 1}"
                         " — say this",
                "lines": [lines[j]] if j < len(lines) else []}
    if kind == "connect":
        lines = s.get("opener", [])
        start = len(lesson.get("opener") or []) + 1
        return {"label": "Your guesses — the reveal — say this",
                "lines": list(lines[start:])}
    if kind == "passage":
        return step(0, "The passage — say this")
    if kind == "teach":
        # Reading lessons: teach steps are [passage, words, example];
        # other lessons: [idea, picture, example]. Either way the
        # sentence slides walk the step's lines in order.
        return step_line(1 if lesson.get("passage") else 0,
                         slide["index"], "Teach — say this")
    if kind == "graphic":
        if lesson.get("passage") and len(steps) > 1:
            # The words step carries one extra line past the sentence
            # lines — the picture line, written for this slide.
            lines = steps[1].get("lines") or []
            n_sent = len(split_sentences(lesson["teach"]))
            if len(lines) > n_sent:
                return {"label": steps[1]["label"] + " — say this",
                        "lines": [lines[-1]]}
        return step(1, "The picture — say this")
    if kind == "example":
        if steps:
            return {"label": steps[-1]["label"] + " — say this",
                    "lines": list(steps[-1]["lines"])}
        return {"label": "The example — say this", "lines": []}
    if kind == "video":
        # The lesson's own say.video lines (written per lesson, so
        # they name that lesson's video); a generic fallback keeps
        # the card non-empty if a video ever ships without them.
        lines = list(s.get("video") or [])
        if not lines:
            v = lesson.get("video") or {}
            lines = ["Say: 'Now we watch together — eyes on the "
                     "screen and ears listening. This video is "
                     f"called \"{v.get('title', 'our video')}\".'"]
        return {"label": "Watch together — say this", "lines": lines}
    if kind == "question":
        qs = s.get("questions", [])
        qi = slide["index"]
        lines = list(qs[qi]) if 0 <= qi < len(qs) else []
        if lesson.get("passage"):
            lines.append(STORY_POINTERS[qi % len(STORY_POINTERS)]
                         .format(n=qi + 1))
        kind_label = KIND_LABELS.get(
            question_kind(lesson["questions"][qi]), "Question")
        return {"label": f"Question {qi + 1} — {kind_label} — say this",
                "lines": lines}
    return {"label": "", "lines": []}


def current_say(cls, lesson):
    """Teacher-only word-for-word 'Say this' script for the CURRENT
    slide: in the lobby just the opener's greeting line (line 0 of
    the opener sequence — the per-question lines belong to their
    slides), the current slide's own script while the lesson runs
    (it follows the teacher forward AND back), and the closing script
    when the class is done. Only ever included in the teacher board
    payload — never in any student-facing response."""
    s = lesson.get("say") or {}
    slides = lesson_slides(lesson)
    idx = cls["slide"]
    if idx < 0:
        opener = s.get("opener") or []
        if opener:
            return [{"label": "Opening — say this", "lines": [opener[0]]}]
        return []
    if idx >= len(slides):
        if s.get("closing"):
            return [{"label": "Closing — say this", "lines": s["closing"]}]
        return []
    return [slide_say(lesson, slides[idx])]


def slide_view(lesson, idx):
    """The student-view content of ONE slide (the one at index idx):
    exactly what a student screen renders for the released slide —
    no 'say' scripts, no answer fields, no per-student data. The
    teacher console renders its single teaching screen from this same
    payload, so the teacher sees precisely what the students see.
    Returns None outside the slide range."""
    slides = lesson_slides(lesson)
    if not (0 <= idx < len(slides)):
        return None
    slide = slides[idx]
    kind = slide["kind"]
    out = {"kind": kind}
    if kind == "opener":
        out["opener_item"] = lesson["opener"][slide["index"]]
        out["opener_index"] = slide["index"]
        # Slide graphic (Dec 7 pass 2): every opener item carries its
        # own scene, drawn beside Buzzy by both clients.
        if lesson["opener"][slide["index"]].get("graphic"):
            out["graphic"] = lesson["opener"][slide["index"]]["graphic"]
    elif kind == "connect":
        if lesson.get("connect_graphic"):
            out["graphic"] = lesson["connect_graphic"]
    elif kind == "passage":
        out["passage"] = lesson["passage"]
        if lesson.get("passage_graphic"):
            out["passage_graphic"] = lesson["passage_graphic"]
    elif kind == "teach":
        out["teach_item"] = split_sentences(lesson["teach"])[slide["index"]]
        # One graphic per teach sentence, parallel to the sentences.
        tg = lesson.get("teach_graphics") or []
        if slide["index"] < len(tg) and tg[slide["index"]]:
            out["graphic"] = tg[slide["index"]]
    elif kind == "graphic":
        out["graphic"] = lesson["graphic"]
    elif kind == "example":
        out["example"] = lesson["example"]
        if lesson.get("example_graphic"):
            out["graphic"] = lesson["example_graphic"]
    elif kind == "video":
        # Student-safe video data only (id + display metadata — the
        # clients build the youtube-nocookie embed from the id).
        v = lesson["video"]
        out["video"] = {
            "youtube_id": v["youtube_id"],
            "title": v.get("title", ""),
            "channel": v.get("channel", ""),
            "duration": v.get("duration", ""),
        }
        out["graphic"] = VIDEO_SLIDE_GRAPHIC
    elif kind == "question":
        qi = slide["index"]
        pq = public_question(lesson["questions"][qi])
        pq["index"] = qi
        out["question"] = pq
        if lesson.get("fact"):
            out["fact"] = lesson["fact"]
        # Reading lessons: the passage stays on screen as a reference
        # while students work (reference only — no controls, no later
        # questions, no answers).
        if lesson.get("passage"):
            out["passage_ref"] = {
                "passage": lesson["passage"],
                "graphic": lesson.get("passage_graphic", ""),
            }
    return out


def board_view(cls):
    """The marker-board state for the slide the teacher is currently
    on: whether it is open, its strokes, and a revision counter.
    Students receive this only in their state payload; the teacher
    board carries the same shape so both sides draw the same board."""
    idx = cls["slide"]
    return {
        "open": bool(cls.get("board_open")),
        "slide": idx,
        "strokes": cls.get("boards", {}).get(idx, []),
        "rev": cls.get("board_rev", 0),
    }


def valid_stroke(stroke):
    """One marker stroke as sent by the teacher console:
    {color, width, points: [[x, y], ...]} with normalized 0..1
    coordinates. Anything malformed is rejected whole."""
    if not isinstance(stroke, dict):
        return False
    if stroke.get("color") not in BOARD_COLORS:
        return False
    width = stroke.get("width")
    if not isinstance(width, (int, float)) or not (1 <= width <= 40):
        return False
    points = stroke.get("points")
    if (not isinstance(points, list) or not points
            or len(points) > BOARD_MAX_POINTS):
        return False
    for p in points:
        if (not isinstance(p, list) or len(p) != 2
                or not all(isinstance(v, (int, float)) for v in p)
                or not (0 <= p[0] <= 1) or not (0 <= p[1] <= 1)):
            return False
    return True


def student_stats(cls, st, lesson=None, per_q=None):
    if lesson is None:
        lesson = LESSON_BY_ID[cls["lesson_id"]]
    if per_q is None:
        per_q = st["per_q"]
    total = len(lesson["questions"])
    answered = 0
    first_try = 0
    wrong = 0
    for qi, rec in per_q.items():
        wrong += rec["attempts"] - (1 if rec["done"] else 0)
        if rec["done"]:
            answered += 1
            if rec["first_correct"]:
                first_try += 1
    denom = answered if answered else 0
    score = round(100 * first_try / denom) if denom else 0
    marks = st.get("marks") or {"stars": 0, "good": 0, "bad": 0}
    return {
        "name": st["name"],
        "answered": answered,
        "total_questions": total,
        "first_try_correct": first_try,
        "wrong_picks": wrong,
        "score_pct": score,
        "finished": answered >= total,
        # Teacher-given marks — kept apart from the answer score above.
        "stars": marks["stars"],
        "good_marks": marks["good"],
        "bad_marks": marks["bad"],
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
        if path == "/worksheets/pham-logo.png":
            return self.send_file(os.path.join("worksheets",
                                                "pham-logo.png"),
                                  "image/png")
        if path == "/api/worksheets":
            # Which lessons have worksheets (no answers anywhere in
            # this list — just picker metadata).
            return self.send_json({"worksheets": [
                {"lesson_id": e["lesson_id"], "title": e["title"],
                 "subject": e.get("subject", ""),
                 "topic": e.get("topic", "")}
                for e in WORKSHEETS_BY_ID.values()]})
        if path.startswith("/api/worksheets/"):
            rest = path[len("/api/worksheets/"):]
            public = rest.endswith("/public")
            lid = rest[:-len("/public")] if public else rest
            entry = WORKSHEETS_BY_ID.get(lid)
            if not entry:
                return self.send_json(
                    {"error": "no worksheets for that lesson"}, 404)
            if public:
                return self.send_json(
                    {"worksheets": public_worksheet(entry)})
            # The full entry carries the answer key — teacher only,
            # on the same PIN session as /api/teacher/*.
            if not self.is_teacher():
                return self.send_json(
                    {"error": "teacher login required"}, 403)
            return self.send_json({"worksheets": entry})
        if path == "/api/teacher/board":
            return self.api_board(qs)
        if path == "/api/student/state":
            return self.api_student_state(qs)
        return self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        body = self.read_body()

        if path == "/api/worksheets/check":
            # Students check worksheet answers here; the server holds
            # the key, exactly like /api/student/answer.
            entry = WORKSHEETS_BY_ID.get(body.get("lesson_id", ""))
            if not entry:
                return self.send_json(
                    {"error": "no worksheets for that lesson"}, 404)
            result = worksheet_check(entry, body.get("kind", ""),
                                     body.get("index"),
                                     body.get("response"))
            if result is None:
                return self.send_json({"error": "bad check request"}, 400)
            return self.send_json(result)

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
                # Ended classes are kept only so the teacher can read
                # the final summary; once a new class starts they are
                # no longer needed.
                for old in [c for c, cl in CLASSES.items() if cl.get("ended")]:
                    del CLASSES[old]
                code = new_code()
                CLASSES[code] = {
                    "code": code,
                    "lesson_id": lesson["id"],
                    "zoom": zoom or CONFIG.get("zoom_link", ""),
                    "slide": -1,
                    "students": {},
                    "boards": {},
                    "board_open": False,
                    "board_rev": 0,
                    "events": [],
                    "event_seq": 0,
                    "mark_log": [],
                    "ended": False,
                    "lesson_ids": [lesson["id"]],
                    "saved": {},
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
                before = cls["slide"]
                if action == "switch_lesson":
                    # Move the WHOLE class to a different lesson under
                    # the SAME class code — no end, no new code, no
                    # rejoin. The outgoing lesson's answers and marker
                    # boards are parked in cls["saved"] and restored
                    # if the teacher switches back, so no student's
                    # work is ever lost. Students have no control that
                    # can do this: only this teacher action (or ending
                    # the class) changes the lesson. The class restarts
                    # at the new lesson's first slide; teacher-given
                    # marks and queued celebrations carry over.
                    if cls.get("ended"):
                        return self.send_json(
                            {"error": "class has ended"}, 400)
                    new_lesson = LESSON_BY_ID.get(body.get("lesson_id", ""))
                    if not new_lesson:
                        return self.send_json(
                            {"error": "no such lesson"}, 400)
                    if new_lesson["id"] != cls["lesson_id"]:
                        cls.setdefault("saved", {})[cls["lesson_id"]] = {
                            "per_q": {sid: st["per_q"]
                                      for sid, st in cls["students"].items()},
                            "boards": cls["boards"],
                        }
                        parked = cls["saved"].get(new_lesson["id"])
                        for sid, st in cls["students"].items():
                            st["per_q"] = (parked["per_q"].get(sid, {})
                                           if parked else {})
                        cls["boards"] = parked["boards"] if parked else {}
                        cls["lesson_id"] = new_lesson["id"]
                        cls.setdefault("lesson_ids", []).append(
                            new_lesson["id"])
                    cls["slide"] = 0
                    cls["board_open"] = False
                    cls["board_rev"] = cls.get("board_rev", 0) + 1
                    lesson = new_lesson
                    return self.send_json({
                        "ok": True, "lesson_id": lesson["id"],
                        "slide": cls["slide"],
                        "phase": class_phase(cls, lesson),
                        "current_q": class_current_q(cls, lesson)})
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
                    # The class stops for students (their state polls
                    # 404 and joins are refused) but the record stays
                    # so the teacher board can show the final summary.
                    cls["ended"] = True
                    cls["board_open"] = False
                    return self.send_json({"ok": True, "ended": True})
                else:
                    return self.send_json({"error": "unknown action"}, 400)
                if cls["slide"] != before:
                    # Moving to another slide closes the marker board;
                    # its strokes stay saved on the slide they were
                    # drawn on, ready if the teacher comes back.
                    cls["board_open"] = False
            return self.send_json({"ok": True, "slide": cls["slide"],
                                   "phase": class_phase(cls, lesson),
                                   "current_q": class_current_q(cls, lesson)})

        if path == "/api/teacher/board":
            # The marker board: open/close it over the current slide,
            # or replace the current slide's strokes (the teacher
            # console is the only writer, so replace-all keeps the
            # pen, eraser, undo and clear in one simple operation).
            if not self.is_teacher():
                return self.send_json({"error": "teacher login required"}, 403)
            code = (body.get("code") or "").upper()
            action = body.get("action", "")
            with LOCK:
                cls = CLASSES.get(code)
                if not cls:
                    return self.send_json({"error": "no such class"}, 404)
                if action == "open":
                    if not (0 <= cls["slide"]):
                        return self.send_json(
                            {"error": "open the lesson first"}, 400)
                    cls["board_open"] = True
                elif action == "close":
                    cls["board_open"] = False
                elif action == "set":
                    strokes = body.get("strokes")
                    if (not isinstance(strokes, list)
                            or len(strokes) > BOARD_MAX_STROKES
                            or not all(valid_stroke(s) for s in strokes)):
                        return self.send_json({"error": "bad strokes"}, 400)
                    clean = [{"color": s["color"],
                              "width": s["width"],
                              "points": [[float(p[0]), float(p[1])]
                                         for p in s["points"]]}
                             for s in strokes]
                    cls["boards"][cls["slide"]] = clean
                    cls["board_rev"] += 1
                else:
                    return self.send_json({"error": "unknown action"}, 400)
                if action in ("open", "close"):
                    cls["board_rev"] += 1
            return self.send_json({"ok": True, "board": board_view(cls)})

        if path == "/api/teacher/celebrate":
            # A whole-class celebration: every connected student
            # screen plays the animation once, with a synthesized
            # celebration sound effect in the page (Dec 7, 2026 rule
            # change: sound EFFECTS on, speech/TTS still banned).
            # The server stays silent — it only queues the event.
            if not self.is_teacher():
                return self.send_json({"error": "teacher login required"}, 403)
            code = (body.get("code") or "").upper()
            celebration = body.get("celebration", "")
            if celebration not in CELEBRATIONS:
                return self.send_json({"error": "unknown celebration"}, 400)
            with LOCK:
                cls = CLASSES.get(code)
                if not cls:
                    return self.send_json({"error": "no such class"}, 404)
                cls["event_seq"] += 1
                cls["events"].append({
                    "seq": cls["event_seq"],
                    "kind": "celebration",
                    "celebration": celebration,
                    "target": None,
                })
                cls["events"] = cls["events"][-100:]
            return self.send_json({"ok": True, "seq": cls["event_seq"]})

        if path == "/api/teacher/mark":
            # A teacher-given mark for ONE student: a star (which also
            # plays a star celebration on that student's screen only),
            # a good mark, or a bad mark. Recorded in the class mark
            # log and tallied on the student — separate from the
            # student's answer score.
            if not self.is_teacher():
                return self.send_json({"error": "teacher login required"}, 403)
            code = (body.get("code") or "").upper()
            sid = body.get("student_id", "")
            mark = body.get("mark", "")
            if mark not in MARKS:
                return self.send_json({"error": "unknown mark"}, 400)
            with LOCK:
                cls = CLASSES.get(code)
                if not cls:
                    return self.send_json({"error": "no such class"}, 404)
                st = cls["students"].get(sid)
                if st is None:
                    return self.send_json({"error": "student not in class"}, 404)
                key = {"star": "stars", "good": "good", "bad": "bad"}[mark]
                st["marks"][key] += 1
                cls["mark_log"].append({"student_id": sid, "mark": mark})
                if mark == "star":
                    cls["event_seq"] += 1
                    cls["events"].append({
                        "seq": cls["event_seq"],
                        "kind": "star",
                        "celebration": None,
                        "target": sid,
                    })
                    cls["events"] = cls["events"][-100:]
                stats = student_stats(cls, st)
            return self.send_json({"ok": True, "student": stats})

        if path == "/api/student/join":
            code = (body.get("code") or "").strip().upper()
            name = (body.get("name") or "").strip()
            if not name:
                return self.send_json({"error": "please enter a first name"}, 400)
            with LOCK:
                cls = CLASSES.get(code)
                if not cls or cls.get("ended"):
                    return self.send_json({"error": "that class code was not found"}, 404)
                sid = secrets.token_hex(8)
                cls["students"][sid] = {
                    "name": name[:30],
                    "per_q": {},
                    "marks": {"stars": 0, "good": 0, "bad": 0},
                    "seen_seq": 0,
                }
            return self.send_json({"ok": True, "student_id": sid, "code": code})

        if path == "/api/student/answer":
            code = (body.get("code") or "").strip().upper()
            sid = body.get("student_id", "")
            qi = body.get("q_index")
            with LOCK:
                cls = CLASSES.get(code)
                if not cls or cls.get("ended"):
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
            students = []
            for sid, st in cls["students"].items():
                stats = student_stats(cls, st)
                stats["student_id"] = sid
                students.append(stats)
            students.sort(key=lambda s: s["name"].lower())
            slides = lesson_slides(lesson)
            current_activity = None
            cq = class_current_q(cls, lesson)
            if cq >= 0:
                current_activity = question_stats(cls, lesson, cq)
            # Lessons this class was switched away from earlier, with
            # each student's parked results, so the final summary can
            # show every lesson taught — not just the last one.
            history = []
            for lid, parked in (cls.get("saved") or {}).items():
                if lid == cls["lesson_id"]:
                    continue
                pl = LESSON_BY_ID[lid]
                rows = []
                for sid, st in cls["students"].items():
                    stats = student_stats(
                        cls, st, lesson=pl,
                        per_q=parked["per_q"].get(sid, {}))
                    stats["student_id"] = sid
                    rows.append(stats)
                rows.sort(key=lambda s: s["name"].lower())
                history.append({"lesson_id": lid, "lesson_title": pl["title"],
                                "students": rows})
            return self.send_json({
                "code": code,
                "lesson_id": cls["lesson_id"],
                "lesson_ids": cls.get("lesson_ids", [cls["lesson_id"]]),
                "history": history,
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
                # The single teaching screen: the exact slide content
                # the students see, plus the marker board drawn over
                # it. slide_view carries no answers and no scripts.
                "slide_view": slide_view(lesson, cls["slide"]),
                "board": board_view(cls),
                "ended": bool(cls.get("ended")),
            })

    def api_student_state(self, qs):
        code = (qs.get("code", [""])[0]).upper()
        sid = qs.get("student_id", [""])[0]
        with LOCK:
            cls = CLASSES.get(code)
            if not cls or cls.get("ended"):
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
                "lesson_id": cls["lesson_id"],
                "lesson_title": lesson["title"],
                "zoom": cls["zoom"],
                "total_questions": len(lesson["questions"]),
                "current_q": class_current_q(cls, lesson),
                "slide": idx,
                "total_slides": len(slides),
                "slide_kind": None,
                "my_stats": student_stats(cls, st),
            }
            view = slide_view(lesson, idx)
            if view is not None:
                out["slide_kind"] = view.pop("kind")
                if "question" in view:
                    # Add this student's own progress on the activity:
                    # attempts, done, and the explanation once done.
                    qi = view["question"]["index"]
                    q = lesson["questions"][qi]
                    rec = st["per_q"].get(qi, {"attempts": 0, "done": False})
                    view["question"]["my_attempts"] = rec["attempts"]
                    view["question"]["my_done"] = rec["done"]
                    view["question"]["explain"] = (
                        q["explain"] if rec["done"] else "")
                out.update(view)
            # The marker board: while the teacher has it open, its
            # strokes for THIS slide ride along (view-only — the
            # payload carries drawings, never controls or answers).
            bv = board_view(cls)
            out["board"] = {
                "open": bv["open"],
                "strokes": bv["strokes"] if bv["open"] else [],
                "rev": bv["rev"],
            }
            # Celebrations and stars the teacher sent since this
            # student's last poll: each is delivered exactly once.
            pending = [e for e in cls["events"]
                       if e["seq"] > st["seen_seq"]
                       and (e["target"] is None or e["target"] == sid)]
            if pending:
                st["seen_seq"] = max(st["seen_seq"],
                                      max(e["seq"] for e in pending))
            out["events"] = [{
                "seq": e["seq"],
                "kind": e["kind"],
                "celebration": e["celebration"],
            } for e in pending]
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
