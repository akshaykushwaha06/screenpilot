# ScreenPilot

**A Windows-first AI agent that looks at your screen and does the clicking. One Python file, no framework, MIT.**

![The ScreenPilot bar taking a task, driving a real window, then a dry run that changes nothing, then Stop](app-demo.gif)

One real session, no edits: the bar takes the task, the engine clicks and types in a real window, the same task in dry run changes nothing, and Stop ends a run mid-step.

**Windows, no Python:** [download ScreenPilot.exe](https://github.com/akshaykushwaha06/screenpilot/releases/latest/download/ScreenPilot.exe) (about 53 MB, built by the release workflow on `windows-latest`). Pick a provider in Settings, or choose `demo` to watch it work with no key at all.

> **Before you run it: it looks at your screen.** With a remote vision provider configured (Gemini, OpenAI, or any OpenAI-compatible endpoint), the screenshot leaves your machine and reaches that provider before the approval gate is ever consulted. The gate decides whether an *action* runs; it is not a shield over your screen. The `demo` provider and `--dry-run` send nothing anywhere: no network call, no key, no screenshot leaving the machine. `--window "Notepad"` sends one window instead of your whole desktop, which is the smallest thing this can look at while still working.

![ScreenPilot typing a note and clicking Save in a real window](demo.gif)

The clip above is a real run: ScreenPilot took a screenshot, decided where to click, clicked the note box, typed the sentence, clicked **Save**, and the app wrote the text to a file. No editing, no cuts.

## The desktop app (in progress)

`python app.py` opens a floating, always-on-top bar: a task box, **Start**, **Stop**, a status line that shows the current step, and a **dry run** toggle. It drives the same engine as the command line.

```bash
pip install "PySide6-Essentials>=6.5"     # or: pip install -e ".[app]"
python app.py
```

What is in it today:

- **The bar**: task box, Start, Stop, a status line that shows the current step, a dry run toggle, and a gear for settings.
- **Tray icon** when your desktop has a system tray, with show, hide, settings and quit. With no tray available the bar simply stays on screen and says so.
- **Settings window**: provider, model, API key, base URL, dry run default, show/hide hotkey, and the voice mode. Saved to `~/.screenpilot/config.json` with owner-only permissions, because that file can hold a key.
- **Voice, push to talk**: hold **Talk**, speak, release. The default path sends the audio to Gemini together with the screenshot, so the spoken task and the screen arrive in one request and there is no separate transcription step. The offline path transcribes first with faster-whisper and then runs the normal text path.
- **Typed tasks stay the default and the fallback.** Nothing needs a microphone.

```bash
pip install sounddevice                      # microphone capture, needed for Talk
pip install faster-whisper                   # only for the offline voice path
```

The offline path downloads its Whisper model once, on first use, then works with no network. Voice mode is a setting: `gemini` (default) or `offline`.

The `.exe` is built by a GitHub Actions job on `windows-latest`, because PyInstaller cannot cross-compile a Windows binary from Linux, and it is attached to each tagged release. There is no installer yet, only the single executable.

Honest limit on voice: I built and tested the request shape, and the audio part is verified arriving in the first request with the screenshot, but live microphone capture on Windows is the one thing I could not test myself. There is no microphone in the machine this was built on, so the Talk button is disabled there rather than pretending.

Other computer-use agents are macOS-first or locked to one vendor. ScreenPilot is a small, readable Windows agent you can run today, point at any vision model, and read end to end in one sitting.

## What it does

Give it a task in English or Hinglish. It repeats a simple loop: screenshot, one action, log it, look again.

```bash
python screenpilot.py run "open notepad and type today's date"
python screenpilot.py run "settings me jaake wifi off kar do"
python screenpilot.py run "close the popup and save the file"
```

Actions it can take: `click`, `double_click`, `right_click`, `type`, `press`, `hotkey`, `scroll`, `open`, `wait`, `done`. Nothing else. It cannot run shell commands, delete files, or install anything.

Typing is not limited to Latin text. On Windows, anything the keyboard map does not have, Hindi or Tamil or an accented name, is typed through the OS's own `SendInput`, so `screenpilot run "notepad kholo aur likho नमस्ते"` puts the Devanagari on screen instead of silently dropping it. pyautogui's own `typewrite` walks a fixed key map and drops every character outside it, which is how this used to fail without an error. On Linux the same text goes through `xdotool`; on any other platform ScreenPilot stops and says it cannot, rather than reporting a task it did not finish.

## Only one window

By default the model sees your whole screen. `--window` narrows that to a single app, so nothing else on your desktop is in the picture at all:

```bash
screenpilot run "fill the note and press Save" --window "Notepad"
screenpilot run "search for the next page" --window Chrome --dry-run
```

It finds the first visible window whose title contains that text (case does not matter), captures that window's box, and tells the model that only that window is visible. The coordinates the model gives are inside the window, and ScreenPilot adds the window's position back before anything moves, so clicks land on the right pixel of the real screen.

The honest limit: this captures the screen pixels of the window's box, so a window sitting on top of it shows through, and a window hidden behind another one shows the one in front. It is a smaller picture of your screen, not a separate rendering of the app. If the window is closed or minimised mid-run, the capture fails and the run stops instead of guessing.

## Install

**The easy way:** download [ScreenPilot.exe](https://github.com/akshaykushwaha06/screenpilot/releases/latest/download/ScreenPilot.exe) and run it. No Python, no terminal.

**From source:** Windows 10/11 with Python 3.9 or newer.

```bash
git clone https://github.com/akshaykushwaha06/screenpilot.git
cd screenpilot
pip install -e .
```

Or straight from GitHub:

```bash
pip install "git+https://github.com/akshaykushwaha06/screenpilot.git"
# with the Qt bar:
pip install "screenpilot[app] @ git+https://github.com/akshaykushwaha06/screenpilot.git"
```

Add a key (free tier is enough):

```bash
copy .env.example .env
```

Open `.env` and paste a Gemini key from https://aistudio.google.com/apikey. Then check everything is wired up:

```bash
screenpilot doctor
```

```
ScreenPilot 0.1.7
  platform      : win32 (win)
  python        : 3.12.4
  modules       : PIL=ok, mss=ok, pyautogui=ok, keyboard=missing
  provider      : gemini
  GEMINI_API_KEY: set
  input backend : pyautogui
  screen        : 1920x1080, model sees 1280x720 (scale 1.50)
  stop hotkey   : keyboard module missing, use the top-left corner or Ctrl+C
```

Run a task:

```bash
screenpilot run "open notepad and type hello world"
```

## Try it with no API key

The demo provider replays a fixed plan, so you can watch the whole loop work before you sign up for anything. One command does the lot:

```bash
screenpilot demo
```

It opens a small form, finds that window, clicks the note box, types a sentence, presses **Save**, and tells you where the note went (`demo_output.txt` next to `demo_app.py`). Every click and every keystroke is real; only the decisions are scripted. `screenpilot demo --dry-run` describes the same steps and touches nothing, and `--close-when-done` closes the form at the end.

The form needs one GUI toolkit: tkinter (bundled with Python on Windows and macOS), PySide6 (the same library the bar uses), or GTK on Linux. The scripted clicks are worked out from where the window actually is, so the demo also works on a scaled display or a large monitor.

Or drive it yourself, step by step:

```bash
python demo_app.py                 # a small form window opens
screenpilot run "type a note and click Save" --provider demo --plan examples/demo_plan.json
```

## Dry run first

`--dry-run` shows exactly what it would do and touches nothing: no clicks, no typing, no input library even loaded.

```bash
screenpilot run "open settings and turn off wifi" --dry-run
```

```
ScreenPilot 0.1.7 | provider=gemini | dry_run=True | max_steps=25
[1] would click(187, 150)
[2] would type('ScreenPilot typed this with real clicks')
[3] would click(158, 195)
[4] done: Typed a note and clicked Save
```

## Safety, plainly

An agent that moves your mouse deserves suspicion. The headline is simple: **it shows you what it is about to do, and asks before anything that sends, deletes or pays.**

The gate guards actions, not your screen. With a remote provider, the screenshot has already been sent by the time a gate appears, so the gate cannot take back what the provider has seen. Run it with `demo` or `--dry-run` first, and keep it off screens you would not show a stranger.

- **Risky-action gate.** Before a step that sends, deletes, pays, submits, posts, uploads, signs in, or types anything that looks like a password or card detail, the run pauses. The bar shows the step in one line, why it was flagged, and three choices: Approve, Skip this step, Stop. Nothing happens until you answer. The classification is deliberately conservative: a click with no readable description of its target counts as risky, because a wrong prompt costs a click and a missed one costs your work. "Always approve this app for this session" exists for a long job and is off by default. Every decision goes into the step log. In the terminal the same gate asks `[a]pprove / [s]kip / [x] stop`, and with no terminal to ask in, it stops instead of guessing. `--yes` turns it off, for screens you fully trust.
- **Dry run** shows the plan and does nothing. It never reaches the gate, because nothing is ever executed.
- **Step cap.** `--max-steps` (default 25) ends the run. It cannot loop forever.
- **Readable log.** Every run writes JSONL to `.screenpilot/logs/run-<timestamp>.jsonl`: the task, every action, every rejection, and why it stopped. `screenpilot replay` reads it back as a timeline, or as one self-contained HTML page (`--html run.html`).
- **Stop, always.** Move the mouse to the top-left corner (pyautogui failsafe), press `ctrl+alt+q` or double-tap `Esc` (`pip install keyboard` enables both), press `Ctrl+C`, or create a file named `.screenpilot_stop` in the working directory.
- **Loop guard.** The same action three times in a row ends the run instead of hammering your screen.
- **A provider hiccup does not lose the run.** A `429`, a `5xx`, or a dropped connection is retried up to three times with backoff, and the provider's own `Retry-After` is honoured, so a rate limit halfway through a task does not throw away the steps already done. A bad request (any other `4xx`) is not retried: it would fail the same way and only make you wait.
- **Coordinates are checked** against the screenshot before anything moves, and clamped to the real screen.
- **No secrets in the prompt.** The system prompt tells the model never to type passwords or card numbers. It is a rule, not a guarantee, so still keep it away from your banking apps.
- **No shell action.** There is no `exec` action to reach for.

What it does not have yet: per-app window capture and any kind of sandbox. Run it on a desktop you are happy to watch.

## Known limits

These are the things I could not verify myself, written down so you can weigh them before you run it.

- **Not yet run on a real Windows desktop.** The executable is built and its tests pass on GitHub's `windows-latest` runners, but no one has launched it on an actual Windows machine. If it fails to start for you, that is a bug, not you: open an issue and it gets fixed.
- **Window capture is verified on X11, not yet on Windows.** Under a real (headless) X server the captured image is identical to a crop of the screen at the window's rectangle, and the click offset lands on the window's own corner, both checked end to end. The Windows window lookup has only been unit-tested, so a window that is hidden, on a second monitor or drawn by a game may behave differently than this says.
- **The non-ASCII typing path is untested on a real Windows desktop.** `SendInput` is the OS's own mechanism and its event layout is unit-tested here, but nobody has run Hindi typing on Windows yet. Treat it as built, not proven.
- **Live microphone input is untested.** The push-to-talk request shape is tested with recorded audio and the audio part is verified arriving with the screenshot, but there is no microphone in the machine this was built on. The Talk button disables itself when it finds no input device.
- **Unsigned, and a test build.** The executable has no code signature, so Windows SmartScreen will warn about it, and nobody has run it on a real Windows desktop yet. Treat it as a test build rather than something to install on a machine you care about: the safer first run is a throwaway Windows test VM with no personal accounts, no API keys and no saved logins, using the `demo` provider or a dry run. Signing needs a paid certificate and this project has no budget.
- **Screenshots leave the machine when you use a remote provider.** That happens before the approval gate is consulted. See the warning at the top; `demo` and `--dry-run` send nothing.
- **The model's own judgement is untested against a live key.** Every end-to-end run here used the built-in demo provider or a local stand-in model server. What is verified is the request shape sent to Gemini and to OpenAI-compatible endpoints, not how a real model behaves on your screen.
- **Linux and macOS are development targets.** The input path there is `pyautogui` when it works and `xdotool` otherwise, tested headless. Windows is the platform this is for.
- **The gate reads descriptions, not intentions.** A model that mislabels a button can still get a risky click past the check. The gate raises the cost of a mistake; it does not remove it.

## Reading a run back

Every run writes a JSONL log. `screenpilot replay` turns it into the story of what happened, which is the quickest way to answer "what did it actually do on my machine?":

```bash
screenpilot replay                                        # the newest log in .screenpilot/logs
screenpilot replay path/to/run-20270102-120100.jsonl --html run.html
```

The HTML page is one self-contained file: no scripts, no external assets, nothing to install. It shows each step, every approval decision, every rejected reply, and the reason the run ended.

What it does not have yet is the pictures: the log records actions and decisions, not the screenshots the model saw. Storing those is on the roadmap.

## Providers

| Provider | Set | Notes |
| --- | --- | --- |
| `gemini` | `GEMINI_API_KEY` | Default. Free tier, vision capable. |
| `openai` | `OPENAI_API_KEY`, optional `SCREENPILOT_OPENAI_BASE` | Any OpenAI-compatible endpoint: OpenAI, Groq, OpenRouter, vLLM, LM Studio. |
| `ollama` | `SCREENPILOT_OPENAI_BASE=http://localhost:11434/v1` | Local models, e.g. `ollama pull llava`. Nothing leaves your machine except the screenshots you send locally. |
| `demo` | nothing | Replays a plan file. For testing and recording. |

```bash
screenpilot run "open notepad and type hello" --provider ollama --model llava
```

Model ids change fast. `--model` or `SCREENPILOT_MODEL` sets whichever id your provider currently serves.

## How it works

```
capture screen (mss / PIL / scrot)
      |
resize to 1280px wide  ->  model sees this, and gives coordinates in this space
      |
one JSON action per turn  ->  validated, coordinates scaled back to real pixels
      |
perform it (pyautogui, or xdotool on Linux)  ->  append to the log
      |
repeat until done, step cap, or stop
```

Everything is in `screenpilot.py`: capture, actions, providers, safety, loop, CLI, and its own test suite.

## Platforms

- **Windows 10/11**: the target. DPI awareness is set at startup so screenshots and click coordinates agree on scaled displays.
- **macOS**: works for development. Grant Accessibility and Screen Recording permission to your terminal.
- **Linux**: works on X11 for development. Uses pyautogui when it is usable, otherwise falls back to `xdotool`. Tested headless under Xvfb.

## Tests

```bash
screenpilot selftest
```

71 tests, no GUI and no key needed: action parsing, coordinate scaling, bounds checks, hotkey rules, dry-run doing nothing, loop guard, step cap (including that a real, non-dry run still reports "step limit reached" when it runs out of steps), stop file, the WAV header, that a spoken task travels with the first request only, one test per risky class (send, delete, pay, submit, a secret-looking keystroke), that a plain click is not gated, that a dry run never asks, that approve, skip and stop are all honoured and logged, that a 429 or a 5xx or a dropped connection is retried while a 400 is not, that the provider's `Retry-After` is honoured, that two runs in the same second never share one log file, that Hindi text turns into the right `SendInput` events (with a real Enter for a newline and a surrogate pair for an emoji), that the Windows input layout is the Windows one, that Latin text still takes the fast key map, that a platform with no Unicode path refuses instead of dropping the text, that a window title matches the way the flag promises, that a window capture keeps its origin so clicks land inside the window and never outside the screen, that a window that is not there is an error with the title in it, that the scripted demo plan follows the window's real position (and halves on a scaled display), passes the gate and validates, that a demo whose window never opens says so instead of clicking into nothing, that a finished run's log reads back as a timeline and as an HTML page, that the page escapes whatever the model said instead of letting it into the markup, that a half-written last line does not break the read, that the newest log is picked by write time rather than by name, and (when PySide6 is installed) that the demo form's own widgets sit exactly where the scripted plan clicks, and the exact request shape sent to Gemini and to OpenAI-compatible endpoints. All passing.

## Releasing

Releases are built by GitHub Actions, never by hand:

1. Bump the version in `screenpilot.py` and `pyproject.toml`.
2. Actions -> **release** -> **Run workflow**, with the tag (`v0.1.7`), a title, and the notes in markdown.
3. The run builds `ScreenPilot.exe` on `windows-latest`, creates the release as a **draft** with the exe already attached, and only then publishes it. That order matters: the download link in this README points at the latest release, and nobody should click it while the release exists without its exe.

Pushing a `v*` tag runs the same job with the tag's name as the title.

## Why another agent

Freefall (https://github.com/walidboulanouar/freefall) is a lovely macOS voice-and-screen agent, and its open issue #63 asks for Windows and Linux clients. That is the gap this fills, in the smallest honest way: one file, no framework, no native build step, Windows first, and a dry-run mode you can trust before you let it touch your mouse.

Where we differ today, stated as fact: Freefall is macOS only and its Windows support is still pending, while ScreenPilot runs on Windows now, with the approval gate built in from the first release. Freefall's own release notes put the promise well, "shows you what it is about to do, and asks before anything that sends, deletes or pays", and that promise belongs in every agent, not one.

ScreenPilot is not a Freefall client, not affiliated with it, and does not speak its protocol. It is a separate, small agent with the same idea: the model looks, the program acts, and the human can stop it.

## Hinglish, for students

Bhai, ye kya hai: ek chhota Python agent jo aapki screen dekhta hai aur mouse-keyboard chala kar kaam karta hai. "Notepad kholo aur likho hello" jaisa task do, wo khud click karta hai.

Pehle bina paisa kharch kiye try karo:

```bash
python demo_app.py
screenpilot run "note likho aur Save dabao" --provider demo --plan examples/demo_plan.json
```

Gemini ka free key https://aistudio.google.com/apikey se milta hai, `.env` me `GEMINI_API_KEY=` ke aage paste kar do. Pehli baar `--dry-run` lagao, wo sirf dikhata hai kya click karta, kuch chhoota nahi. Rukna ho to mouse top-left corner me le jao, ya `Ctrl+C`.

## Roadmap

- Element boxes instead of raw coordinates.
- Replayable traces so a run can be reviewed like a video.
- An installer, and a signed build so SmartScreen stays quiet.

Pull requests are welcome, especially Windows edge cases: multi-monitor, high DPI, UAC prompts.

## Licence

MIT. See [LICENSE](LICENSE).
