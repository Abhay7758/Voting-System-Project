import os, secrets, sqlite3
import re
from io import BytesIO
from datetime import datetime, timezone
from functools import wraps
from flask import Flask, abort, render_template, request, redirect, url_for, session, flash, g, send_file, send_from_directory
from markupsafe import escape
from PIL import Image, UnidentifiedImageError
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from werkzeug.security import generate_password_hash, check_password_hash

APP_SECRET = os.environ.get("VOTING_SECRET")
if not APP_SECRET:
    secret_file = os.path.join(os.path.dirname(__file__), ".voting_secret")
    try:
        with open(secret_file, "r", encoding="ascii") as file:
            APP_SECRET = file.read().strip()
    except FileNotFoundError:
        APP_SECRET = secrets.token_hex(32)
        with open(secret_file, "x", encoding="ascii") as file:
            file.write(APP_SECRET)
    if not APP_SECRET:
        raise RuntimeError("The VOTING_SECRET file is empty.")

app = Flask(__name__)
app.secret_key = APP_SECRET
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("VOTING_COOKIE_SECURE", "").lower() in ("1", "true", "yes"),
)
app.logger.setLevel("INFO")
DB = os.path.join(os.path.dirname(__file__), "voting.db")
UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), "uploads")
MAX_SYMBOL_BYTES = 2 * 1024 * 1024
MAX_SYMBOL_PIXELS = 8_000_000
Image.MAX_IMAGE_PIXELS = MAX_SYMBOL_PIXELS
app.config["MAX_CONTENT_LENGTH"] = 3 * 1024 * 1024

def csrf_token():
    token = session.get("_csrf_token")
    if token is None:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token

@app.context_processor
def inject_csrf_token():
    return {"csrf_token": csrf_token}

@app.before_request
def protect_state_changes():
    if request.method == "POST":
        submitted_token = request.form.get("csrf_token", "")
        expected_token = session.get("_csrf_token", "")
        if not expected_token or not submitted_token or not secrets.compare_digest(submitted_token, expected_token):
            abort(400, description="Invalid or missing security token. Reload the page and try again.")

@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if app.config["SESSION_COOKIE_SECURE"]:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response

def normalize_phone(value):
    phone = re.sub(r"[\s().-]", "", (value or "").strip())
    return phone if re.fullmatch(r"\+[1-9]\d{7,14}", phone) else None

def parse_schedule(form):
    start_text = form.get("opens_at", "").strip()
    end_text = form.get("closes_at", "").strip()
    if bool(start_text) != bool(end_text):
        raise ValueError("Enter both the voting start and end time, or leave both blank.")
    if not start_text:
        return None, None
    try:
        start = datetime.fromisoformat(start_text)
        end = datetime.fromisoformat(end_text)
    except ValueError as exc:
        raise ValueError("Enter valid voting dates and times.") from exc
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    else:
        start = start.astimezone(timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    else:
        end = end.astimezone(timezone.utc)
    if end <= start:
        raise ValueError("Voting must end after it starts.")
    return start.isoformat(), end.isoformat()

def effective_status(election, now=None):
    status = election["status"]
    if status != "open":
        return status
    now = now or datetime.now(timezone.utc)
    start = datetime.fromisoformat(election["opens_at"]) if election["opens_at"] else None
    end = datetime.fromisoformat(election["closes_at"]) if election["closes_at"] else None
    if start and start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end and end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    if start and now < start:
        return "scheduled"
    if end and now >= end:
        return "closed"
    return "open"

def election_view(row):
    election = dict(row)
    election["effective_status"] = effective_status(election)
    return election

def format_utc(value, output_format):
    if not value:
        return ""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime(output_format)

app.jinja_env.filters["utc_input"] = lambda value: format_utc(value, "%Y-%m-%dT%H:%M")
app.jinja_env.filters["utc_display"] = lambda value: format_utc(value, "%b %d, %Y %H:%M UTC")

def prepare_candidate_symbol(upload):
    if not upload or not upload.filename:
        return None
    content = upload.stream.read(MAX_SYMBOL_BYTES + 1)
    if len(content) > MAX_SYMBOL_BYTES:
        raise ValueError("Candidate symbol images must be 2 MB or smaller.")
    try:
        with Image.open(BytesIO(content)) as image:
            if image.format not in ("PNG", "JPEG", "WEBP"):
                raise ValueError("Upload a PNG, JPG, or WebP image.")
            if image.width * image.height > MAX_SYMBOL_PIXELS:
                raise ValueError("The uploaded image dimensions are too large.")
            image.verify()
        with Image.open(BytesIO(content)) as image:
            image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
            output = BytesIO()
            image.save(output, format="PNG", optimize=True)
            return output.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("The uploaded file is not a valid supported image.") from exc

def log_vote_confirmation(phone):
    masked_phone = f"{phone[:3]}{'*' * max(0, len(phone) - 5)}{phone[-2:]}"
    app.logger.info(
        "Development SMS only (not sent): recipient=%s message=%s",
        masked_phone, "Congratulations for vote. Your participation matters!",
    )

def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB, timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db

@app.teardown_appcontext
def close_db(exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()

def init_db():
    conn = sqlite3.connect(DB)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
      password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'voter',
      active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
      phone_number TEXT UNIQUE
    );
    CREATE TABLE IF NOT EXISTS elections(
      id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT DEFAULT '',
      status TEXT NOT NULL DEFAULT 'draft', opens_at TEXT, closes_at TEXT,
      created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS candidates(
      id INTEGER PRIMARY KEY, election_id INTEGER NOT NULL REFERENCES elections(id) ON DELETE CASCADE,
      name TEXT NOT NULL, manifesto TEXT DEFAULT '', symbol_file TEXT
    );
    CREATE TABLE IF NOT EXISTS ballots(
      id INTEGER PRIMARY KEY, election_id INTEGER NOT NULL REFERENCES elections(id),
      voter_id INTEGER NOT NULL REFERENCES users(id), candidate_id INTEGER NOT NULL REFERENCES candidates(id),
      cast_at TEXT NOT NULL, UNIQUE(election_id, voter_id)
    );
    CREATE INDEX IF NOT EXISTS idx_ballots_election ON ballots(election_id);
    """)
    user_columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    if "phone_number" not in user_columns:
        conn.execute("ALTER TABLE users ADD COLUMN phone_number TEXT")
    candidate_columns = {row[1] for row in conn.execute("PRAGMA table_info(candidates)")}
    if "symbol_file" not in candidate_columns:
        conn.execute("ALTER TABLE candidates ADD COLUMN symbol_file TEXT")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone_number ON users(phone_number)")
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    # Create an administrator with either a configured password or a one-time generated password.
    exists = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()
    if not exists:
        admin_password = os.environ.get("VOTING_ADMIN_PASSWORD")
        generated_password = admin_password is None
        if generated_password:
            admin_password = secrets.token_urlsafe(24)
        if len(admin_password) < 12:
            conn.close()
            raise RuntimeError("VOTING_ADMIN_PASSWORD must contain at least 12 characters.")
        conn.execute("INSERT INTO users(username,password_hash,role,created_at) VALUES(?,?,?,?)",
          ("admin", generate_password_hash(admin_password), "admin", datetime.now(timezone.utc).isoformat()))
        if generated_password:
            app.logger.warning("Initial administrator password (save it now): %s", admin_password)
    conn.commit()
    conn.close()

def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            flash("Please sign in first.", "warning")
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapped

def admin_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if session.get("role") != "admin":
            flash("Administrator access required.", "danger")
            return redirect(url_for("index"))
        return fn(*args, **kwargs)
    return wrapped

@app.route("/")
def index():
    rows = db().execute("""
      SELECT e.*, (SELECT COUNT(*) FROM candidates c WHERE c.election_id=e.id) candidate_count
      FROM elections e ORDER BY e.id DESC
    """).fetchall()
    elections = []
    for row in rows:
        election = election_view(row)
        election["filter_status"] = "draft" if election["effective_status"] == "scheduled" else election["effective_status"]
        elections.append(election)
    return render_template("index.html", elections=elections)

@app.route("/register", methods=["GET","POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username","").strip()
        password = request.form.get("password","")
        phone = normalize_phone(request.form.get("phone_number"))
        if len(username) < 3 or len(password) < 10 or not phone:
            flash("Enter a username (3+ characters), a password (10+ characters), and a valid phone number in international format, such as +15551234567.", "danger")
        else:
            try:
                db().execute("INSERT INTO users(username,password_hash,role,created_at,phone_number) VALUES(?,?,?,?,?)",
                    (username, generate_password_hash(password), "voter", datetime.now(timezone.utc).isoformat(), phone))
                db().commit()
                flash("Account created. You can now sign in.", "success")
                return redirect(url_for("login"))
            except sqlite3.IntegrityError:
                flash("That username or phone number is already registered.", "danger")
    return render_template("register.html")

@app.route("/login", methods=["GET","POST"])
def login():
    if request.method == "POST":
        login_id = request.form.get("username","").strip()
        phone = normalize_phone(login_id)
        user = db().execute(
            "SELECT * FROM users WHERE (username=? OR phone_number=?) AND active=1",
            (login_id, phone),
        ).fetchone()
        if user and check_password_hash(user["password_hash"], request.form.get("password","")):
            session.clear()
            session.update(user_id=user["id"], username=user["username"], role=user["role"])
            return redirect(url_for("admin_dashboard" if user["role"]=="admin" else "index"))
        flash("Invalid login or inactive account.", "danger")
    return render_template("login.html")

@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))

@app.route("/election/<int:election_id>")
def election_detail(election_id):
    row = db().execute("SELECT * FROM elections WHERE id=?", (election_id,)).fetchone()
    if not row:
        flash("Election not found.", "danger")
        return redirect(url_for("index"))
    election = election_view(row)
    candidates = db().execute("SELECT * FROM candidates WHERE election_id=? ORDER BY name", (election_id,)).fetchall()
    voted = False
    if session.get("user_id"):
        voted = db().execute("SELECT 1 FROM ballots WHERE election_id=? AND voter_id=?",
                             (election_id, session["user_id"])).fetchone() is not None
    return render_template("election.html", election=election, candidates=candidates, voted=voted)

@app.post("/vote/<int:election_id>")
@login_required
def cast_vote(election_id):
    conn = db()
    election = conn.execute("SELECT * FROM elections WHERE id=?", (election_id,)).fetchone()
    candidate_id = request.form.get("candidate_id", type=int)
    if not election or effective_status(election) != "open":
        flash("This election is not currently within its scheduled voting window.", "danger")
        return redirect(url_for("election_detail", election_id=election_id))
    candidate = conn.execute("SELECT id FROM candidates WHERE id=? AND election_id=?", (candidate_id,election_id)).fetchone()
    if not candidate:
        flash("Please select a valid candidate.", "danger")
        return redirect(url_for("election_detail", election_id=election_id))
    try:
        # UNIQUE(election_id,voter_id) enforces one ballot per voter/election.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO ballots(election_id,voter_id,candidate_id,cast_at) VALUES(?,?,?,?)",
          (election_id, session["user_id"], candidate_id, datetime.now(timezone.utc).isoformat()))
        conn.commit()
        voter = conn.execute("SELECT phone_number FROM users WHERE id=?", (session["user_id"],)).fetchone()
        if voter and voter["phone_number"]:
            log_vote_confirmation(voter["phone_number"])
        return redirect(url_for("vote_success", election_id=election_id))
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("A ballot has already been recorded for your account in this election.", "warning")
    return redirect(url_for("election_detail", election_id=election_id))

@app.get("/vote/<int:election_id>/success")
@login_required
def vote_success(election_id):
    election = db().execute("SELECT * FROM elections WHERE id=?", (election_id,)).fetchone()
    if not election:
        flash("Election not found.", "danger")
        return redirect(url_for("index"))
    voted = db().execute("SELECT 1 FROM ballots WHERE election_id=? AND voter_id=?",
                         (election_id, session["user_id"])).fetchone()
    if not voted:
        return redirect(url_for("election_detail", election_id=election_id))
    return render_template("vote_success.html", election=election)

@app.route("/admin")
@login_required
@admin_required
def admin_dashboard():
    rows = db().execute("""
      SELECT e.*, (SELECT COUNT(*) FROM ballots b WHERE b.election_id=e.id) votes
      FROM elections e ORDER BY e.id DESC
    """).fetchall()
    elections = [election_view(row) for row in rows]
    users = db().execute("SELECT id,username,role,active,phone_number,created_at FROM users ORDER BY id DESC").fetchall()
    return render_template("admin.html", elections=elections, users=users)

@app.post("/admin/election/create")
@login_required
@admin_required
def create_election():
    title = request.form.get("title","").strip()
    description = request.form.get("description","").strip()
    if not title:
        flash("Election title is required.", "danger")
    else:
        try:
            opens_at, closes_at = parse_schedule(request.form)
            db().execute("""INSERT INTO elections(title,description,status,opens_at,closes_at,created_at)
                            VALUES(?,?,?,?,?,?)""",
              (title,description,"draft",opens_at,closes_at,datetime.now(timezone.utc).isoformat()))
            db().commit()
            flash("Election created in draft. Add candidates below.", "success")
        except ValueError as exc:
            flash(str(exc), "danger")
    return redirect(url_for("admin_dashboard"))

@app.post("/admin/election/<int:election_id>/candidate")
@login_required
@admin_required
def add_candidate(election_id):
    name = request.form.get("name","").strip()
    manifesto = request.form.get("manifesto","").strip()
    valid = db().execute("SELECT id FROM elections WHERE id=?", (election_id,)).fetchone()
    if not valid or not name:
        flash("Choose an existing election and enter a candidate name.", "danger")
    else:
        try:
            symbol_data = prepare_candidate_symbol(request.files.get("symbol"))
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("admin_dashboard"))
        symbol_file = f"{secrets.token_hex(16)}.png" if symbol_data else None
        if symbol_data:
            os.makedirs(UPLOAD_FOLDER, exist_ok=True)
            with open(os.path.join(UPLOAD_FOLDER, symbol_file), "xb") as image_file:
                image_file.write(symbol_data)
        try:
            db().execute("INSERT INTO candidates(election_id,name,manifesto,symbol_file) VALUES(?,?,?,?)",
                         (election_id,name,manifesto,symbol_file))
            db().commit()
            flash("Candidate added.", "success")
        except sqlite3.Error:
            if symbol_file:
                os.remove(os.path.join(UPLOAD_FOLDER, symbol_file))
            raise
    return redirect(url_for("admin_dashboard"))

@app.get("/candidate-symbol/<filename>")
def candidate_symbol(filename):
    if not re.fullmatch(r"[a-f0-9]{32}\.png", filename):
        abort(404)
    exists = db().execute("SELECT 1 FROM candidates WHERE symbol_file=?", (filename,)).fetchone()
    if not exists:
        abort(404)
    response = send_from_directory(UPLOAD_FOLDER, filename, mimetype="image/png", max_age=86400)
    response.headers["Content-Disposition"] = "inline"
    return response

@app.post("/admin/election/<int:election_id>/status")
@login_required
@admin_required
def set_status(election_id):
    status = request.form.get("status")
    if status not in ("draft","open","closed"):
        flash("Invalid status.", "danger")
    else:
        try:
            opens_at, closes_at = parse_schedule(request.form)
            election_exists = db().execute("SELECT 1 FROM elections WHERE id=?", (election_id,)).fetchone()
            if not election_exists:
                flash("Election not found.", "danger")
                return redirect(url_for("admin_dashboard"))
            count = db().execute("SELECT COUNT(*) FROM candidates WHERE election_id=?", (election_id,)).fetchone()[0]
            if status == "open" and count < 2:
                flash("Add at least two candidates before opening an election.", "danger")
                return redirect(url_for("admin_dashboard"))
            updated = db().execute(
                "UPDATE elections SET status=?,opens_at=?,closes_at=? WHERE id=?",
                (status,opens_at,closes_at,election_id),
            )
            if updated.rowcount == 0:
                flash("Election not found.", "danger")
            else:
                db().commit()
                flash(f"Election status changed to {status}.", "success")
        except ValueError as exc:
            flash(str(exc), "danger")
    return redirect(url_for("admin_dashboard"))

@app.route("/results/<int:election_id>")
def results(election_id):
    row = db().execute("SELECT * FROM elections WHERE id=?", (election_id,)).fetchone()
    if not row:
        flash("Election not found.", "danger")
        return redirect(url_for("index"))
    election = election_view(row)
    # Keep live vote counts private while voting remains open.
    if election["effective_status"] != "closed" and session.get("role") != "admin":
        flash("Results will be available when the election closes.", "info")
        return redirect(url_for("election_detail", election_id=election_id))
    tally = db().execute("""
      SELECT c.name,c.manifesto,COUNT(b.id) votes FROM candidates c
      LEFT JOIN ballots b ON b.candidate_id=c.id
      WHERE c.election_id=? GROUP BY c.id ORDER BY votes DESC,c.name
    """, (election_id,)).fetchall()
    total = sum(x["votes"] for x in tally)
    return render_template("results.html", election=election, tally=tally, total=total)

@app.get("/results/<int:election_id>/pdf")
def download_results_pdf(election_id):
    row = db().execute("SELECT * FROM elections WHERE id=?", (election_id,)).fetchone()
    if not row:
        flash("Election not found.", "danger")
        return redirect(url_for("index"))
    election = election_view(row)
    if election["effective_status"] != "closed" and session.get("role") != "admin":
        flash("Results will be available when the election closes.", "info")
        return redirect(url_for("election_detail", election_id=election_id))

    tally = db().execute("""
      SELECT c.name,COUNT(b.id) votes FROM candidates c
      LEFT JOIN ballots b ON b.candidate_id=c.id
      WHERE c.election_id=? GROUP BY c.id ORDER BY votes DESC,c.name
    """, (election_id,)).fetchall()
    total = sum(row["votes"] for row in tally)
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="ReportTitle", parent=styles["Title"], fontName="Helvetica-Bold",
                              fontSize=20, leading=25, textColor=colors.HexColor("#17213a"),
                              alignment=TA_LEFT, spaceAfter=8))
    styles.add(ParagraphStyle(name="ReportBody", parent=styles["BodyText"], fontName="Helvetica",
                              fontSize=10, leading=15, textColor=colors.HexColor("#59657d")))
    story = [
        Paragraph("VoteSphere · Final results", styles["ReportBody"]),
        Spacer(1, 10),
        Paragraph(escape(election["title"].encode("latin-1", "replace").decode("latin-1")), styles["ReportTitle"]),
        Paragraph(f"{total} ballot{'s' if total != 1 else ''} recorded · Election #{election_id}", styles["ReportBody"]),
        Spacer(1, 22),
    ]
    rows = [["Candidate", "Votes", "Vote share"]]
    for row in tally:
        percentage = (row["votes"] / total * 100) if total else 0
        name = escape(row["name"].encode("latin-1", "replace").decode("latin-1"))
        rows.append([Paragraph(name, styles["ReportBody"]), str(row["votes"]), f"{percentage:.1f}%"])
    table = Table(rows, colWidths=[4.2 * inch, 1 * inch, 1.1 * inch], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eff1ff")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#394fd1")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 10),
        ("LINEBELOW", (0, 0), (-1, 0), 1, colors.HexColor("#dce1ff")),
        ("LINEBELOW", (0, 1), (-1, -1), .5, colors.HexColor("#e8ebf3")),
    ]))
    story.extend([table, Spacer(1, 24),
                  Paragraph("Generated from ballots stored in this educational demonstration project. "
                            "Not for use as an official election record.", styles["ReportBody"])])
    pdf = BytesIO()
    document = SimpleDocTemplate(pdf, pagesize=letter, rightMargin=.7 * inch, leftMargin=.7 * inch,
                                 topMargin=.7 * inch, bottomMargin=.7 * inch,
                                 title=f"Election {election_id} results")
    document.build(story)
    pdf.seek(0)
    response = send_file(pdf, mimetype="application/pdf", as_attachment=True,
                         download_name=f"election-{election_id}-results.pdf", max_age=0)
    response.headers["Cache-Control"] = "no-store"
    return response

@app.post("/admin/user/<int:user_id>/toggle")
@login_required
@admin_required
def toggle_user(user_id):
    if user_id == session["user_id"]:
        flash("You cannot deactivate your own administrator account.", "danger")
    else:
        db().execute("UPDATE users SET active=1-active WHERE id=? AND role!='admin'", (user_id,))
        db().commit()
        flash("Voter account updated.", "success")
    return redirect(url_for("admin_dashboard"))

@app.post("/admin/user/<int:user_id>/phone")
@login_required
@admin_required
def update_user_phone(user_id):
    phone = normalize_phone(request.form.get("phone_number"))
    if not phone:
        flash("Enter a valid phone number in international format, such as +15551234567.", "danger")
        return redirect(url_for("admin_dashboard"))
    try:
        updated = db().execute(
            "UPDATE users SET phone_number=? WHERE id=? AND role!='admin'",
            (phone, user_id),
        )
        if updated.rowcount == 0:
            flash("Voter account not found.", "danger")
        else:
            db().commit()
            flash("Voter phone number updated.", "success")
    except sqlite3.IntegrityError:
        flash("That phone number is already registered to another account.", "danger")
    return redirect(url_for("admin_dashboard"))

if __name__ == "__main__":
    init_db()
    app.run(debug=False, host="127.0.0.1", port=5000)
