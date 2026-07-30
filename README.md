# Habit Tracker

## Run it in VS Code

1. Open this folder in VS Code (`File > Open Folder...`).
2. Open a terminal (``Ctrl+` ``) and create a virtual environment:

   ```bash
   python3 -m venv venv
   ```

3. Activate it:

   - **macOS/Linux:** `source venv/bin/activate`
   - **Windows (PowerShell):** `venv\Scripts\Activate.ps1`

   If VS Code shows a "Select Interpreter" prompt in the bottom right, pick the one inside `venv`.

4. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

5. (Optional) Make sure the database tables exist — `app.py` already does this automatically on first run, so this step is optional:

   ```bash
   python seed.py
   ```

6. Run the app:

   ```bash
   python app.py
   ```

7. Open **http://127.0.0.1:5000** in your browser, then go to `/register` to create your first account.

## Notes

- Habits are fully user-created now — sign up, go to **Habits**, and add your own with a name, color, and penalty amount (saved together in one step).
- `habits.db` (SQLite) is created automatically in this folder the first time you run the app — it's not included here, so you're starting fresh.
- Change `SECRET_KEY` in `app.py` before deploying anywhere real.

## Important: database reset needed after this update

The habit/sharing model changed shape (habits are now private per-account with
opt-in per-friend sharing, replacing the old shared-habit design). If you have
an existing `habits.db` from before, delete it before running the app again:

```bash
rm habits.db
```

A fresh one will be created automatically the next time you run `python app.py`
or `python seed.py`. You'll need to re-register your accounts and re-add your
habits after this.
