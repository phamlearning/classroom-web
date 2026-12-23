#!/usr/bin/env python3
"""Local validation for lesson g3-writing-1 (expanded to the full
60-minute standard Dec 23, 2026 — 20 questions, graphics on every
question): static schema checks,
SVG geometry checks, and a full live class walk against a local server.
Exit 0 only if every check passes."""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET

BASE = os.path.dirname(os.path.abspath(__file__))
PORT = 8791
URL = f"http://127.0.0.1:{PORT}"
PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def req(method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(URL + path, data=data, method=method,
                               headers={"Content-Type": "application/json",
                                        **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def split_sentences(text):
    return [p.strip() for p in re.split(r"(?<=[.!?])\s+", str(text).strip()) if p.strip()]


# ---------------- static checks ----------------
print("== static ==")
data = json.load(open(os.path.join(BASE, "lessons.json"), encoding="utf-8"))
lessons = data["lessons"]
check("at least 20 lessons", len(lessons) >= 20, f"got {len(lessons)}")
orig = json.load(open(os.path.join(BASE, "testdata", "lessons_orig.json"),
                      encoding="utf-8"))["lessons"]
# The Dec 9, 2026 catalogue port reordered lessons.json and added
# subject/grade/topic picker keys to the originals — compare the
# original 18 BY ID on their baseline keys (content unchanged).
BY_ID = {l["id"]: l for l in lessons}
check("original 18 identical to GitHub original",
      all({k: BY_ID.get(o["id"], {}).get(k) for k in o} == o
          for o in orig))
new = BY_ID["g3-writing-1"]
check("new id", new["id"] == "g3-writing-1")
check("new group", new["group"] == "Grade 3 Writing")
check("new title", new["title"] == "Writing 1: Types of Writing")
check("keys match builder lesson shape",
      set(new.keys()) <= {"id", "group", "title", "teach", "example",
                          "questions", "opener", "graphic", "fact", "say",
                          "connect_graphic", "teach_graphics",
                          "example_graphic",
                          "subject", "grade", "topic", "codes", "video"}
      and {"id", "group", "title", "teach", "example", "questions",
           "opener", "graphic", "fact", "say", "teach_graphics",
           "subject", "grade", "topic", "codes"} <= set(new.keys()))
check("no passage/words keys; codes present (2023 Language D2.1)",
      not any(k in new for k in ("passage", "passage_graphic", "words"))
      and new.get("codes") == "D2.1")
check("no audio mechanisms in lesson",
      not re.search(r"speechSynthesis|WebAudio|<audio|listen button|playsound",
                    json.dumps(new), re.I))
# The expanded lesson follows the Grade 1 build's say template
# (build_g1 derive_say), not the old hand-built wording.
_g1 = BY_ID["g1-sci-01"]
check("say wording matches the Grade 1 build template",
      "Read our first guessing question out loud" in json.dumps(new["say"])
      and "Read our first guessing question out loud" in json.dumps(_g1["say"])
      and "eyes on the screen" in json.dumps(new["say"]))

qs = new["questions"]
check("20 questions", len(qs) == 20)
answers_ok = True
for i, q in enumerate(qs):
    if not (q.get("q") and 2 <= len(q["options"]) <= 4
            and 0 <= q["answer"] < len(q["options"]) and q.get("explain")):
        answers_ok = False
        print(f"    bad question {i + 1}")
check("every question well-formed", answers_ok)
check("every question carries a graphic (expanded standard)",
      all(q.get("graphic") for q in qs))
answers = [q["answer"] for q in qs]
check("answer keys spread (no key > 5 times)",
      max(answers.count(a) for a in set(answers)) <= 5, str(answers))

types = ["Descriptive", "Narrative", "Recount", "Explanatory",
         "Persuasive", "Procedural", "Compare", "Friendly letter"]
blob = (new["teach"] + " " + " ".join(
    q["q"] + " " + " ".join(q["options"]) + " " + q["explain"] for q in qs)).lower()
check("all 8 types named", all(t.lower() in blob for t in types))
check("each type tested by >=1 question",
      all(any(t.lower() in (q["q"] + " " + " ".join(q["options"]) + " "
                            + q["explain"]).lower() for q in qs) for t in types))

op = new["opener"]
check("2 opener questions", len(op) == 2)
check("opener: 3 choices + reply each",
      all(len(o["choices"]) == 3 and o.get("reply") for o in op))

say = new["say"]
check("say opener lines", len(say["opener"]) >= 3, str(len(say["opener"])))
check("say teach = 3 steps",
      [s["label"] for s in say["teach"]] ==
      ["Step 1 — Teach the idea", "Step 2 — Look at the picture",
       "Step 3 — Work the example"])
check("say questions = 20 x 3 lines",
      len(say["questions"]) == 20 and all(len(s) == 3 for s in say["questions"]))
check("say closing lines", len(say["closing"]) >= 3)
say_q_ok = True
for i, q in enumerate(qs):
    lines = say["questions"][i]
    correct = q["options"][q["answer"]]
    # reveal line (3rd) must name the correct answer
    if correct.strip("'") not in lines[2] and correct not in lines[2]:
        say_q_ok = False
        print(f"    Q{i + 1} reveal line lacks the answer: {lines[2][:80]}")
check("every say reveal names the real answer", say_q_ok)
check("teach sentences == teach graphics (>= 6)",
      len(split_sentences(new["teach"])) == len(new["teach_graphics"]) >= 6,
      str(len(split_sentences(new["teach"]))))

# ---------------- SVG checks ----------------
print("== svg ==")
NS = "{http://www.w3.org/2000/svg}"


def check_svg(name, svg):
    global PASS, FAIL
    try:
        root = ET.fromstring(svg)
    except Exception as e:
        check(f"{name} parses", False, str(e))
        return
    vb = [float(v) for v in root.get("viewBox").split()]
    _, _, vw, vh = vb
    ok = True
    for el in root.iter():
        tag = el.tag.replace(NS, "")
        for attr, lim in (("x", vw), ("y", vh), ("cx", vw), ("cy", vh)):
            if attr in el.attrib:
                v = float(el.attrib[attr])
                if not (-2 <= v <= lim + 2):
                    ok = False
                    print(f"    {name}: {tag} {attr}={v} outside {lim}")
        for attr, lim in (("width", vw), ("height", vh), ("r", max(vw, vh))):
            if attr in el.attrib:
                v = float(el.attrib[attr])
                if v < 0 or v > lim + 2:
                    ok = False
                    print(f"    {name}: {tag} {attr}={v} outside {lim}")
        if tag == "text" and el.text:
            fs = float(el.attrib.get("font-size", "12"))
            est = len(el.text) * fs * (0.62 if el.attrib.get("font-weight") == "bold" else 0.55)
            x = float(el.attrib.get("x", "0"))
            anchor = el.attrib.get("text-anchor", "start")
            left = x - est / 2 if anchor == "middle" else x if anchor == "start" else x - est
            right = left + est
            if left < -2 or right > vw + 2:
                ok = False
                print(f"    {name}: text '{el.text[:30]}' est. x {left:.0f}..{right:.0f} vs width {vw}")
    check(f"{name} geometry within viewBox", ok)
    check(f"{name} has no external refs",
          "http" not in svg.replace("http://www.w3.org/2000/svg", ""))


check_svg("teach graphic", new["graphic"])
for i, q in enumerate(qs):
    if q.get("graphic"):
        check_svg(f"Q{i + 1} graphic", q["graphic"])

# ---------------- server flow ----------------
print("== live class walk (local server) ==")
env = dict(os.environ)
proc = subprocess.Popen([sys.executable, "server.py"], cwd=BASE,
                        env={**env, "PORT": str(PORT)},
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(50):
        try:
            st, _ = req("GET", "/api/lessons")
            if st == 200:
                break
        except Exception:
            time.sleep(0.2)
    st, body = req("GET", "/api/lessons")
    check("GET /api/lessons 200 + catalogue", st == 200 and len(body["lessons"]) >= 265)
    meta = [l for l in body["lessons"] if l["id"] == "g3-writing-1"]
    check("new lesson listed", len(meta) == 1 and meta[0]["num_questions"] == 20
          and meta[0]["group"] == "Grade 3 Writing")
    st, body = req("GET", "/api/lesson/g3-writing-1")
    check("GET /api/lesson strips say", st == 200 and "say" not in body["lesson"]
          and "prompts" not in body["lesson"])
    check("lesson payload has 20 questions + graphic",
          len(body["lesson"]["questions"]) == 20 and body["lesson"].get("graphic"))

    st, body = req("POST", "/api/teacher/login", {"pin": "1234"})
    check("teacher login", st == 200 and body.get("ok"))
    tok = body["token"]
    hdr = {"X-Teacher-Token": tok}
    st, body = req("POST", "/api/teacher/create", {"lesson_id": "g3-writing-1"}, hdr)
    check("create class", st == 200 and body.get("ok"))
    code = body["code"]
    st, body = req("POST", "/api/student/join", {"code": code, "name": "Test"})
    check("student join", st == 200 and body.get("ok"))
    sid = body["student_id"]

    def state():
        st, b = req("GET", f"/api/student/state?code={code}&student_id={sid}")
        assert st == 200, f"state {st}: {b}"
        return b

    def board():
        st, b = req("GET", f"/api/teacher/board?code={code}", headers=hdr)
        assert st == 200, f"board {st}: {b}"
        return b

    def ctrl(action):
        st, b = req("POST", "/api/teacher/control",
                    {"code": code, "action": action}, hdr)
        assert st == 200, f"control {action} {st}: {b}"
        return b

    n_teach = len(split_sentences(new["teach"]))
    expected_kinds = (["opener"] * len(new["opener"]) + ["connect"]
                      + ["teach"] * n_teach + ["graphic", "example"]
                      + (["video"] if new.get("video") else [])
                      + ["question"] * len(new["questions"]))
    total = len(expected_kinds)
    check("total slides = computed", total == 2 + 1 + n_teach + 2
          + (1 if new.get("video") else 0) + 20, str(total))
    ctrl("show_lesson")
    kinds = []
    leak = False
    fact_on_q = True
    teach_sents = []
    for i in range(total):
        s = state()
        kinds.append(s["slide_kind"])
        raw = json.dumps(s)
        if '"say"' in raw or "prompts" in raw:
            leak = True
            print(f"    say leak on slide {i}")
        if s["slide_kind"] == "question" and not s.get("fact"):
            fact_on_q = False
        if s["slide_kind"] == "teach":
            teach_sents.append(s.get("teach_item", ""))
        if i < total - 1:
            ctrl("next_slide")
    check("slide walk order", kinds == expected_kinds, str(kinds))
    check("no say/prompts in any student payload", not leak)
    check("Buzzy fact on every question slide", fact_on_q)
    check("teach slides = the sentences, one each",
          teach_sents == split_sentences(new["teach"]))
    # answer gating on Q1 (walk back from Q20 to Q1)
    for _ in range(len(new["questions"]) - 1):
        ctrl("prev_slide")
    s = state()
    check("back to Q1", s["slide_kind"] == "question" and s["current_q"] == 0)
    st, b = req("POST", "/api/student/answer",
                {"code": code, "student_id": sid, "q_index": 1, "choice": 1})
    check("answering Q2 while on Q1 rejected", st == 400)
    right = new["questions"][0]["answer"]
    wrong = (right + 1) % len(new["questions"][0]["options"])
    st, b = req("POST", "/api/student/answer",
                {"code": code, "student_id": sid, "q_index": 0, "choice": wrong})
    check("wrong answer on Q1 -> correct False", st == 200 and b.get("correct") is False)
    st, b = req("POST", "/api/student/answer",
                {"code": code, "student_id": sid, "q_index": 0, "choice": right})
    check("right answer on Q1 -> correct True", st == 200 and b.get("correct") is True)
    # teacher board shows current say script
    b = board()
    check("board carries say script for Q1",
          b.get("say") and "eight" in json.dumps(b["say"]))
    check("board slide label Q1", b.get("slide_label") == "Question 1 of 20",
          str(b.get("slide_label")))
    # walk to the end
    for _ in range(len(new["questions"])):
        ctrl("next_slide")
    s = state()
    check("phase done at end", s["phase"] == "done")
    b = board()
    check("board closing script mentions 8 types",
          b.get("say") and "eight types of writing" in json.dumps(b["say"]))
    # end class via API
    st, b = req("POST", "/api/teacher/control",
                {"code": code, "action": "end"}, hdr)
    check("end class via API", st == 200 and b.get("ended") is True)
    st, b = req("GET", f"/api/student/state?code={code}&student_id={sid}")
    check("student state 404 after end", st == 404)
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
