# novaverse
my game 

## App idea checker

Open `idea-checker.html` in a browser (or visit `/idea-checker.html` while the local server is running) to evaluate an app idea using a transparent, local-only checklist. Answers are saved in that browser; no account or external API is required. The checker is also linked from the NOVAVERSE start menu.

## Run locally

1. Install Python 3 if it is not already installed.
2. From the repository root, run `py server.py` (or `python server.py`).
3. Open `http://127.0.0.1:8089` in your browser.
4. Stop the server with **Ctrl+C** when finished.

The server runs on this computer only. It creates `users.json` locally when accounts are registered; that generated file is not included in the project.
