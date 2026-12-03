# Advanced Voting System (Flask + SQLite)

A runnable **educational/demo** voting application with voter accounts, admin tools, elections, candidates, one-ballot-per-account enforcement, election status controls, and results after closing.

## Quick start (Windows)
For the easiest setup, double-click `start_app.bat`. It installs dependencies, starts the server, and opens the app in Chrome.

For a manual setup:
1. Install Python 3.10+.
2. Extract this ZIP and open Command Prompt in the project folder.
3. Create a virtual environment:
   `py -m venv .venv`
4. Activate it:
   `.venv\\Scripts\\activate`
5. Install packages:
   `pip install -r requirements.txt`
6. Set a private, persistent session secret in PowerShell (keep it safe and do not commit it):
   `$env:VOTING_SECRET = (python -c "import secrets; print(secrets.token_hex(32))")`
7. (Optional) Set an initial admin password before the first run; it must be at least 12 characters:
   `$env:VOTING_ADMIN_PASSWORD = "use-a-unique-password-here"`
8. Start:
   `python app.py`
9. Visit http://127.0.0.1:5000

On a new database, the app creates an `admin` user. If `VOTING_ADMIN_PASSWORD` is not set, a random initial password is printed to the server terminal once; save it. The SQLite database is local and excluded from Git.

## Publish a public link with PythonAnywhere
`pythonanywhere_wsgi.py` is the WSGI entry point. The app creates its SQLite database, persistent session secret, and uploads folder beside the project, so keep the project in your PythonAnywhere home directory.

1. Create a PythonAnywhere account and a **Manual configuration** web app using Python 3.10 or newer. The public address will be `https://<your-username>.pythonanywhere.com`.
2. Upload the contents of this folder to `/home/<your-username>/advanced_voting_system` (or clone the project there). Do not upload `.venv`, `.voting_secret`, or a local `voting.db`; a fresh database will be initialized on the hosted app.
3. In a PythonAnywhere Bash console, create a virtual environment and install the dependencies. Replace `3.12` with the Python version selected for the web app:
   ```sh
   cd ~/advanced_voting_system
   python3.12 -m venv ~/.virtualenvs/votesphere
   ~/.virtualenvs/votesphere/bin/pip install -r requirements.txt
   ```
4. On the PythonAnywhere **Web** tab, set the virtualenv path to `/home/<your-username>/.virtualenvs/votesphere`.
5. In the web app's WSGI configuration file, replace its contents with the following, changing `<your-username>` to your PythonAnywhere username:
   ```python
   import sys

   project_dir = "/home/<your-username>/advanced_voting_system"
   if project_dir not in sys.path:
       sys.path.insert(0, project_dir)

   from pythonanywhere_wsgi import application
   ```
6. Save the WSGI file and click **Reload** on the Web tab. Open the public address. On first startup, `admin` is created with a random password; find the one-time password in the web app's **Error log** and save it. Then sign in and create an election.

Keep the account, database, and admin password private. This project is an educational demo, not suitable for real or sensitive elections. PythonAnywhere's plan limits and availability can change; consult its current hosting terms before sharing the public URL.

## First demo workflow
1. Sign in as admin.
2. Create an election in the admin dashboard.
3. Add at least two candidates and optionally upload their party symbols.
4. Optionally set both UTC voting dates, then change election status to **open**.
5. Register another account with a phone number in international format (for example `+15551234567`); voters can sign in with their username or phone number.
6. Vote while the election is open.
7. Close the election in the admin dashboard to publish public results.

## Features
- Hashed passwords (Werkzeug)
- Role-gated admin dashboard
- Election lifecycle: draft / open / closed
- Candidate creation
- UTC voting schedules; scheduled elections reject ballots outside their start/end window
- Voter phone number collection and phone-number sign-in
- Admin can add or update phone numbers for existing voter accounts
- Development-only vote confirmation SMS logging (no messages are sent to phones)
- Candidate party-symbol images, validated and re-encoded as PNG before serving
- Database constraint prevents a second ballot by same account per election
- Transactional ballot insert (`BEGIN IMMEDIATE`)
- Election-specific candidate validation
- Public result tally after close; admin can preview
- Downloadable PDF results after close; admin can also download previews
- CSRF tokens on all state-changing forms
- HttpOnly, SameSite session cookies and security response headers
- A confirmation screen after a ballot is recorded
- Voter activation/deactivation
- Responsive Bootstrap-based interface

## Important limitations
This is a **college project/demo, not a real public-election system**. It does not provide verified identity, secret-ballot unlinkability (the database associates voter and candidate), coercion resistance, independent audits, cryptographic election proofs, SMS delivery, or hardened production operations. SMS confirmations are logged to the application console with the recipient number masked; an SMS provider and credentials must be configured before real text messages can be sent. Don't use it for real elections or sensitive voting.

Before deployment: set a persistent unique `VOTING_SECRET`, set `VOTING_COOKIE_SECURE=1` when serving over HTTPS, disable debug, add login rate limiting, audit access, back up the DB, and obtain security review. CSRF protection is included, but this demo is not production-hardened. For real elections, use a professionally audited election system and formal governance.
