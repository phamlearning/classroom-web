"""Graphic coverage check (Dec 7 2026, "more graphics" passes 1+2).

Walks EVERY slide of EVERY lesson through the real server twice —
once as the teacher board payload, once as a joined student's state
payload — and asserts the graphic channel model:

  * passage slides render the lesson's passage_graphic;
  * picture (graphic) slides render the lesson's graphic;
  * question slides render q.graphic, non-empty — EXCEPT the
    documented no-graphic questions in EXCEPTIONS below;
  * opener / connect / teach / example slides render their
    slide-level `graphic` (pass 2: opener items carry their own
    scene beside Buzzy; connect / teach / example slides carry one
    graphic each via connect_graphic / teach_graphics /
    example_graphic in lessons.json, served as slide_view.graphic).

So EVERY slide of every lesson must render a non-empty graphic,
with the ONLY exceptions being the question slides below.

EXCEPTIONS (question slides with no graphic, by design):
  * g3-writing-1 was expanded to the full 60-minute standard on
    Dec 23, 2026 (Grade 3 program build): every question now
    carries a graphic, so its old exception was removed.
  * read-1-interactive Q3, Q5 — drag-letters activities: neither
    client renders q.graphic for drag activities;
  * read-1-interactive Q7 — sentence match: same, text-only.

Also asserts the student payload never contains a "say" key and
that the student graphic (when present) is byte-identical to the
teacher's. Prints per-lesson coverage before (graphics_before.json)
vs after (this run). Exit code 1 on any failure.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
PORT = 8796
URL = f"http://127.0.0.1:{PORT}"

EXCEPTIONS = {("read-1-interactive", q) for q in (3, 5, 7)}

fails = []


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
    """Mirror of server.py's split_sentences (teach is ONE string
    in lessons.json; the server splits it into one slide per
    sentence)."""
    import re
    parts = re.split(r"(?<=[.!?])\s+", str(text).strip())
    return [p.strip() for p in parts if p.strip()]


def expected_slides(lesson):
    """(slide_type, graphic_expected_bool, ref) in server order —
    mirrors server.py's lesson_slides() exactly: opener slides,
    a connect slide iff there are openers, the passage, one teach
    slide per sentence of the teach string, the picture slide,
    an example slide (always), then the questions."""
    out = []
    opener = lesson.get("opener") or []
    for _ in opener:
        out.append(("opener", True, None))
    if opener:
        out.append(("connect", True, None))
    if lesson.get("passage"):
        out.append(("passage", bool(lesson.get("passage_graphic")), None))
    for _ in split_sentences(lesson.get("teach") or ""):
        out.append(("teach", True, None))
    if lesson.get("graphic"):
        out.append(("graphic", bool(lesson.get("graphic")), None))
    out.append(("example", True, None))
    if lesson.get("video"):
        # "Watch together" video slide (Dec 22, 2026): the server
        # serves the Buzzy-TV graphic on it like every other slide.
        out.append(("video", True, None))
    for i, _q in enumerate(lesson.get("questions") or []):
        out.append(("question",
                    (lesson["id"], i + 1) not in EXCEPTIONS, i + 1))
    return out


def has_say_key(obj):
    if isinstance(obj, dict):
        return "say" in obj or any(has_say_key(v) for v in obj.values())
    if isinstance(obj, list):
        return any(has_say_key(v) for v in obj)
    return False


def main():
    data = json.load(open(os.path.join(BASE, "lessons.json"),
                          encoding="utf-8"))
    before = {}
    bpath = os.path.join(BASE, "graphics_before.json")
    if os.path.exists(bpath):
        raw = json.load(open(bpath, encoding="utf-8"))
        for row in raw["lessons"]:
            before[row["id"]] = (row["with"], row["slides"])

    proc = subprocess.Popen([sys.executable, "server.py"], cwd=BASE,
                            env={**os.environ, "PORT": str(PORT)},
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try:
                st, _ = req("GET", "/api/lessons")
                if st == 200:
                    break
            except Exception:
                time.sleep(0.2)
        st, body = req("POST", "/api/teacher/login", {"pin": "1234"})
        assert st == 200 and body.get("ok"), f"login: {st} {body}"
        hdr = {"X-Teacher-Token": body["token"]}

        print(f"{'lesson':<20} {'before':>8} {'after':>8}  questions")
        grand_b = grand_a = grand_t = 0
        for lesson in data["lessons"]:
            lid = lesson["id"]
            exp = expected_slides(lesson)
            st, body = req("POST", "/api/teacher/create",
                           {"lesson_id": lid}, hdr)
            assert st == 200 and body.get("ok"), f"create {lid}"
            code = body["code"]
            st, jb = req("POST", "/api/student/join",
                         {"code": code, "name": "Sam"})
            assert st == 200, f"join {lid}"
            sid = jb["student_id"]

            def board():
                s, b = req("GET", f"/api/teacher/board?code={code}",
                           headers=hdr)
                assert s == 200, f"board {lid}: {s}"
                return b

            def student():
                s, b = req("GET", f"/api/student/state?code={code}"
                           f"&student_id={sid}")
                assert s == 200, f"state {lid}: {s}"
                return b

            def ctrl(action):
                s, b = req("POST", "/api/teacher/control",
                           {"code": code, "action": action}, hdr)
                assert s == 200, f"control {lid}: {s}"
                return b

            ctrl("show_lesson")
            b = board()
            total = b["total_slides"]
            if total != len(exp):
                fails.append(f"{lid}: server has {total} slides, "
                             f"model expects {len(exp)}")
            got = 0
            q_got = q_tot = 0
            def graphic_of_view(view, kind):
                """The graphic a client renders for this view, in
                whichever field the kind uses: passage slides carry
                it as `passage_graphic`, picture slides as
                `graphic`, question slides as q.graphic — except
                drag/match activities, whose pictures ride on the
                targets / right-hand items themselves."""
                if kind == "passage":
                    return view.get("passage_graphic") or ""
                if kind == "question":
                    q = view.get("question") or {}
                    if q.get("graphic"):
                        return q["graphic"]
                    bits = [t.get("graphic") or ""
                            for t in q.get("targets") or []]
                    bits += [t.get("graphic") or ""
                             for t in q.get("right") or []]
                    return "".join(bits)
                return view.get("graphic") or ""

            def graphic_of_board(payload):
                view = payload.get("slide_view") or {}
                return graphic_of_view(view, view.get("kind"))

            def graphic_of_student(payload):
                return graphic_of_view(payload,
                                       payload.get("slide_kind"))

            for idx, (stype, want, ref) in enumerate(exp):
                if idx:
                    ctrl("next_slide")
                    b = board()
                spayload = student()
                bg_ = graphic_of_board(b)
                sg = graphic_of_student(spayload)
                if has_say_key(spayload):
                    fails.append(f"{lid} slide {idx + 1}: say key in "
                                 "student payload")
                if want:
                    if not bg_.strip():
                        fails.append(f"{lid} slide {idx + 1} ({stype}): "
                                     "teacher payload has NO graphic")
                    if sg != bg_:
                        fails.append(f"{lid} slide {idx + 1} ({stype}): "
                                     "student graphic != teacher graphic")
                    else:
                        got += 1
                else:
                    if bg_ or sg:
                        fails.append(f"{lid} slide {idx + 1} ({stype}): "
                                     "graphic present where the channel "
                                     "model says none")
                if stype == "question":
                    q_tot += 1
                    if bg_.strip():
                        q_got += 1
            bw, bt = before.get(lid, (0, len(exp)))
            print(f"{lid:<20} {bw:>4}/{bt:<3} {got:>4}/{len(exp):<3}  "
                  f"{q_got}/{q_tot}")
            grand_b += bw
            grand_a += got
            grand_t += len(exp)
        print(f"{'TOTAL':<20} {grand_b:>4}/{grand_t:<3} "
              f"{grand_a:>4}/{grand_t:<3}")
    finally:
        proc.terminate()

    if fails:
        print(f"\n{len(fails)} FAILURE(S):")
        for f_ in fails[:40]:
            print("  FAIL", f_)
        return 1
    print("\ncoverage check: ALL SLIDES OK in teacher + student payloads")
    return 0


if __name__ == "__main__":
    sys.exit(main())
