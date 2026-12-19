import re
import threading
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk

import psycopg

host = "aws-0-eu-west-1.pooler.supabase.com"
port = 5432
name = "postgres"
user = "postgres.wygwoedvydmkeulkxgjc"
password = "goPk0q1TdcHrqIra"

MAX_SQUAD_SIZE = 24
SCORE_STEP = 100
ROLES = ("owner", "employer", "member")
TIME_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")

ROLE_ORDER_SQL = """
CASE role
    WHEN 'owner' THEN 1
    WHEN 'employer' THEN 2
    WHEN 'member' THEN 3
    ELSE 4
END ASC
""".strip()

# Sleek Dark Theme Palette
BG_APP = "#0b0d13"
BG_PANEL = "#141824"
BG_ELEVATED = "#1c2233"
BG_INPUT = "#10141f"
BG_ROW_ALT = "#171c2b"
BG_SELECTED = "#1d4ed8"
FG_PRIMARY = "#f8fafc"
FG_SECONDARY = "#94a3b8"
FG_MUTED = "#64748b"
ACCENT_CYAN = "#22d3ee"
ACCENT_BLUE = "#3b82f6"
ACCENT_BLUE_HOVER = "#2563eb"
SUCCESS = "#10b981"
WARNING = "#f59e0b"
DANGER = "#ef4444"
BORDER = "#262e42"

SORT_MODES = [
    (
        "default",
        "Default",
        f"{ROLE_ORDER_SQL}, score DESC, joined_at ASC, id ASC",
    ),
    (
        "pace_asc",
        "Order: Pts/Day (Low → High)",
        "score DESC, joined_at ASC, id ASC",
    ),
    (
        "pace_desc",
        "Order: Pts/Day (High → Low)",
        "score DESC, joined_at ASC, id ASC",
    ),
    (
        "points_desc",
        "Order: Points (High → Low)",
        "score DESC, joined_at ASC, id ASC",
    ),
    (
        "points_asc",
        "Order: Points (Low → High)",
        "score ASC, joined_at ASC, id ASC",
    ),
    (
        "joined_asc",
        "Order: Role → Join Date (Oldest → Newest)",
        f"{ROLE_ORDER_SQL}, joined_at ASC, score DESC, id ASC",
    ),
    (
        "joined_desc",
        "Order: Role → Join Date (Newest → Oldest)",
        f"{ROLE_ORDER_SQL}, joined_at DESC, score DESC, id ASC",
    ),
]


def calc_days_and_pace(score: int, joined_at: str, now: datetime | None = None):
    """Return (days_in_squad, pts_per_day) using a 1-day floor for brand-new joins."""
    ref = now or datetime.now()
    try:
        joined_dt = datetime.strptime(joined_at.strip(), "%Y-%m-%d %H:%M")
        elapsed_days = (ref - joined_dt).total_seconds() / 86400.0
    except ValueError:
        elapsed_days = 1.0
    days = max(1.0, elapsed_days)
    return days, score / days


class DBManager:
    """Thread-safe reusable PostgreSQL connection with automatic reconnect."""

    def __init__(self):
        self._lock = threading.Lock()
        self._conn = None

    def _connect(self):
        return psycopg.connect(
            host=host,
            port=port,
            dbname=name,
            user=user,
            password=password,
            sslmode="require",
            connect_timeout=6,
            autocommit=False,
        )

    def _ensure_conn(self):
        if self._conn is None or self._conn.closed:
            self._conn = self._connect()
        return self._conn

    def execute(self, fn):
        """Run a DB callback(conn) with one automatic reconnect on dropped sockets."""
        with self._lock:
            for attempt in range(2):
                try:
                    conn = self._ensure_conn()
                    result = fn(conn)
                    conn.commit()
                    return result
                except psycopg.OperationalError:
                    try:
                        if self._conn is not None and not self._conn.closed:
                            self._conn.close()
                    except Exception:
                        pass
                    self._conn = None
                    if attempt == 1:
                        raise
                except Exception:
                    try:
                        if self._conn is not None and not self._conn.closed:
                            self._conn.rollback()
                    except Exception:
                        pass
                    raise

    def close(self):
        with self._lock:
            if self._conn is not None and not self._conn.closed:
                try:
                    self._conn.close()
                except Exception:
                    pass
            self._conn = None


db = DBManager()


def init_db():
    """Ensure players table, role column, and append-only score_logs table exist."""
    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS players (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(50) NOT NULL,
                    role VARCHAR(20) NOT NULL DEFAULT 'member',
                    score INTEGER NOT NULL CHECK (score >= 0),
                    joined_at VARCHAR(16) NOT NULL
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS role VARCHAR(20) NOT NULL DEFAULT 'member'
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS score_logs (
                    id SERIAL PRIMARY KEY,
                    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
                    score INTEGER NOT NULL CHECK (score >= 0),
                    delta INTEGER NOT NULL DEFAULT 0,
                    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_score_logs_player_time
                ON score_logs (player_id, recorded_at DESC)
                """
            )

    db.execute(_run)


def validate_player_input(player_name: str, role: str, score_raw: str, joined_at: str):
    """Validate inputs and return (True, (clean_name, clean_role, score_int, clean_time)) or (False, error_msg)."""
    clean_name = player_name.strip()
    clean_role = role.strip().lower()
    clean_time = joined_at.strip()

    if not clean_name:
        return False, "Player name cannot be empty."
    if len(clean_name) > 50:
        return False, "Player name must be 50 characters or fewer."
    if clean_role not in ROLES:
        return False, "Role must be one of: owner, employer, member."

    try:
        score_val = int(score_raw.strip())
    except ValueError:
        return False, "Score must be a valid whole number (e.g., 150)."
    if score_val < 0:
        return False, "Score cannot be negative."

    if not TIME_PATTERN.match(clean_time):
        return False, "Joined time must match YYYY-MM-DD HH:MM (e.g., 2026-12-19 16:00)."
    try:
        datetime.strptime(clean_time, "%Y-%m-%d %H:%M")
    except ValueError:
        return False, "Joined time has an invalid calendar date or clock time."

    return True, (clean_name, clean_role, score_val, clean_time)


def _append_score_log(cur, player_id: int, score: int, delta: int):
    cur.execute(
        """
        INSERT INTO score_logs (player_id, score, delta, recorded_at)
        VALUES (%s, %s, %s, NOW())
        """,
        (player_id, score, delta),
    )


def insert_player(player_name: str, role: str, score: int, joined_at: str):
    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO players (name, role, score, joined_at)
                VALUES (%s, %s, %s, %s)
                RETURNING id
                """,
                (player_name, role, score, joined_at),
            )
            player_id = cur.fetchone()[0]
            _append_score_log(cur, player_id, score, score)

    db.execute(_run)


def update_player(
    player_id: int,
    player_name: str,
    role: str,
    score: int,
    joined_at: str,
    old_score: int | None = None,
    log_change: bool = True,
):
    def _run(conn):
        with conn.cursor() as cur:
            prev_score = old_score
            if log_change and prev_score is None:
                cur.execute("SELECT score FROM players WHERE id = %s", (player_id,))
                row = cur.fetchone()
                prev_score = int(row[0]) if row else score

            cur.execute(
                """
                UPDATE players
                SET name = %s, role = %s, score = %s, joined_at = %s
                WHERE id = %s
                """,
                (player_name, role, score, joined_at, player_id),
            )
            if log_change and prev_score is not None and score != prev_score:
                _append_score_log(cur, player_id, score, score - prev_score)

    db.execute(_run)


def delete_player(player_id: int):
    def _run(conn):
        with conn.cursor() as cur:
            cur.execute("DELETE FROM players WHERE id = %s", (player_id,))

    db.execute(_run)


def fetch_players(order_clause: str = SORT_MODES[0][2]):
    """Fetch players plus latest logged delta and 24h gain from score_logs."""
    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                f"""
                WITH latest_log AS (
                    SELECT DISTINCT ON (player_id)
                        player_id,
                        delta AS last_delta,
                        recorded_at AS last_logged_at
                    FROM score_logs
                    ORDER BY player_id, recorded_at DESC, id DESC
                ),
                gain_24h AS (
                    SELECT
                        player_id,
                        COALESCE(SUM(delta), 0) AS gained_24h
                    FROM score_logs
                    WHERE recorded_at >= NOW() - INTERVAL '24 hours'
                    GROUP BY player_id
                )
                SELECT
                    p.id,
                    p.name,
                    p.role,
                    p.score,
                    p.joined_at,
                    COALESCE(g.gained_24h, 0) AS gained_24h,
                    l.last_delta
                FROM players p
                LEFT JOIN latest_log l ON l.player_id = p.id
                LEFT JOIN gain_24h g ON g.player_id = p.id
                ORDER BY {order_clause}
                """
            )
            return cur.fetchall()

    return db.execute(_run)


def fetch_score_logs(player_id: int, limit: int = 30):
    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, score, delta, to_char(recorded_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI')
                FROM score_logs
                WHERE player_id = %s
                ORDER BY recorded_at DESC, id DESC
                LIMIT %s
                """,
                (player_id, limit),
            )
            return cur.fetchall()

    return db.execute(_run)


def apply_theme(root: tk.Tk):
    root.configure(bg=BG_APP)
    style = ttk.Style(root)
    style.theme_use("clam")

    f_base = ("Segoe UI", 10)
    f_bold = ("Segoe UI", 10, "bold")
    f_title = ("Segoe UI", 16, "bold")
    f_sub = ("Segoe UI", 9)

    style.configure("App.TFrame", background=BG_APP)
    style.configure("Panel.TFrame", background=BG_PANEL)
    style.configure("Elevated.TFrame", background=BG_ELEVATED)

    style.configure("Title.TLabel", background=BG_APP, foreground=FG_PRIMARY, font=f_title)
    style.configure("Subtitle.TLabel", background=BG_APP, foreground=FG_SECONDARY, font=f_sub)
    style.configure("PanelLabel.TLabel", background=BG_PANEL, foreground=FG_PRIMARY, font=f_base)
    style.configure("MutedPanel.TLabel", background=BG_PANEL, foreground=FG_SECONDARY, font=f_sub)
    style.configure("Online.TLabel", background=BG_ELEVATED, foreground=SUCCESS, font=("Segoe UI", 9, "bold"))

    style.configure(
        "Card.TLabelframe",
        background=BG_PANEL,
        foreground=ACCENT_CYAN,
        bordercolor=BORDER,
        relief="solid",
        borderwidth=1,
    )
    style.configure("Card.TLabelframe.Label", background=BG_PANEL, foreground=ACCENT_CYAN, font=f_bold)

    style.configure(
        "TEntry",
        fieldbackground=BG_INPUT,
        foreground=FG_PRIMARY,
        insertcolor=ACCENT_CYAN,
        bordercolor=BORDER,
        lightcolor=BORDER,
        darkcolor=BORDER,
        padding=(8, 6),
        font=f_base,
    )
    style.map("TEntry", bordercolor=[("focus", ACCENT_CYAN)])

    style.configure(
        "TCombobox",
        fieldbackground=BG_INPUT,
        background=BG_ELEVATED,
        foreground=FG_PRIMARY,
        arrowcolor=ACCENT_CYAN,
        bordercolor=BORDER,
        lightcolor=BORDER,
        darkcolor=BORDER,
        padding=(6, 5),
        font=f_base,
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", BG_INPUT)],
        selectbackground=[("readonly", BG_INPUT)],
        selectforeground=[("readonly", FG_PRIMARY)],
        bordercolor=[("focus", ACCENT_CYAN)],
    )

    style.configure(
        "TButton",
        background=BG_ELEVATED,
        foreground=FG_PRIMARY,
        bordercolor=BORDER,
        lightcolor=BG_ELEVATED,
        darkcolor=BG_ELEVATED,
        padding=(10, 6),
        font=f_base,
    )
    style.map("TButton", background=[("active", "#263047"), ("pressed", BORDER)])

    style.configure(
        "Primary.TButton",
        background=ACCENT_BLUE,
        foreground="#ffffff",
        bordercolor=ACCENT_BLUE,
        lightcolor=ACCENT_BLUE,
        darkcolor=ACCENT_BLUE,
        padding=(14, 6),
        font=f_bold,
    )
    style.map("Primary.TButton", background=[("active", ACCENT_BLUE_HOVER), ("pressed", ACCENT_BLUE_HOVER)])

    style.configure(
        "Sort.TButton",
        background="#1a293a",
        foreground=ACCENT_CYAN,
        bordercolor="#264663",
        lightcolor="#1a293a",
        darkcolor="#1a293a",
        padding=(10, 6),
        font=f_bold,
    )
    style.map("Sort.TButton", background=[("active", "#22384f"), ("pressed", "#1a293a")])

    style.configure(
        "Croissant.TButton",
        background="#3d2810",
        foreground="#fbbf24",
        bordercolor="#92400e",
        lightcolor="#3d2810",
        darkcolor="#3d2810",
        padding=(11, 6),
        font=f_bold,
    )
    style.map("Croissant.TButton", background=[("active", "#b45309"), ("pressed", "#92400e")])

    style.configure(
        "Danger.TButton",
        background="#36151c",
        foreground="#fca5a5",
        bordercolor="#7f1d1d",
        lightcolor="#36151c",
        darkcolor="#36151c",
        padding=(10, 6),
        font=f_base,
    )
    style.map("Danger.TButton", background=[("active", DANGER), ("pressed", DANGER)])

    style.configure(
        "Treeview",
        background=BG_INPUT,
        foreground=FG_PRIMARY,
        fieldbackground=BG_INPUT,
        bordercolor=BORDER,
        rowheight=32,
        font=f_base,
    )
    style.configure(
        "Treeview.Heading",
        background=BG_ELEVATED,
        foreground=ACCENT_CYAN,
        bordercolor=BORDER,
        relief="flat",
        padding=(8, 7),
        font=f_bold,
    )
    style.map("Treeview.Heading", background=[("active", "#263047")])
    style.map("Treeview", background=[("selected", BG_SELECTED)], foreground=[("selected", "#ffffff")])

    style.configure(
        "Vertical.TScrollbar",
        background=BG_ELEVATED,
        troughcolor=BG_INPUT,
        bordercolor=BORDER,
        arrowcolor=FG_SECONDARY,
    )


class StatCard(tk.Frame):
    def __init__(self, parent, title: str, initial_value: str, value_color: str = FG_PRIMARY):
        super().__init__(
            parent,
            bg=BG_PANEL,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=14,
            pady=10,
        )
        tk.Label(self, text=title.upper(), bg=BG_PANEL, fg=FG_MUTED, font=("Segoe UI", 8, "bold")).pack(anchor=tk.W)
        self.value_label = tk.Label(self, text=initial_value, bg=BG_PANEL, fg=value_color, font=("Segoe UI", 14, "bold"))
        self.value_label.pack(anchor=tk.W, pady=(2, 0))

    def set_value(self, text: str, color: str | None = None):
        opts = {"text": text}
        if color:
            opts["fg"] = color
        self.value_label.configure(**opts)


class ScoreHistoryDialog(tk.Toplevel):
    """Shows append-only score_logs entries for one player."""

    def __init__(self, parent: tk.Tk, player_id: int, player_name: str, logs: list):
        super().__init__(parent)
        self.title(f"Score History — {player_name} (#{player_id})")
        self.geometry("500x340")
        self.configure(bg=BG_APP)
        self.transient(parent)

        frame = ttk.Frame(self, style="Panel.TFrame", padding=14)
        frame.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)

        ttk.Label(frame, text="Append-only score_logs (UTC)", style="MutedPanel.TLabel").pack(anchor=tk.W, pady=(0, 8))

        tree = ttk.Treeview(frame, columns=("id", "score", "delta", "time"), show="headings", height=10)
        tree.heading("id", text="Log #")
        tree.heading("score", text="Score After")
        tree.heading("delta", text="Change")
        tree.heading("time", text="Recorded At (UTC)")
        tree.column("id", width=70, anchor=tk.CENTER)
        tree.column("score", width=110, anchor=tk.E)
        tree.column("delta", width=100, anchor=tk.E)
        tree.column("time", width=170, anchor=tk.CENTER)

        for log_id, score_val, delta_val, ts in logs:
            delta_str = f"+{delta_val}" if delta_val > 0 else str(delta_val)
            tree.insert("", tk.END, values=(log_id, score_val, delta_str, ts))

        tree.pack(fill=tk.BOTH, expand=True)
        ttk.Button(frame, text="Close", command=self.destroy).pack(anchor=tk.E, pady=(10, 0))


class EditPlayerDialog(tk.Toplevel):
    """Modal dark dialog for editing a selected player."""

    def __init__(self, parent: tk.Tk, player_row: tuple, on_saved):
        super().__init__(parent)
        self.title(f"Edit Player #{player_row[0]}")
        self.geometry("430x275")
        self.resizable(False, False)
        self.configure(bg=BG_APP)
        self.transient(parent)
        self.grab_set()

        self.player_id, current_name, current_role, current_score, current_joined = player_row
        self.on_saved = on_saved

        card = ttk.Frame(self, style="Panel.TFrame", padding=18)
        card.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)

        ttk.Label(card, text="Player Name", style="PanelLabel.TLabel").grid(row=0, column=0, sticky=tk.W, pady=6)
        self.name_var = tk.StringVar(value=current_name)
        name_entry = ttk.Entry(card, textvariable=self.name_var, width=28)
        name_entry.grid(row=0, column=1, pady=6, padx=(10, 0))
        name_entry.focus_set()

        ttk.Label(card, text="Role", style="PanelLabel.TLabel").grid(row=1, column=0, sticky=tk.W, pady=6)
        self.role_var = tk.StringVar(value=current_role if current_role in ROLES else "member")
        role_combo = ttk.Combobox(card, textvariable=self.role_var, values=ROLES, state="readonly", width=25)
        role_combo.grid(row=1, column=1, pady=6, padx=(10, 0))

        ttk.Label(card, text="Score", style="PanelLabel.TLabel").grid(row=2, column=0, sticky=tk.W, pady=6)
        self.score_var = tk.StringVar(value=str(current_score))
        ttk.Entry(card, textvariable=self.score_var, width=28).grid(row=2, column=1, pady=6, padx=(10, 0))

        ttk.Label(card, text="Joined Time", style="PanelLabel.TLabel").grid(row=3, column=0, sticky=tk.W, pady=6)
        self.time_var = tk.StringVar(value=current_joined)
        ttk.Entry(card, textvariable=self.time_var, width=28).grid(row=3, column=1, pady=6, padx=(10, 0))

        btn_row = ttk.Frame(card, style="Panel.TFrame")
        btn_row.grid(row=4, column=0, columnspan=2, sticky=tk.E, pady=(16, 0))

        self.save_btn = ttk.Button(btn_row, text="Save Changes", style="Primary.TButton", command=self._save)
        self.save_btn.pack(side=tk.RIGHT)
        ttk.Button(btn_row, text="Cancel", command=self.destroy).pack(side=tk.RIGHT, padx=(0, 8))

        self.bind("<Return>", lambda _e: self._save())
        self.bind("<Escape>", lambda _e: self.destroy())

    def _save(self):
        is_valid, result = validate_player_input(
            self.name_var.get(),
            self.role_var.get(),
            self.score_var.get(),
            self.time_var.get(),
        )
        if not is_valid:
            messagebox.showwarning("Invalid Input", result, parent=self)
            return

        clean_name, clean_role, score_val, clean_time = result
        self.save_btn.configure(state=tk.DISABLED, text="Saving...")

        def worker():
            try:
                update_player(
                    self.player_id,
                    clean_name,
                    clean_role,
                    score_val,
                    clean_time,
                    old_score=None,
                    log_change=True,
                )
            except psycopg.Error as exc:
                self.winfo_toplevel().after(
                    0,
                    lambda: (
                        self.save_btn.configure(state=tk.NORMAL, text="Save Changes"),
                        messagebox.showerror("Database Error", f"Could not update player:\n{exc}", parent=self),
                    ),
                )
                return

            self.winfo_toplevel().after(0, lambda: (self.on_saved(clean_name, clean_role, score_val), self.destroy()))

        threading.Thread(target=worker, daemon=True).start()


class PlayerTrackerApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Squad Score & Join Tracker")
        self.root.geometry("1180x700")
        self.root.minsize(960, 560)
        self.sort_index = 0
        self.all_rows = []
        self.current_rows = []
        self._busy = False
        self._action_buttons = []

        apply_theme(self.root)
        self._build_ui()
        self.refresh_player_list()

    def _build_ui(self):
        container = ttk.Frame(self.root, style="App.TFrame", padding=16)
        container.pack(fill=tk.BOTH, expand=True)

        top_bar = ttk.Frame(container, style="App.TFrame")
        top_bar.pack(fill=tk.X, pady=(0, 12))

        title_box = ttk.Frame(top_bar, style="App.TFrame")
        title_box.pack(side=tk.LEFT)
        ttk.Label(title_box, text="Squad Score & Join Tracker", style="Title.TLabel").pack(anchor=tk.W)
        ttk.Label(
            title_box,
            text="24-Friend Live Leaderboard • Append-Only score_logs + 24h Gain + Kick Selector",
            style="Subtitle.TLabel",
        ).pack(anchor=tk.W)

        pill = ttk.Frame(top_bar, style="Elevated.TFrame", padding=(12, 6))
        pill.pack(side=tk.RIGHT)
        self.conn_label = ttk.Label(pill, text="● CONNECTED", style="Online.TLabel")
        self.conn_label.pack()

        stats_row = ttk.Frame(container, style="App.TFrame")
        stats_row.pack(fill=tk.X, pady=(0, 12))
        stats_row.columnconfigure((0, 1, 2, 3), weight=1, uniform="stats")

        self.stat_roster = StatCard(stats_row, "Squad Roster", f"0 / {MAX_SQUAD_SIZE}", ACCENT_CYAN)
        self.stat_roster.grid(row=0, column=0, sticky=tk.EW, padx=(0, 6))
        self.stat_top = StatCard(stats_row, "Top Score", "—", WARNING)
        self.stat_top.grid(row=0, column=1, sticky=tk.EW, padx=6)
        self.stat_avg = StatCard(stats_row, "Average Score", "0", SUCCESS)
        self.stat_avg.grid(row=0, column=2, sticky=tk.EW, padx=6)
        self.stat_pace = StatCard(stats_row, "Avg Daily Pace", "0.0 /d", ACCENT_BLUE)
        self.stat_pace.grid(row=0, column=3, sticky=tk.EW, padx=(6, 0))

        add_card = ttk.LabelFrame(container, text="  Add Player  ", style="Card.TLabelframe", padding=14)
        add_card.pack(fill=tk.X, pady=(0, 12))

        ttk.Label(add_card, text="Player Name", style="PanelLabel.TLabel").grid(row=0, column=0, sticky=tk.W, pady=4)
        self.name_entry = ttk.Entry(add_card, width=24)
        self.name_entry.grid(row=0, column=1, sticky=tk.W, padx=(8, 18), pady=4)
        self.name_entry.bind("<Return>", lambda _e: self.handle_add_player())

        ttk.Label(add_card, text="Role", style="PanelLabel.TLabel").grid(row=0, column=2, sticky=tk.W, pady=4)
        self.role_var = tk.StringVar(value="member")
        self.role_combo = ttk.Combobox(add_card, textvariable=self.role_var, values=ROLES, state="readonly", width=14)
        self.role_combo.grid(row=0, column=3, sticky=tk.W, padx=(8, 18), pady=4)

        ttk.Label(add_card, text="Score", style="PanelLabel.TLabel").grid(row=0, column=4, sticky=tk.W, pady=4)
        self.score_entry = ttk.Entry(add_card, width=14)
        self.score_entry.grid(row=0, column=5, sticky=tk.W, padx=(8, 0), pady=4)
        self.score_entry.bind("<Return>", lambda _e: self.handle_add_player())

        ttk.Label(add_card, text="Joined Time", style="PanelLabel.TLabel").grid(row=1, column=0, sticky=tk.W, pady=6)
        self.time_entry = ttk.Entry(add_card, width=24)
        self.time_entry.grid(row=1, column=1, sticky=tk.W, padx=(8, 8), pady=6)
        self.time_entry.insert(0, datetime.now().strftime("%Y-%m-%d %H:%M"))
        self.time_entry.bind("<Return>", lambda _e: self.handle_add_player())

        now_btn = ttk.Button(add_card, text="Use Now", command=self.fill_current_time)
        now_btn.grid(row=1, column=2, columnspan=2, sticky=tk.W, padx=(8, 0), pady=6)

        add_btn = ttk.Button(add_card, text="+ Save Player", style="Primary.TButton", command=self.handle_add_player)
        add_btn.grid(row=1, column=4, columnspan=2, sticky=tk.E, pady=6)

        self.status_label = tk.Label(
            add_card,
            text="Every score change appends a new row to score_logs (never overwrites old history).",
            bg=BG_PANEL,
            fg=FG_SECONDARY,
            font=("Segoe UI", 9),
        )
        self.status_label.grid(row=2, column=0, columnspan=6, sticky=tk.W, pady=(6, 0))

        board_card = ttk.LabelFrame(container, text="  Leaderboard & Kick Check  ", style="Card.TLabelframe", padding=14)
        board_card.pack(fill=tk.BOTH, expand=True)

        toolbar_top = ttk.Frame(board_card, style="Panel.TFrame")
        toolbar_top.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(toolbar_top, text="Search", style="PanelLabel.TLabel").pack(side=tk.LEFT, padx=(0, 6))
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_args: self._render_rows())
        ttk.Entry(toolbar_top, textvariable=self.search_var, width=20).pack(side=tk.LEFT, padx=(0, 6))

        clear_btn = ttk.Button(toolbar_top, text="Clear", command=self.clear_search)
        clear_btn.pack(side=tk.LEFT, padx=(0, 10))

        refresh_btn = ttk.Button(toolbar_top, text="Refresh", command=self.refresh_player_list)
        refresh_btn.pack(side=tk.LEFT, padx=(0, 10))

        self.sort_btn = ttk.Button(toolbar_top, text=SORT_MODES[0][1], style="Sort.TButton", command=self.cycle_sort_mode)
        self.sort_btn.pack(side=tk.LEFT)

        self.count_label = ttk.Label(toolbar_top, text="Showing 0 player(s)", style="MutedPanel.TLabel")
        self.count_label.pack(side=tk.RIGHT)

        toolbar_actions = ttk.Frame(board_card, style="Panel.TFrame")
        toolbar_actions.pack(fill=tk.X, pady=(0, 10))

        plus_btn = ttk.Button(toolbar_actions, text=f"+{SCORE_STEP} Pts", command=lambda: self.adjust_selected_score(SCORE_STEP))
        plus_btn.pack(side=tk.LEFT, padx=(0, 4))
        minus_btn = ttk.Button(toolbar_actions, text=f"-{SCORE_STEP} Pts", command=lambda: self.adjust_selected_score(-SCORE_STEP))
        minus_btn.pack(side=tk.LEFT, padx=(0, 10))
        edit_btn = ttk.Button(toolbar_actions, text="Edit", command=self.handle_edit_player)
        edit_btn.pack(side=tk.LEFT, padx=(0, 6))
        history_btn = ttk.Button(toolbar_actions, text="History", command=self.handle_view_history)
        history_btn.pack(side=tk.LEFT, padx=(0, 6))
        delete_btn = ttk.Button(toolbar_actions, text="Delete", style="Danger.TButton", command=self.handle_delete_player)
        delete_btn.pack(side=tk.LEFT, padx=(0, 12))

        kick_btn = ttk.Button(
            toolbar_actions,
            text="🥐 Croissant (Kick Check)",
            style="Croissant.TButton",
            command=self.handle_croissant_kick,
        )
        kick_btn.pack(side=tk.RIGHT)

        self._action_buttons = [
            add_btn,
            refresh_btn,
            self.sort_btn,
            plus_btn,
            minus_btn,
            edit_btn,
            history_btn,
            delete_btn,
            kick_btn,
        ]

        table_frame = ttk.Frame(board_card, style="Panel.TFrame")
        table_frame.pack(fill=tk.BOTH, expand=True)

        columns = ("rank", "id", "name", "role", "score", "gain_24h", "pts_day", "joined_at")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", height=10)
        self.tree.heading("rank", text="Rank")
        self.tree.heading("id", text="ID")
        self.tree.heading("name", text="Player Name")
        self.tree.heading("role", text="Role")
        self.tree.heading("score", text="Score ⇅", command=lambda: self.set_sort_family("points"))
        self.tree.heading("gain_24h", text="24h Δ")
        self.tree.heading("pts_day", text="Pts/Day ⇅", command=lambda: self.set_sort_family("pace"))
        self.tree.heading("joined_at", text="Joined At ⇅", command=lambda: self.set_sort_family("joined"))

        self.tree.column("rank", width=65, anchor=tk.CENTER)
        self.tree.column("id", width=50, anchor=tk.CENTER)
        self.tree.column("name", width=215, anchor=tk.W)
        self.tree.column("role", width=105, anchor=tk.CENTER)
        self.tree.column("score", width=100, anchor=tk.E)
        self.tree.column("gain_24h", width=95, anchor=tk.E)
        self.tree.column("pts_day", width=105, anchor=tk.E)
        self.tree.column("joined_at", width=170, anchor=tk.CENTER)

        self.tree.tag_configure("odd", background=BG_INPUT)
        self.tree.tag_configure("even", background=BG_ROW_ALT)
        self.tree.tag_configure("role_owner", foreground="#facc15")
        self.tree.tag_configure("role_employer", foreground="#22d3ee")
        self.tree.tag_configure("kick_risk", foreground="#f87171")

        self.tree.bind("<Double-1>", lambda _e: self.handle_edit_player())
        self.tree.bind("<Delete>", lambda _e: self.handle_delete_player())

        scrollbar = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

    def _set_busy(self, busy: bool, status_text: str | None = None):
        self._busy = busy
        state = tk.DISABLED if busy else tk.NORMAL
        for btn in self._action_buttons:
            btn.configure(state=state)
        if status_text:
            self._set_status(status_text, ACCENT_CYAN if busy else FG_SECONDARY)
        self.conn_label.configure(text="● SYNCING..." if busy else "● CONNECTED")

    def _set_status(self, msg: str, color: str = FG_SECONDARY):
        self.status_label.configure(text=msg, fg=color)

    def _run_async(self, busy_msg: str, db_fn, on_success, on_error_msg: str):
        if self._busy:
            return
        self._set_busy(True, busy_msg)

        def worker():
            try:
                result = db_fn()
            except psycopg.Error as exc:
                self.root.after(
                    0,
                    lambda: (
                        self._set_busy(False, on_error_msg),
                        messagebox.showerror("Database Error", f"{on_error_msg}\n{exc}"),
                    ),
                )
                return
            self.root.after(0, lambda: (self._set_busy(False), on_success(result)))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_sort_button_label(self):
        self.sort_btn.configure(text=SORT_MODES[self.sort_index][1])

    def cycle_sort_mode(self):
        self.sort_index = (self.sort_index + 1) % len(SORT_MODES)
        self._apply_sort_button_label()
        if SORT_MODES[self.sort_index][0] in ("pace_asc", "pace_desc"):
            self._render_rows()
        else:
            self.refresh_player_list()

    def set_sort_family(self, family: str):
        current_key = SORT_MODES[self.sort_index][0]
        if family == "points":
            self.sort_index = 4 if current_key == "points_desc" else 3
            self._apply_sort_button_label()
            self.refresh_player_list()
        elif family == "pace":
            self.sort_index = 2 if current_key == "pace_asc" else 1
            self._apply_sort_button_label()
            self._render_rows()
        else:
            self.sort_index = 6 if current_key == "joined_asc" else 5
            self._apply_sort_button_label()
            self.refresh_player_list()

    def fill_current_time(self):
        self.time_entry.delete(0, tk.END)
        self.time_entry.insert(0, datetime.now().strftime("%Y-%m-%d %H:%M"))

    def clear_search(self):
        self.search_var.set("")

    def _get_selected_player(self, silent: bool = False):
        selection = self.tree.selection()
        if not selection:
            if not silent:
                messagebox.showinfo("No Selection", "Select a player row in the leaderboard first.")
            return None
        values = self.tree.item(selection[0], "values")
        # values: (rank, id, name, role, score, gain_24h, pts_day, joined_at)
        return int(values[1]), str(values[2]), str(values[3]), int(values[4]), str(values[7])

    def _update_stats(self, rows: list, now: datetime):
        total = len(rows)
        self.stat_roster.set_value(f"{total} / {MAX_SQUAD_SIZE}", WARNING if total >= MAX_SQUAD_SIZE else ACCENT_CYAN)
        if not rows:
            self.stat_top.set_value("—", FG_SECONDARY)
            self.stat_avg.set_value("0", FG_SECONDARY)
            self.stat_pace.set_value("0.0 /d", FG_SECONDARY)
            return

        scores = [int(r[3]) for r in rows]
        paces = [calc_days_and_pace(int(r[3]), str(r[4]), now)[1] for r in rows]
        self.stat_top.set_value(f"{max(scores)} pts", WARNING)
        self.stat_avg.set_value(f"{round(sum(scores) / len(scores), 1)} pts", SUCCESS)
        self.stat_pace.set_value(f"{round(sum(paces) / len(paces), 1)} /d", ACCENT_BLUE)

    def handle_add_player(self):
        is_valid, result = validate_player_input(
            self.name_entry.get(),
            self.role_var.get(),
            self.score_entry.get(),
            self.time_entry.get(),
        )
        if not is_valid:
            self._set_status(f"Error: {result}", DANGER)
            messagebox.showwarning("Invalid Input", result)
            return

        clean_name, clean_role, score_val, clean_time = result

        def db_op():
            insert_player(clean_name, clean_role, score_val, clean_time)
            return fetch_players(SORT_MODES[self.sort_index][2])

        def on_done(rows):
            self.name_entry.delete(0, tk.END)
            self.score_entry.delete(0, tk.END)
            self.role_var.set("member")
            self.fill_current_time()
            self.name_entry.focus_set()
            self.all_rows = rows
            self._render_rows()
            self._set_status(f"Saved '{clean_name}' [{clean_role}] ({score_val} pts) + logged to score_logs.", SUCCESS)

        self._run_async("Saving player & log...", db_op, on_done, "Could not save player to database.")

    def adjust_selected_score(self, delta: int):
        row = self._get_selected_player()
        if row is None:
            return

        player_id, player_name, player_role, current_score, joined_at = row
        new_score = max(0, current_score + delta)

        def db_op():
            update_player(player_id, player_name, player_role, new_score, joined_at, old_score=current_score, log_change=True)
            return fetch_players(SORT_MODES[self.sort_index][2])

        def on_done(rows):
            self.all_rows = rows
            self._render_rows()
            self._set_status(f"{player_name}: {current_score} -> {new_score} pts (appended to score_logs).", SUCCESS)

        self._run_async("Updating score & log...", db_op, on_done, "Failed to update score.")

    def handle_edit_player(self):
        row = self._get_selected_player()
        if row is None:
            return

        def on_saved(updated_name: str, updated_role: str, updated_score: int):
            self._set_status(f"Updated '{updated_name}' [{updated_role}] ({updated_score} pts).", SUCCESS)
            self.refresh_player_list()

        EditPlayerDialog(self.root, row, on_saved)

    def handle_view_history(self):
        row = self._get_selected_player()
        if row is None:
            return
        player_id, player_name, _, _, _ = row

        def db_op():
            return fetch_score_logs(player_id)

        def on_done(logs):
            ScoreHistoryDialog(self.root, player_id, player_name, logs)

        self._run_async("Loading history...", db_op, on_done, "Failed to load score logs.")

    def handle_delete_player(self):
        row = self._get_selected_player()
        if row is None:
            return

        player_id, player_name, _, _, _ = row
        if not messagebox.askyesno("Confirm Delete", f"Delete '{player_name}' (#{player_id})?"):
            return

        def db_op():
            delete_player(player_id)
            return fetch_players(SORT_MODES[self.sort_index][2])

        def on_done(rows):
            self.all_rows = rows
            self._render_rows()
            self._set_status(f"Deleted '{player_name}' from Supabase.", SUCCESS)

        self._run_async("Deleting player...", db_op, on_done, "Failed to delete player.")

    @staticmethod
    def _pick_kick_candidate(rows: list, now: datetime):
        """Prefer non-owners; pick lowest 24h gain, then lowest Pts/Day, then lowest Score."""
        eligible = [r for r in rows if str(r[2]).lower() != "owner"] or rows

        def kick_key(r):
            score = int(r[3])
            gain_24h = int(r[5]) if len(r) > 5 and r[5] is not None else 0
            _, pace = calc_days_and_pace(score, str(r[4]), now)
            return (gain_24h, pace, score)

        return min(eligible, key=kick_key)

    def _focus_player_row(self, player_id: int):
        for item in self.tree.get_children():
            vals = self.tree.item(item, "values")
            if vals and int(vals[1]) == player_id:
                self.tree.selection_set(item)
                self.tree.focus(item)
                self.tree.see(item)
                break

    def handle_croissant_kick(self):
        rows_pool = self.current_rows or self.all_rows
        if not rows_pool:
            messagebox.showinfo("Croissant Kick Check", "No players in the list to check.")
            return

        now = datetime.now()
        kick_candidate = self._pick_kick_candidate(rows_pool, now)
        cand_id, cand_name, cand_role, cand_score, cand_joined = kick_candidate[:5]
        cand_gain = int(kick_candidate[5]) if len(kick_candidate) > 5 and kick_candidate[5] is not None else 0
        cand_days, cand_pace = calc_days_and_pace(int(cand_score), str(cand_joined), now)

        self._focus_player_row(cand_id)

        selected = self._get_selected_player(silent=True)
        target_id, target_name, target_role, target_score = cand_id, cand_name, cand_role, cand_score

        if selected is not None and selected[0] != cand_id:
            sel_id, sel_name, sel_role, sel_score, sel_joined = selected
            _, sel_pace = calc_days_and_pace(sel_score, sel_joined, now)
            kick_selected = messagebox.askyesno(
                "🥐 Croissant Kick Check",
                f"Lowest Kick Candidate (highlighted in red):\n"
                f"• {cand_name} (#{cand_id}) [{cand_role}] — 24h Δ: {cand_gain:+d} | {cand_pace:.1f} pts/day\n\n"
                f"You also have '{sel_name}' [{sel_role}] ({sel_pace:.1f} pts/day) selected.\n\n"
                f"Click YES to kick '{sel_name}' instead, or NO to review kicking '{cand_name}'.",
            )
            if kick_selected:
                target_id, target_name, target_role, target_score = sel_id, sel_name, sel_role, sel_score
            else:
                confirm_cand = messagebox.askyesno(
                    "🥐 Confirm Candidate Kick",
                    f"Kick candidate '{cand_name}' (#{cand_id}) [{cand_role}] ({cand_score} pts, {cand_pace:.1f} pts/day)?",
                )
                if not confirm_cand:
                    self._set_status(f"Kick candidate: {cand_name} ({cand_pace:.1f} pts/day).", WARNING)
                    return
        else:
            summary = (
                f"Lowest Kick Candidate (Non-Owner → Lowest 24h Δ → Lowest Pts/Day):\n"
                f"• {cand_name} (#{cand_id}) [{cand_role}] — 24h Δ: {cand_gain:+d} | "
                f"{cand_pace:.1f} pts/day ({cand_score} pts over {cand_days:.1f}d)\n\n"
                f"🥐 Kick '{cand_name}' [{cand_role}] from the squad?"
            )
            if not messagebox.askyesno("🥐 Croissant Kick Check", summary):
                self._set_status(f"Kick candidate: {cand_name} ({cand_pace:.1f} pts/day).", WARNING)
                return

        def db_op():
            delete_player(target_id)
            return fetch_players(SORT_MODES[self.sort_index][2])

        def on_done(rows):
            self.all_rows = rows
            self._render_rows()
            self._set_status(f"🥐 Kicked '{target_name}' [{target_role}] ({target_score} pts) from the squad.", WARNING)

        self._run_async("Kicking player...", db_op, on_done, "Failed to kick player.")

    def refresh_player_list(self):
        order_clause = SORT_MODES[self.sort_index][2]

        def db_op():
            return fetch_players(order_clause)

        def on_done(rows):
            self.all_rows = rows
            self._render_rows()

        self._run_async("Refreshing leaderboard...", db_op, on_done, "Could not load players.")

    def _render_rows(self):
        now = datetime.now()
        query = self.search_var.get().strip().lower()
        rows = [
            r
            for r in self.all_rows
            if not query
            or query in str(r[1]).lower()
            or query in str(r[2]).lower()
            or query in str(r[4]).lower()
        ]

        sort_key = SORT_MODES[self.sort_index][0]
        if sort_key == "pace_asc":
            rows = sorted(rows, key=lambda r: (calc_days_and_pace(int(r[3]), str(r[4]), now)[1], int(r[3])))
        elif sort_key == "pace_desc":
            rows = sorted(rows, key=lambda r: (-calc_days_and_pace(int(r[3]), str(r[4]), now)[1], -int(r[3])))

        for item in self.tree.get_children():
            self.tree.delete(item)

        self.current_rows = rows

        lowest_id = None
        if len(rows) > 1:
            lowest_id = self._pick_kick_candidate(rows, now)[0]

        for idx, row in enumerate(rows, start=1):
            player_id, player_name, player_role, player_score, joined_at = row[:5]
            gain_24h = int(row[5]) if len(row) > 5 and row[5] is not None else 0
            _, pace = calc_days_and_pace(int(player_score), str(joined_at), now)

            tags = ["even" if idx % 2 == 0 else "odd"]
            if player_id == lowest_id:
                tags.append("kick_risk")
            elif player_role == "owner":
                tags.append("role_owner")
            elif player_role == "employer":
                tags.append("role_employer")

            self.tree.insert(
                "",
                tk.END,
                values=(
                    f"#{idx}",
                    player_id,
                    player_name,
                    player_role,
                    player_score,
                    f"{gain_24h:+d}",
                    f"{pace:.1f}/d",
                    joined_at,
                ),
                tags=tuple(tags),
            )

        self._update_stats(rows, now)
        self.count_label.configure(text=f"Showing {len(rows)} player(s)")


if __name__ == "__main__":
    try:
        init_db()
    except psycopg.Error as exc:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "Connection Failed",
            f"Could not connect to Supabase PostgreSQL.\nCheck host / port / user:\n\n{exc}",
        )
        raise SystemExit(1)

    root = tk.Tk()
    app = PlayerTrackerApp(root)

    def _on_close():
        db.close()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", _on_close)
    root.mainloop()