# Pham Learning Online Classroom — Website Version

A standalone, public-link version of the Pham Learning Online Classroom.
Students join from any phone, tablet, or computer with a 4-letter class
code; the teacher leads the lesson and controls the pace. Solo practice
is built in too.

Pure Python 3 standard library — no pip installs, no build step, no
external assets or CDNs. Everything is served by one file.

## Files

| File | What it is |
|---|---|
| `server.py` | The whole server: pages, JSON API, in-memory class state |
| `index.html` | Student page: join a class + solo practice |
| `teacher.html` | Teacher console (PIN protected) |
| `lessons.json` | All lesson content (126 lessons) |
| `config.json` | Teacher PIN and saved Zoom link |
| `README.md` | This file |

## Run it

```bash
cd classroom-web
python3 server.py            # port 8765
PORT=8080 python3 server.py  # or pick a port with the PORT env var
```

- Students: `http://<host>:8765/`
- Teacher: `http://<host>:8765/teacher`

## Teacher PIN

Default PIN is **1234**. To change it, edit `teacher_pin` in
`config.json` and restart the server. The Zoom link a teacher pastes
when starting a class is saved into `config.json` automatically and
pre-filled next time.

## How a class runs

1. Teacher signs in at `/teacher`, picks a lesson (Subject → Grade level → Topic → Lesson), optionally pastes a
   Zoom link, and starts the class. The server shows a big 4-letter
   join code.
2. Students open `/`, enter the code and their first name. If a Zoom
   link is set, they get an **Open Zoom** button.
3. Teacher taps **Show the lesson** — students see the teaching text,
   the worked example, and (for reading lessons) the passage.
4. Teacher taps **Release question 1**. Students answer on their own
   screens. Wrong picks are counted and stay counted; a student keeps
   trying until they pick the right answer, then sees "Great job —
   waiting for your teacher…".
5. The teacher board updates about every 2 seconds per student:
   answered count, first-try correct, wrong picks, score %.
6. Teacher taps **Next question** to advance. After the last question,
   **Finish** shows final scores to everyone. **End class** closes the
   code.

Answers to questions the teacher has not released yet are rejected by
the server, not just hidden in the browser.

## Solo practice

From the student home page, anyone can pick any lesson and play it
self-paced — same teach-then-questions format, with an explanation
after each correct answer and 1–3 stars at the end. Stars are saved in
the student's own browser (localStorage). No account, no code.

## Content

- 5 starter reading lessons on the sight words: sun, pig, cat, cup,
  hen, egg, bed, fox (lesson 5 reviews all eight).
- Reading 1 — Interactive (`read-1-interactive`): the same Sun and Cat
  story rebuilt as 10 activities — typing (spell SUN, spell CAT, one
  missing-letter spell), drag & drop (build SUN and CAT from letter
  tiles, drag the words to their pictures) and matching (words to
  pictures, sentence halves from the passage), plus 2 comprehension
  questions. Wrong tries are counted like multiple choice; the teacher
  board shows each activity's kind and how the class is doing on it.
- 3 starter math lessons: adding/subtracting to 20, multiplication as
  groups, place value (tens and ones).
- Grade 6 Math, Unit 1: Number (Ontario 2020, Strand B) — 10 chapters,
  1.1–1.10, each tagged with its expectation code(s), each with teach
  text, a worked example, and 4 multiple-choice questions with
  explanations.
- Grade 3 Writing — Types of Writing: all 8 writing types (Descriptive,
  Narrative, Recount, Explanatory, Persuasive, Procedural/How-to,
  Compare & Contrast, Friendly Letter), with 2 Socratic opener
  questions, a teaching picture, a worked example, and 10 questions.

To add or edit lessons, edit `lessons.json` and restart the server.

## Deploying (notes only — not done yet)

Any host that can run a Python process and expose a port works:

- A VPS or home server: run `python3 server.py` behind a reverse proxy
  (e.g. nginx or Caddy) with HTTPS, and point a domain or subdomain
  (e.g. `class.phamlearning.com`) at it.
- A PaaS (Render, Railway, Fly.io, etc.): start command
  `python3 server.py`, with the platform's `PORT` env var — the server
  already reads `PORT`.

Notes and limits:

- Class state is **in memory only**. Restarting the server ends all
  live classes and forgets teacher logins. That is fine for scheduled
  classes; do not restart mid-class.
- Keep the process running with a supervisor (systemd, pm2, the PaaS
  itself) so it comes back after a reboot.
- Free PaaS tiers may sleep when idle — open the teacher page a minute
  before class so the site is awake.
- Change the teacher PIN before using it publicly.
