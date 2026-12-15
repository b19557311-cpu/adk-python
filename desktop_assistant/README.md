# Desktop Assistant — ADK agent

A local desktop assistant built with the [Google Agent Development Kit](https://github.com/google/adk-python).
It can **see your screen** (screenshots go straight into Gemini's context), **draw**
(annotate screenshots with arrows/boxes, or sketch on a canvas), and **take action**
(mouse clicks, drags, typing, hotkeys, scrolling, launching apps, shell commands).

## Files

| File | Purpose |
|---|---|
| `agent.py` | `root_agent` — an `LlmAgent` on `gemini-2.5-flash` with the look→plan→act→verify loop and safety rules baked into the instruction |
| `tools.py` | 15 function tools: sensing (`take_screenshot`, `get_system_info`, clipboard), acting (`click_at`, `drag`, `type_text`, `press_keys`, `scroll`, `open_application`, `run_shell_command`), drawing (`annotate_screen`, `draw_on_canvas`, …) |
| `.env` | API key config — **edit before first run** |

## Setup

```bash
pip install google-adk pillow pyautogui pyperclip   # pyautogui optional on headless boxes
```

Get a free key at https://aistudio.google.com/apikey and put it in `desktop_assistant/.env`:

```
GOOGLE_GENAI_USE_VERTEXAI=FALSE
GEMINI_API_KEY=AIza...
```

## Run

From the directory **above** `desktop_assistant/`:

```bash
adk run desktop_assistant   # terminal chat
adk web                     # dev UI in browser — best for seeing image round-trips
```

Try: *“Take a screenshot and tell me what's open”* · *“Circle the recycle taskbar icon in red and show me”* · *“Open the calculator and compute 23*47”*

## Notes & limits

- **Run it on the actual desktop machine.** In this sandbox there is no display (`DISPLAY` empty), so `take_screenshot`/mouse tools return graceful errors; the drawing tools still work because they use Pillow directly. On Windows/macOS everything works out of the box; on Linux you need an X11 session.
- Screenshots are downscaled to ≤1920px JPEG before being sent to the model; originals are saved to `~/DesktopAssistant/`.
- The agent is instructed to ask for confirmation before destructive actions — but `run_shell_command` is powerful; review its actions in `adk web` while you're getting trust calibrated.
- To upgrade perception→action accuracy later, swap the model to `gemini-2.5-pro`, or add a dedicated vision sub-agent via ADK's multi-agent hierarchy.
