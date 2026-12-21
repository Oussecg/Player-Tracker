import os
import re
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
import urllib.request
import webbrowser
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
MIN_KICK_TENURE_DAYS = 1.0
APP_VERSION = "1.4"
DEFAULT_DOWNLOAD_URL = "https://github.com/Oussecg/Player-Tracker/tree/master/installer_output"
ROLES = ("owner", "employer", "member")
EXCLUDED_KICK_ROLES = {"owner", "co-owner", "officer", "admin", "employer"}
TIME_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")

ROLE_ORDER_SQL = """
CASE role
    WHEN 'owner' THEN 1
    WHEN 'employer' THEN 2
    WHEN 'member' THEN 3
    ELSE 4
END ASC
""".strip()

# Refined Dark "Web Div" Palette
BG_APP = "#090b10"
BG_CARD = "#121622"
BG_CARD_HEADER = "#161b2a"
BG_ELEVATED = "#1c2336"
BG_INPUT = "#0d1019"
BG_ROW_ALT = "#151a28"
BG_SELECTED = "#2563eb"
FG_PRIMARY = "#f1f5f9"
FG_SECONDARY = "#94a3b8"
FG_MUTED = "#64748b"
ACCENT_CYAN = "#38bdf8"
ACCENT_INDIGO = "#6366f1"
ACCENT_BLUE = "#3b82f6"
ACCENT_BLUE_HOVER = "#2563eb"
SUCCESS = "#10b981"
WARNING = "#f59e0b"
DANGER = "#ef4444"
BORDER = "#242c40"
BORDER_SUBTLE = "#1b2233"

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
        "gain_24h_desc",
        "Order: 24h Pts (High → Low)",
        "score DESC, joined_at ASC, id ASC",
    ),
    (
        "gain_24h_asc",
        "Order: 24h Pts (Low → High)",
        "score DESC, joined_at ASC, id ASC",
    ),
]


def resource_path(filename: str) -> str:
    """Resolve asset paths for both dev runs and PyInstaller --onefile builds."""
    base_dir = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_dir, filename)


def apply_window_icon(win: tk.Misc):
    """Apply icon.ico to a Tk or Toplevel window if present."""
    icon_path = resource_path("icon.ico")
    if os.path.exists(icon_path):
        try:
            win.iconbitmap(default=icon_path)
        except tk.TclError:
            try:
                win.iconbitmap(icon_path)
            except tk.TclError:
                pass


def parse_version(v: str) -> tuple[int, ...]:
    """Parse dotted version strings like '1.2.0' for numeric comparison."""
    parts = []
    for chunk in str(v).strip().split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def calc_days_and_pace(score: int, joined_at: str, now: datetime | None = None):
    """Return (days_in_squad, score / days_in_squad) using a 1-day floor for brand-new joins."""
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
    """Ensure players table, role column, append-only score_logs, and app_meta exist."""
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
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS app_meta (
                    id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
                    latest_version VARCHAR(20) NOT NULL DEFAULT '1.0.0',
                    download_url TEXT NOT NULL DEFAULT '{DEFAULT_DOWNLOAD_URL}',
                    notes TEXT NOT NULL DEFAULT '',
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                INSERT INTO app_meta (id, latest_version, download_url, notes)
                VALUES (1, %s, %s, 'Initial release')
                ON CONFLICT (id) DO NOTHING
                """,
                (APP_VERSION, DEFAULT_DOWNLOAD_URL),
            )

    db.execute(_run)


def fetch_latest_app_meta():
    """Return (latest_version, download_url, notes) or None if unavailable."""
    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT latest_version, download_url, notes
                FROM app_meta
                WHERE id = 1
                """
            )
            return cur.fetchone()

    try:
        return db.execute(_run)
    except Exception:
        return None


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


def delete_players(player_ids: list[int]):
    if not player_ids:
        return

    def _run(conn):
        with conn.cursor() as cur:
            cur.execute("DELETE FROM players WHERE id = ANY(%s)", (player_ids,))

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


def fetch_score_evolution(player_id: int, limit: int = 100):
    """Fetch chronological score_logs for plotting points evolution."""
    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, score, delta, to_char(recorded_at AT TIME ZONE 'UTC', 'MM-DD HH24:MI')
                FROM score_logs
                WHERE player_id = %s
                ORDER BY recorded_at ASC, id ASC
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
    f_title = ("Segoe UI", 17, "bold")
    f_sub = ("Segoe UI", 9)

    style.configure("App.TFrame", background=BG_APP)
    style.configure("Card.TFrame", background=BG_CARD)
    style.configure("CardHeader.TFrame", background=BG_CARD_HEADER)
    style.configure("Elevated.TFrame", background=BG_ELEVATED)

    style.configure("Title.TLabel", background=BG_CARD, foreground=FG_PRIMARY, font=f_title)
    style.configure("Subtitle.TLabel", background=BG_CARD, foreground=FG_SECONDARY, font=f_sub)
    style.configure("SectionTitle.TLabel", background=BG_CARD_HEADER, foreground=FG_PRIMARY, font=("Segoe UI", 10, "bold"))
    style.configure("SectionMeta.TLabel", background=BG_CARD_HEADER, foreground=FG_MUTED, font=("Segoe UI", 8, "bold"))
    style.configure("FieldLabel.TLabel", background=BG_CARD, foreground=FG_SECONDARY, font=("Segoe UI", 9, "bold"))
    style.configure("MutedCard.TLabel", background=BG_CARD, foreground=FG_SECONDARY, font=f_sub)
    style.configure("Online.TLabel", background="#0c261d", foreground="#34d399", font=("Segoe UI", 9, "bold"))
    style.configure("Syncing.TLabel", background="#13253a", foreground=ACCENT_CYAN, font=("Segoe UI", 9, "bold"))

    style.configure(
        "TEntry",
        fieldbackground=BG_INPUT,
        foreground=FG_PRIMARY,
        insertcolor=ACCENT_CYAN,
        bordercolor=BORDER,
        lightcolor=BORDER,
        darkcolor=BORDER,
        padding=(10, 7),
        font=f_base,
    )
    style.map("TEntry", bordercolor=[("focus", ACCENT_CYAN)])

    style.configure(
        "TSpinbox",
        fieldbackground=BG_INPUT,
        background=BG_ELEVATED,
        foreground=FG_PRIMARY,
        arrowcolor="#fbbf24",
        bordercolor=BORDER,
        lightcolor=BORDER,
        darkcolor=BORDER,
        padding=(6, 5),
        font=f_bold,
    )
    style.map("TSpinbox", bordercolor=[("focus", "#fbbf24")])

    style.configure(
        "TCombobox",
        fieldbackground=BG_INPUT,
        background=BG_ELEVATED,
        foreground=FG_PRIMARY,
        arrowcolor=ACCENT_CYAN,
        bordercolor=BORDER,
        lightcolor=BORDER,
        darkcolor=BORDER,
        padding=(8, 6),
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
        padding=(12, 7),
        font=f_base,
    )
    style.map("TButton", background=[("active", "#28334d"), ("pressed", BORDER)])

    style.configure(
        "Primary.TButton",
        background=ACCENT_BLUE,
        foreground="#ffffff",
        bordercolor=ACCENT_BLUE,
        lightcolor=ACCENT_BLUE,
        darkcolor=ACCENT_BLUE,
        padding=(16, 7),
        font=f_bold,
    )
    style.map("Primary.TButton", background=[("active", ACCENT_BLUE_HOVER), ("pressed", ACCENT_BLUE_HOVER)])

    style.configure(
        "Sort.TButton",
        background="#162538",
        foreground=ACCENT_CYAN,
        bordercolor="#26496b",
        lightcolor="#162538",
        darkcolor="#162538",
        padding=(12, 7),
        font=f_bold,
    )
    style.map("Sort.TButton", background=[("active", "#1e3550"), ("pressed", "#162538")])

    style.configure(
        "Croissant.TButton",
        background="#33200c",
        foreground="#fbbf24",
        bordercolor="#92400e",
        lightcolor="#33200c",
        darkcolor="#33200c",
        padding=(14, 7),
        font=f_bold,
    )
    style.map("Croissant.TButton", background=[("active", "#b45309"), ("pressed", "#92400e")])

    style.configure(
        "Danger.TButton",
        background="#2e1219",
        foreground="#fda4af",
        bordercolor="#7f1d1d",
        lightcolor="#2e1219",
        darkcolor="#2e1219",
        padding=(12, 7),
        font=f_base,
    )
    style.map("Danger.TButton", background=[("active", DANGER), ("pressed", DANGER)])

    style.configure(
        "Treeview",
        background=BG_INPUT,
        foreground=FG_PRIMARY,
        fieldbackground=BG_INPUT,
        bordercolor=BORDER,
        rowheight=36,
        font=f_base,
    )
    style.configure(
        "Treeview.Heading",
        background=BG_CARD_HEADER,
        foreground=ACCENT_CYAN,
        bordercolor=BORDER,
        relief="flat",
        padding=(10, 9),
        font=f_bold,
    )
    style.map("Treeview.Heading", background=[("active", "#222b42")])
    style.map("Treeview", background=[("selected", BG_SELECTED)], foreground=[("selected", "#ffffff")])

    style.configure(
        "Vertical.TScrollbar",
        background=BG_ELEVATED,
        troughcolor=BG_INPUT,
        bordercolor=BORDER,
        arrowcolor=FG_SECONDARY,
    )


class DivCard(tk.Frame):
    """Web-style bordered container ('div') with optional header bar."""

    def __init__(self, parent, title: str | None = None, meta: str | None = None, padx: int = 18, pady: int = 14):
        super().__init__(
            parent,
            bg=BG_CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        if title:
            header = tk.Frame(self, bg=BG_CARD_HEADER, padx=padx, pady=10)
            header.pack(fill=tk.X)
            tk.Frame(self, bg=BORDER_SUBTLE, height=1).pack(fill=tk.X)
            tk.Label(
                header,
                text=title,
                bg=BG_CARD_HEADER,
                fg=FG_PRIMARY,
                font=("Segoe UI", 10, "bold"),
            ).pack(side=tk.LEFT)
            if meta:
                tk.Label(
                    header,
                    text=meta.upper(),
                    bg=BG_CARD_HEADER,
                    fg=ACCENT_CYAN,
                    font=("Segoe UI", 8, "bold"),
                ).pack(side=tk.RIGHT)

        self.body = tk.Frame(self, bg=BG_CARD, padx=padx, pady=pady)
        self.body.pack(fill=tk.BOTH, expand=True)


class StatDiv(tk.Frame):
    """Web-style KPI div card with a colored top accent bar."""

    def __init__(self, parent, title: str, initial_value: str, accent: str = ACCENT_CYAN):
        super().__init__(
            parent,
            bg=BG_CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        tk.Frame(self, bg=accent, height=3).pack(fill=tk.X)

        inner = tk.Frame(self, bg=BG_CARD, padx=16, pady=12)
        inner.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            inner,
            text=title.upper(),
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 8, "bold"),
        ).pack(anchor=tk.W)

        self.value_label = tk.Label(
            inner,
            text=initial_value,
            bg=BG_CARD,
            fg=accent,
            font=("Segoe UI", 16, "bold"),
        )
        self.value_label.pack(anchor=tk.W, pady=(4, 0))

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
        self.geometry("560x400")
        self.minsize(480, 320)
        self.configure(bg=BG_APP)
        apply_window_icon(self)
        self.transient(parent)

        card = DivCard(self, title=f"Score Logs • {player_name} (#{player_id})", meta="Append-Only UTC", padx=16, pady=14)
        card.pack(fill=tk.BOTH, expand=True, padx=14, pady=14)

        tree = ttk.Treeview(card.body, columns=("id", "score", "delta", "time"), show="headings", height=10)
        tree.heading("id", text="Log #")
        tree.heading("score", text="Score After")
        tree.heading("delta", text="Change")
        tree.heading("time", text="Recorded At (UTC)")
        tree.column("id", width=75, anchor=tk.CENTER)
        tree.column("score", width=115, anchor=tk.E)
        tree.column("delta", width=105, anchor=tk.E)
        tree.column("time", width=185, anchor=tk.CENTER)

        for log_id, score_val, delta_val, ts in logs:
            delta_str = f"+{delta_val}" if delta_val > 0 else str(delta_val)
            tree.insert("", tk.END, values=(log_id, score_val, delta_str, ts))

        tree.pack(fill=tk.BOTH, expand=True)
        ttk.Button(card.body, text="Close", command=self.destroy).pack(anchor=tk.E, pady=(12, 0))


class PlayerStatsDialog(tk.Toplevel):
    """Shows a player's squad contribution and points evolution chart from score_logs."""

    def __init__(self, parent: tk.Tk, player_row: tuple, squad_total_score: int, logs: list):
        super().__init__(parent)
        player_id, player_name, player_role, current_score, joined_at = player_row
        self.title(f"Stats — {player_name} (#{player_id})")
        self.geometry("760x520")
        self.minsize(640, 440)
        self.configure(bg=BG_APP)
        apply_window_icon(self)
        self.transient(parent)

        contribution_pct = (current_score / squad_total_score * 100.0) if squad_total_score > 0 else 0.0
        deltas = [int(r[2]) for r in logs]
        net_delta = sum(deltas) if deltas else 0
        peak_score = max([int(r[1]) for r in logs] + [current_score])

        outer = tk.Frame(self, bg=BG_APP, padx=14, pady=14)
        outer.pack(fill=tk.BOTH, expand=True)

        kpi_row = tk.Frame(outer, bg=BG_APP)
        kpi_row.pack(fill=tk.X, pady=(0, 12))
        kpi_row.columnconfigure((0, 1, 2, 3), weight=1, uniform="pstats")

        StatDiv(kpi_row, "Current Score", f"{current_score} pts", ACCENT_CYAN).grid(row=0, column=0, sticky=tk.EW, padx=(0, 8))
        StatDiv(kpi_row, "Squad Share", f"{contribution_pct:.1f}%", SUCCESS).grid(row=0, column=1, sticky=tk.EW, padx=4)
        StatDiv(kpi_row, "Logged Net Δ", f"{net_delta:+d}", WARNING if net_delta < 0 else ACCENT_INDIGO).grid(row=0, column=2, sticky=tk.EW, padx=4)
        StatDiv(kpi_row, "Peak Logged", f"{peak_score} pts", ACCENT_BLUE).grid(row=0, column=3, sticky=tk.EW, padx=(8, 0))

        card = DivCard(
            outer,
            title=f"Points Evolution • {player_name} [{player_role}]",
            meta=f"Joined {joined_at} • {len(logs)} logs",
            padx=16,
            pady=12,
        )
        card.pack(fill=tk.BOTH, expand=True)

        self.canvas = tk.Canvas(
            card.body,
            bg=BG_INPUT,
            highlightbackground=BORDER,
            highlightthickness=1,
            height=260,
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)

        self.points_meta = []
        self.tooltip = tk.Label(
            card.body,
            text="Hover a point on the chart to inspect exact score, delta, and UTC time.",
            bg=BG_CARD,
            fg=FG_SECONDARY,
            font=("Segoe UI", 9),
        )
        self.tooltip.pack(anchor=tk.W, pady=(10, 0))

        ttk.Button(card.body, text="Close", command=self.destroy).pack(anchor=tk.E, pady=(6, 0))

        self.logs = logs
        self.current_score = current_score
        self.canvas.bind("<Configure>", lambda _e: self._draw_chart())
        self.canvas.bind("<Motion>", self._on_hover)
        self.after(50, self._draw_chart)

    def _draw_chart(self):
        self.canvas.delete("all")
        self.points_meta.clear()

        w = max(self.canvas.winfo_width(), 300)
        h = max(self.canvas.winfo_height(), 180)
        pad_l, pad_r, pad_t, pad_b = 58, 24, 22, 36
        plot_w = max(w - pad_l - pad_r, 10)
        plot_h = max(h - pad_t - pad_b, 10)

        series = [(int(r[1]), int(r[2]), str(r[3])) for r in self.logs]
        if not series:
            series = [(self.current_score, 0, "NOW")]

        scores = [s[0] for s in series]
        min_s = min(scores)
        max_s = max(scores)
        if min_s == max_s:
            min_s = max(0, min_s - 50)
            max_s = max_s + 50
        span = max_s - min_s

        for i in range(5):
            frac = i / 4
            y = pad_t + plot_h * (1 - frac)
            val = int(round(min_s + span * frac))
            self.canvas.create_line(pad_l, y, w - pad_r, y, fill=BORDER_SUBTLE, dash=(3, 3))
            self.canvas.create_text(pad_l - 8, y, text=str(val), anchor=tk.E, fill=FG_MUTED, font=("Segoe UI", 8))

        coords = []
        count = len(series)
        for idx, (sc, delta, ts) in enumerate(series):
            x = pad_l + (plot_w * idx / (count - 1) if count > 1 else plot_w / 2)
            y = pad_t + plot_h * (1 - (sc - min_s) / span)
            coords.append((x, y, sc, delta, ts))

        if len(coords) >= 2:
            poly = [pad_l, pad_t + plot_h]
            for x, y, *_ in coords:
                poly.extend([x, y])
            poly.extend([coords[-1][0], pad_t + plot_h])
            self.canvas.create_polygon(poly, fill="#13294b", outline="")

            line_pts = []
            for x, y, *_ in coords:
                line_pts.extend([x, y])
            self.canvas.create_line(line_pts, fill=ACCENT_CYAN, width=2.5, smooth=False)

        for idx, (x, y, sc, delta, ts) in enumerate(coords):
            dot_color = SUCCESS if delta > 0 else (DANGER if delta < 0 else ACCENT_CYAN)
            r = 4.5
            self.canvas.create_oval(x - r, y - r, x + r, y + r, fill=dot_color, outline=BG_INPUT, width=1.5)
            self.points_meta.append((x, y, sc, delta, ts))

            if count <= 8 or idx in (0, count - 1) or idx % max(1, count // 6) == 0:
                self.canvas.create_text(x, h - 14, text=ts, fill=FG_MUTED, font=("Segoe UI", 8))

    def _on_hover(self, event):
        for x, y, sc, delta, ts in self.points_meta:
            if (event.x - x) ** 2 + (event.y - y) ** 2 <= 100:
                delta_str = f"{delta:+d}" if delta else "0"
                self.tooltip.configure(text=f"UTC {ts}  •  Score: {sc} pts  •  Change: {delta_str}", fg=FG_PRIMARY)
                return


class EditPlayerDialog(tk.Toplevel):
    """Modal dark dialog for editing a selected player."""

    def __init__(self, parent: tk.Tk, player_row: tuple, on_saved):
        super().__init__(parent)
        self.title(f"Edit Player #{player_row[0]}")
        self.geometry("540x410")
        self.minsize(480, 380)
        self.configure(bg=BG_APP)
        apply_window_icon(self)
        self.transient(parent)
        self.grab_set()

        self.player_id, current_name, current_role, current_score, current_joined = player_row
        self.on_saved = on_saved

        card = DivCard(self, title=f"Edit Player #{self.player_id}", meta="Supabase Sync", padx=20, pady=16)
        card.pack(fill=tk.BOTH, expand=True, padx=16, pady=16)
        card.body.columnconfigure(1, weight=1)

        ttk.Label(card.body, text="Player Name", style="FieldLabel.TLabel").grid(row=0, column=0, sticky=tk.W, pady=7)
        self.name_var = tk.StringVar(value=current_name)
        name_entry = ttk.Entry(card.body, textvariable=self.name_var)
        name_entry.grid(row=0, column=1, sticky=tk.EW, pady=7, padx=(16, 0))
        name_entry.focus_set()

        ttk.Label(card.body, text="Role", style="FieldLabel.TLabel").grid(row=1, column=0, sticky=tk.W, pady=7)
        self.role_var = tk.StringVar(value=current_role if current_role in ROLES else "member")
        role_combo = ttk.Combobox(card.body, textvariable=self.role_var, values=ROLES, state="readonly")
        role_combo.grid(row=1, column=1, sticky=tk.EW, pady=7, padx=(16, 0))

        ttk.Label(card.body, text="Score", style="FieldLabel.TLabel").grid(row=2, column=0, sticky=tk.W, pady=7)
        self.score_var = tk.StringVar(value=str(current_score))
        ttk.Entry(card.body, textvariable=self.score_var).grid(row=2, column=1, sticky=tk.EW, pady=7, padx=(16, 0))

        ttk.Label(card.body, text="Joined Time", style="FieldLabel.TLabel").grid(row=3, column=0, sticky=tk.W, pady=7)
        self.time_var = tk.StringVar(value=current_joined)
        ttk.Entry(card.body, textvariable=self.time_var).grid(row=3, column=1, sticky=tk.EW, pady=7, padx=(16, 0))

        tk.Frame(card.body, bg=BORDER_SUBTLE, height=1).grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=(14, 12))

        btn_row = tk.Frame(card.body, bg=BG_CARD)
        btn_row.grid(row=5, column=0, columnspan=2, sticky=tk.EW)

        self.save_btn = ttk.Button(btn_row, text="Save Changes", style="Primary.TButton", command=self._save)
        self.save_btn.pack(side=tk.RIGHT)
        ttk.Button(btn_row, text="Cancel", command=self.destroy).pack(side=tk.RIGHT, padx=(0, 10))

        self.bind("<Return>", lambda _e: self._save())
        self.bind("<Escape>", lambda _e: self.destroy())

        self.update_idletasks()
        parent.update_idletasks()
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - self.winfo_width()) // 2)
        y = parent.winfo_rooty() + max(0, (parent.winfo_height() - self.winfo_height()) // 2)
        self.geometry(f"+{x}+{y}")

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

            self.winfo_toplevel().after(0, lambda: (self.on_saved(self.player_id, clean_name, clean_role, score_val), self.destroy()))

        threading.Thread(target=worker, daemon=True).start()


class CroissantKickDialog(tk.Toplevel):
    """Dark modal confirmation dialog for batch Croissant kick checks."""

    def __init__(self, parent: tk.Tk, candidates: list, now: datetime):
        super().__init__(parent)
        self.confirmed = False
        self.title("Croissant Kick Check")
        self.geometry("620x360")
        self.minsize(540, 300)
        self.configure(bg=BG_APP)
        apply_window_icon(self)
        self.transient(parent)
        self.grab_set()

        count = len(candidates)
        card = DivCard(
            self,
            title=f"🥐 Croissant Kick Check • Top {count} Lowest Pace",
            meta="Tenure ≥ 1d • Staff Excluded",
            padx=18,
            pady=14,
        )
        card.pack(fill=tk.BOTH, expand=True, padx=14, pady=14)

        tk.Label(
            card.body,
            text=f"These {count} eligible player(s) have the lowest pts/day pace right now:",
            bg=BG_CARD,
            fg=FG_SECONDARY,
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor=tk.W, pady=(0, 10))

        table_wrap = tk.Frame(card.body, bg=BG_INPUT, highlightbackground=BORDER, highlightthickness=1)
        table_wrap.pack(fill=tk.BOTH, expand=True)

        cols = ("slot", "player", "role", "pace", "score", "days", "gain_24h")
        tree = ttk.Treeview(table_wrap, columns=cols, show="headings", height=min(count + 1, 7))
        tree.heading("slot", text="#")
        tree.heading("player", text="Player")
        tree.heading("role", text="Role")
        tree.heading("pace", text="Pts/Day")
        tree.heading("score", text="Score")
        tree.heading("days", text="Tenure")
        tree.heading("gain_24h", text="24h Δ")

        tree.column("slot", width=45, anchor=tk.CENTER)
        tree.column("player", width=170, anchor=tk.W)
        tree.column("role", width=85, anchor=tk.CENTER)
        tree.column("pace", width=95, anchor=tk.E)
        tree.column("score", width=80, anchor=tk.E)
        tree.column("days", width=65, anchor=tk.E)
        tree.column("gain_24h", width=70, anchor=tk.E)

        for idx, cand in enumerate(candidates, start=1):
            cand_id, cand_name, cand_role, cand_score, cand_joined = cand[:5]
            cand_gain = int(cand[5]) if len(cand) > 5 and cand[5] is not None else 0
            cand_days, cand_pace = calc_days_and_pace(int(cand_score), str(cand_joined), now)
            tree.insert(
                "",
                tk.END,
                values=(
                    idx,
                    f"{cand_name} (#{cand_id})",
                    cand_role,
                    f"{cand_pace:.1f}/d",
                    cand_score,
                    f"{cand_days:.1f}d",
                    f"{cand_gain:+d}",
                ),
            )
        tree.pack(fill=tk.BOTH, expand=True)

        footer = tk.Frame(card.body, bg=BG_CARD)
        footer.pack(fill=tk.X, pady=(14, 0))

        tk.Label(
            footer,
            text="This permanently removes them from Supabase.",
            bg=BG_CARD,
            fg="#fda4af",
            font=("Segoe UI", 9, "bold"),
        ).pack(side=tk.LEFT)

        ttk.Button(footer, text="Cancel", command=self.destroy).pack(side=tk.RIGHT)
        ttk.Button(
            footer,
            text=f"🥐 Kick {count} Player{'s' if count != 1 else ''}",
            style="Danger.TButton",
            command=self._confirm,
        ).pack(side=tk.RIGHT, padx=(0, 10))

        self.bind("<Escape>", lambda _e: self.destroy())

        self.update_idletasks()
        parent.update_idletasks()
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - self.winfo_width()) // 2)
        y = parent.winfo_rooty() + max(0, (parent.winfo_height() - self.winfo_height()) // 2)
        self.geometry(f"+{x}+{y}")

    def _confirm(self):
        self.confirmed = True
        self.destroy()


class PlayerTrackerApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(f"Squad Score & Join Tracker  v{APP_VERSION}")
        self.root.geometry("1240x740")
        self.root.minsize(1020, 520)
        self.sort_index = 0
        self.all_rows = []
        self.current_rows = []
        self._busy = False
        self._action_buttons = []
        self.update_banner = None
        self.compact_mode = False
        self._saved_geometry = None

        apply_theme(self.root)
        apply_window_icon(self.root)
        self._build_ui()
        self.refresh_player_list()
        self._check_for_updates_async()

    def _build_ui(self):
        canvas = tk.Frame(self.root, bg=BG_APP, padx=18, pady=16)
        canvas.pack(fill=tk.BOTH, expand=True)

        # --- Header Div ---
        header_card = DivCard(canvas, padx=20, pady=14)
        header_card.pack(fill=tk.X, pady=(0, 14))

        left_hdr = tk.Frame(header_card.body, bg=BG_CARD)
        left_hdr.pack(side=tk.LEFT)
        ttk.Label(left_hdr, text="Squad Score & Join Tracker", style="Title.TLabel").pack(anchor=tk.W)
        self.subtitle_label = ttk.Label(
            left_hdr,
            text=f"v{APP_VERSION}  •  24-Friend Live Leaderboard  •  Append-Only score_logs  •  Smart Kick Check",
            style="Subtitle.TLabel",
        )
        self.subtitle_label.pack(anchor=tk.W, pady=(2, 0))

        right_hdr = tk.Frame(header_card.body, bg=BG_CARD)
        right_hdr.pack(side=tk.RIGHT)

        self.compact_btn = ttk.Button(
            right_hdr,
            text="Focus Mode",
            style="Sort.TButton",
            command=self.toggle_compact_mode,
        )
        self.compact_btn.pack(side=tk.LEFT, padx=(0, 10))

        badge = tk.Frame(
            right_hdr,
            bg="#0c261d",
            highlightbackground="#10b981",
            highlightthickness=1,
            padx=14,
            pady=6,
        )
        badge.pack(side=tk.LEFT)
        self.conn_label = tk.Label(badge, text="● CONNECTED", bg="#0c261d", fg="#34d399", font=("Segoe UI", 9, "bold"))
        self.conn_label.pack()

        # --- Stats Grid Div ---
        self.stats_grid = tk.Frame(canvas, bg=BG_APP)
        self.stats_grid.pack(fill=tk.X, pady=(0, 14))
        self.stats_grid.columnconfigure((0, 1, 2, 3), weight=1, uniform="stats")

        self.stat_roster = StatDiv(self.stats_grid, "Squad Roster", f"0 / {MAX_SQUAD_SIZE}", ACCENT_CYAN)
        self.stat_roster.grid(row=0, column=0, sticky=tk.EW, padx=(0, 10))

        self.stat_top = StatDiv(self.stats_grid, "Top Score", "—", WARNING)
        self.stat_top.grid(row=0, column=1, sticky=tk.EW, padx=5)

        self.stat_avg = StatDiv(self.stats_grid, "Average Score", "0", SUCCESS)
        self.stat_avg.grid(row=0, column=2, sticky=tk.EW, padx=5)

        self.stat_pace = StatDiv(self.stats_grid, "Avg Daily Pace", "0.0 /d", ACCENT_INDIGO)
        self.stat_pace.grid(row=0, column=3, sticky=tk.EW, padx=(10, 0))

        # --- Add Player Div ---
        self.add_card = DivCard(canvas, title="Add Player", meta="Instant Log", padx=20, pady=14)
        self.add_card.pack(fill=tk.X, pady=(0, 14))

        form_grid = tk.Frame(self.add_card.body, bg=BG_CARD)
        form_grid.pack(fill=tk.X)

        ttk.Label(form_grid, text="PLAYER NAME", style="FieldLabel.TLabel").grid(row=0, column=0, sticky=tk.W, pady=(0, 4))
        self.name_entry = ttk.Entry(form_grid, width=26)
        self.name_entry.grid(row=1, column=0, sticky=tk.EW, padx=(0, 14))
        self.name_entry.bind("<Return>", lambda _e: self.handle_add_player())

        ttk.Label(form_grid, text="ROLE", style="FieldLabel.TLabel").grid(row=0, column=1, sticky=tk.W, pady=(0, 4))
        self.role_var = tk.StringVar(value="member")
        self.role_combo = ttk.Combobox(form_grid, textvariable=self.role_var, values=ROLES, state="readonly", width=15)
        self.role_combo.grid(row=1, column=1, sticky=tk.EW, padx=(0, 14))

        ttk.Label(form_grid, text="SCORE", style="FieldLabel.TLabel").grid(row=0, column=2, sticky=tk.W, pady=(0, 4))
        self.score_entry = ttk.Entry(form_grid, width=15)
        self.score_entry.grid(row=1, column=2, sticky=tk.EW, padx=(0, 14))
        self.score_entry.bind("<Return>", lambda _e: self.handle_add_player())

        ttk.Label(form_grid, text="JOINED TIME", style="FieldLabel.TLabel").grid(row=0, column=3, sticky=tk.W, pady=(0, 4))
        self.time_entry = ttk.Entry(form_grid, width=22)
        self.time_entry.grid(row=1, column=3, sticky=tk.EW, padx=(0, 10))
        self.time_entry.insert(0, datetime.now().strftime("%Y-%m-%d %H:%M"))
        self.time_entry.bind("<Return>", lambda _e: self.handle_add_player())

        now_btn = ttk.Button(form_grid, text="Use Now", command=self.fill_current_time)
        now_btn.grid(row=1, column=4, padx=(0, 10))

        add_btn = ttk.Button(form_grid, text="+ Save Player", style="Primary.TButton", command=self.handle_add_player)
        add_btn.grid(row=1, column=5)

        form_grid.columnconfigure(0, weight=2)
        form_grid.columnconfigure(3, weight=1)

        status_bar = tk.Frame(self.add_card.body, bg=BG_CARD)
        status_bar.pack(fill=tk.X, pady=(12, 0))
        self.status_label = tk.Label(
            status_bar,
            text="Ready  •  Every score update appends a new timestamped row to score_logs.",
            bg=BG_CARD,
            fg=FG_SECONDARY,
            font=("Segoe UI", 9),
        )
        self.status_label.pack(side=tk.LEFT)

        # --- Leaderboard & Kick Check Div ---
        self.board_card = DivCard(canvas, title="Leaderboard & Kick Check", meta="Live Squad", padx=20, pady=14)
        self.board_card.pack(fill=tk.BOTH, expand=True)

        self.board_controls = tk.Frame(self.board_card.body, bg=BG_CARD)
        self.board_controls.pack(fill=tk.X)

        filter_bar = tk.Frame(self.board_controls, bg=BG_CARD)
        filter_bar.pack(fill=tk.X, pady=(0, 12))

        ttk.Label(filter_bar, text="SEARCH", style="FieldLabel.TLabel").pack(side=tk.LEFT, padx=(0, 8))
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_args: self._render_rows())
        ttk.Entry(filter_bar, textvariable=self.search_var, width=24).pack(side=tk.LEFT, padx=(0, 8))

        clear_btn = ttk.Button(filter_bar, text="Clear", command=self.clear_search)
        clear_btn.pack(side=tk.LEFT, padx=(0, 8))

        refresh_btn = ttk.Button(filter_bar, text="Refresh", command=self.refresh_player_list)
        refresh_btn.pack(side=tk.LEFT, padx=(0, 12))

        self.sort_btn = ttk.Button(filter_bar, text=SORT_MODES[0][1], style="Sort.TButton", command=self.cycle_sort_mode)
        self.sort_btn.pack(side=tk.LEFT)

        self.count_label = tk.Label(filter_bar, text="Showing 0 player(s)", bg=BG_CARD, fg=FG_SECONDARY, font=("Segoe UI", 9, "bold"))
        self.count_label.pack(side=tk.RIGHT)

        action_bar = tk.Frame(self.board_controls, bg=BG_CARD)
        action_bar.pack(fill=tk.X, pady=(0, 12))

        plus_btn = ttk.Button(action_bar, text=f"+{SCORE_STEP} Pts", command=lambda: self.adjust_selected_score(SCORE_STEP))
        plus_btn.pack(side=tk.LEFT, padx=(0, 6))

        minus_btn = ttk.Button(action_bar, text=f"-{SCORE_STEP} Pts", command=lambda: self.adjust_selected_score(-SCORE_STEP))
        minus_btn.pack(side=tk.LEFT, padx=(0, 14))

        edit_btn = ttk.Button(action_bar, text="Edit", command=self.handle_edit_player)
        edit_btn.pack(side=tk.LEFT, padx=(0, 8))

        history_btn = ttk.Button(action_bar, text="History", command=self.handle_view_history)
        history_btn.pack(side=tk.LEFT, padx=(0, 8))

        stats_btn = ttk.Button(action_bar, text="Stats", command=self.handle_view_stats)
        stats_btn.pack(side=tk.LEFT, padx=(0, 8))

        delete_btn = ttk.Button(action_bar, text="Delete", style="Danger.TButton", command=self.handle_delete_player)
        delete_btn.pack(side=tk.LEFT)

        kick_group = tk.Frame(action_bar, bg=BG_CARD)
        kick_group.pack(side=tk.RIGHT)

        tk.Label(
            kick_group,
            text="KICK #",
            bg=BG_CARD,
            fg="#fbbf24",
            font=("Segoe UI", 8, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 6))

        self.kick_count_var = tk.StringVar(value="1")
        self.kick_count_var.trace_add("write", lambda *_args: self._render_rows())
        self.kick_count_spin = ttk.Spinbox(
            kick_group,
            from_=1,
            to=MAX_SQUAD_SIZE,
            textvariable=self.kick_count_var,
            width=4,
            justify=tk.CENTER,
        )
        self.kick_count_spin.pack(side=tk.LEFT, padx=(0, 8))

        kick_btn = ttk.Button(
            kick_group,
            text="🥐 Croissant (Kick Check)",
            style="Croissant.TButton",
            command=self.handle_croissant_kick,
        )
        kick_btn.pack(side=tk.LEFT)

        self._action_buttons = [
            add_btn,
            refresh_btn,
            self.sort_btn,
            plus_btn,
            minus_btn,
            edit_btn,
            history_btn,
            stats_btn,
            delete_btn,
            kick_btn,
            self.kick_count_spin,
        ]

        table_div = tk.Frame(
            self.board_card.body,
            bg=BG_INPUT,
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        table_div.pack(fill=tk.BOTH, expand=True)

        columns = ("rank", "id", "name", "role", "score", "gain_24h", "pts_day", "joined_at")
        self.tree = ttk.Treeview(table_div, columns=columns, show="headings", height=11)
        self.tree.heading("rank", text="Rank")
        self.tree.heading("id", text="ID")
        self.tree.heading("name", text="Player Name")
        self.tree.heading("role", text="Role")
        self.tree.heading("score", text="Score ⇅", command=lambda: self.set_sort_family("points"))
        self.tree.heading("gain_24h", text="24h Δ ⇅", command=lambda: self.set_sort_family("gain_24h"))
        self.tree.heading("pts_day", text="Pts/Day ⇅", command=lambda: self.set_sort_family("pace"))
        self.tree.heading("joined_at", text="Joined At ⇅", command=lambda: self.set_sort_family("gain_24h"))

        self.tree.column("rank", width=70, anchor=tk.CENTER)
        self.tree.column("id", width=55, anchor=tk.CENTER)
        self.tree.column("name", width=230, anchor=tk.W)
        self.tree.column("role", width=115, anchor=tk.CENTER)
        self.tree.column("score", width=110, anchor=tk.E)
        self.tree.column("gain_24h", width=100, anchor=tk.E)
        self.tree.column("pts_day", width=115, anchor=tk.E)
        self.tree.column("joined_at", width=180, anchor=tk.CENTER)

        self.tree.tag_configure("odd", background=BG_INPUT)
        self.tree.tag_configure("even", background=BG_ROW_ALT)
        self.tree.tag_configure("role_owner", foreground="#fbbf24")
        self.tree.tag_configure("role_employer", foreground=ACCENT_CYAN)
        self.tree.tag_configure("kick_risk", foreground="#f87171")

        self.tree.bind("<Double-1>", lambda _e: self.handle_edit_player())
        self.tree.bind("<Delete>", lambda _e: self.handle_delete_player())

        scrollbar = ttk.Scrollbar(table_div, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

    def toggle_compact_mode(self):
        self.compact_mode = not self.compact_mode

        if self.compact_mode:
            self._saved_geometry = self.root.geometry()
            self.subtitle_label.pack_forget()
            self.stats_grid.pack_forget()
            self.add_card.pack_forget()
            self.board_controls.pack_forget()
            self.compact_btn.configure(text="Full View")

            try:
                dims, pos = self._saved_geometry.split("+", 1)
                w_str, h_str = dims.split("x", 1)
                new_h = min(int(h_str), 540)
                self.root.geometry(f"{w_str}x{new_h}+{pos}")
            except Exception:
                pass
        else:
            self.stats_grid.pack(fill=tk.X, pady=(0, 14), before=self.board_card)
            self.add_card.pack(fill=tk.X, pady=(0, 14), before=self.board_card)
            self.subtitle_label.pack(anchor=tk.W, pady=(2, 0))
            self.board_controls.pack(fill=tk.X, before=self.tree.master)
            self.compact_btn.configure(text="Focus Mode")

            if self._saved_geometry:
                try:
                    self.root.geometry(self._saved_geometry)
                except Exception:
                    pass

    def _get_kick_count(self, silent: bool = True) -> int:
        raw = self.kick_count_var.get().strip()
        try:
            val = int(raw)
        except ValueError:
            if not silent:
                messagebox.showwarning("Invalid Kick Count", "Kick count must be a whole number (1 or more).")
            return 1
        if val < 1:
            if not silent:
                messagebox.showwarning("Invalid Kick Count", "Kick count must be at least 1.")
            return 1
        return min(val, MAX_SQUAD_SIZE)

    def _check_for_updates_async(self):
        def worker():
            meta = fetch_latest_app_meta()
            if not meta:
                return
            latest_ver, download_url, notes = meta
            if parse_version(latest_ver) > parse_version(APP_VERSION):
                self.root.after(0, lambda: self._show_update_banner(latest_ver, download_url, notes))

        threading.Thread(target=worker, daemon=True).start()

    def _show_update_banner(self, latest_ver: str, download_url: str, notes: str):
        if self.update_banner is not None:
            return

        children = self.root.winfo_children()
        before_widget = children[0] if children else None

        banner = tk.Frame(
            self.root,
            bg="#1e1b4b",
            highlightbackground="#6366f1",
            highlightthickness=1,
            padx=18,
            pady=9,
        )
        if before_widget is not None:
            banner.pack(side=tk.TOP, fill=tk.X, before=before_widget)
        else:
            banner.pack(side=tk.TOP, fill=tk.X)
        self.update_banner = banner

        msg = f"Update available: v{latest_ver} (you have v{APP_VERSION})"
        if notes:
            msg += f" — {notes}"

        status_lbl = tk.Label(
            banner,
            text=msg,
            bg="#1e1b4b",
            fg="#e0e7ff",
            font=("Segoe UI", 9, "bold"),
        )
        status_lbl.pack(side=tk.LEFT)

        ttk.Button(banner, text="Dismiss", command=banner.destroy).pack(side=tk.RIGHT, padx=(8, 0))
        target_url = (download_url or DEFAULT_DOWNLOAD_URL).strip()
        if target_url:
            update_btn = ttk.Button(banner, text="Update Now", style="Primary.TButton")
            update_btn.configure(
                command=lambda: self._start_self_update(latest_ver, target_url, status_lbl, update_btn)
            )
            update_btn.pack(side=tk.RIGHT)

    def _start_self_update(
        self,
        latest_ver: str,
        download_url: str,
        status_lbl: tk.Label,
        update_btn: ttk.Button,
    ):
        if not getattr(sys, "frozen", False):
            messagebox.showinfo(
                "Dev Mode",
                "Self-replace only runs from a packaged SquadTracker.exe build.",
            )
            return

        if "/tree/" in download_url and not download_url.lower().endswith(".exe"):
            webbrowser.open(download_url)
            status_lbl.configure(text="Opened GitHub folder in browser (set a direct .exe URL for auto-stream).")
            return

        update_btn.configure(state=tk.DISABLED, text="Downloading...")
        current_exe = os.path.abspath(sys.executable)
        staging_exe = os.path.join(tempfile.gettempdir(), f"SquadTracker_v{latest_ver}.exe")
        updater_bat = os.path.join(tempfile.gettempdir(), "squadtracker_apply_update.bat")
        pid = os.getpid()

        def worker():
            try:
                req = urllib.request.Request(download_url, headers={"User-Agent": "SquadTracker-Updater"})
                with urllib.request.urlopen(req, timeout=30) as resp, open(staging_exe, "wb") as out:
                    total = int(resp.headers.get("Content-Length") or 0)
                    downloaded = 0
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        out.write(chunk)
                        downloaded += len(chunk)
                        if total > 0:
                            pct = int(downloaded * 100 / total)
                            self.root.after(0, lambda p=pct: status_lbl.configure(text=f"Downloading v{latest_ver}... {p}%"))

                script = f"""@echo off
setlocal
:waitloop
tasklist /FI "PID eq {pid}" 2>NUL | find "{pid}" >NUL
if not errorlevel 1 (
    timeout /t 1 /nobreak >NUL
    goto waitloop
)
copy /Y "{staging_exe}" "{current_exe}" >NUL
start "" "{current_exe}"
del "{staging_exe}" >NUL 2>&1
del "%~f0" >NUL 2>&1
"""
                with open(updater_bat, "w", encoding="utf-8") as f:
                    f.write(script)

                creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                    subprocess, "DETACHED_PROCESS", 0
                )
                subprocess.Popen(["cmd.exe", "/c", updater_bat], creationflags=creation_flags, close_fds=True)

                def finish_and_exit():
                    db.close()
                    self.root.destroy()

                self.root.after(0, finish_and_exit)
            except Exception as exc:
                self.root.after(
                    0,
                    lambda: (
                        update_btn.configure(state=tk.NORMAL, text="Update Now"),
                        status_lbl.configure(text=f"Update failed: {exc}"),
                    ),
                )

        threading.Thread(target=worker, daemon=True).start()

    def _set_busy(self, busy: bool, status_text: str | None = None):
        self._busy = busy
        state = tk.DISABLED if busy else tk.NORMAL
        for btn in self._action_buttons:
            btn.configure(state=state)
        if status_text:
            self._set_status(status_text, ACCENT_CYAN if busy else FG_SECONDARY)
        self.conn_label.configure(
            text="● SYNCING..." if busy else "● CONNECTED",
            fg=ACCENT_CYAN if busy else "#34d399",
        )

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
        if SORT_MODES[self.sort_index][0] in ("pace_asc", "pace_desc", "gain_24h_desc", "gain_24h_asc"):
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
            self.sort_index = 6 if current_key == "gain_24h_desc" else 5
            self._apply_sort_button_label()
            self._render_rows()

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
        self.stat_pace.set_value(f"{round(sum(paces) / len(paces), 1)} /d", ACCENT_INDIGO)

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
            self._render_rows(preserve_id=player_id, keep_focus=True)
            self._set_status(f"{player_name}: {current_score} -> {new_score} pts (appended to score_logs).", SUCCESS)

        self._run_async("Updating score & log...", db_op, on_done, "Failed to update score.")

    def handle_edit_player(self):
        row = self._get_selected_player()
        if row is None:
            return

        def on_saved(player_id: int, updated_name: str, updated_role: str, updated_score: int):
            self._set_status(f"Updated '{updated_name}' [{updated_role}] ({updated_score} pts).", SUCCESS)
            self.refresh_player_list(preserve_id=player_id, keep_focus=True)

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

    def handle_view_stats(self):
        row = self._get_selected_player()
        if row is None:
            return
        player_id, _, _, _, _ = row
        squad_total = sum(int(r[3]) for r in (self.all_rows or self.current_rows))

        def db_op():
            return fetch_score_evolution(player_id)

        def on_done(logs):
            PlayerStatsDialog(self.root, row, squad_total, logs)

        self._run_async("Loading player stats...", db_op, on_done, "Failed to load player stats.")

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
    def _has_min_tenure(joined_at: str, now: datetime, min_days: float = MIN_KICK_TENURE_DAYS) -> bool:
        try:
            joined_dt = datetime.strptime(str(joined_at).strip(), "%Y-%m-%d %H:%M")
            return (now - joined_dt).total_seconds() >= min_days * 86400.0
        except ValueError:
            return True

    @staticmethod
    def _is_excluded_kick_role(role: str | None) -> bool:
        return (role or "").strip().lower() in EXCLUDED_KICK_ROLES

    @classmethod
    def _pick_kick_candidates(
        cls,
        rows: list,
        now: datetime,
        count: int = 1,
        min_days: float = MIN_KICK_TENURE_DAYS,
    ):
        """Exclude owners/officers/staff; require >= 1d tenure; return lowest N by (pace, score)."""
        eligible = [
            r for r in rows
            if not cls._is_excluded_kick_role(r[2]) and cls._has_min_tenure(r[4], now, min_days)
        ]
        if not eligible:
            return []

        def kick_key(r):
            score = int(r[3])
            _, pace = calc_days_and_pace(score, str(r[4]), now)
            return (pace, score)

        ranked = sorted(eligible, key=kick_key)
        return ranked[: max(1, count)]

    @classmethod
    def _pick_kick_candidate(cls, rows: list, now: datetime, min_days: float = MIN_KICK_TENURE_DAYS):
        candidates = cls._pick_kick_candidates(rows, now, count=1, min_days=min_days)
        return candidates[0] if candidates else None

    def _focus_player_row(self, player_id: int, focus_tree: bool = False):
        for item in self.tree.get_children():
            vals = self.tree.item(item, "values")
            if vals and int(vals[1]) == player_id:
                self.tree.selection_set(item)
                self.tree.focus(item)
                self.tree.see(item)
                if focus_tree:
                    self.tree.focus_set()
                break

    def handle_croissant_kick(self):
        rows_pool = self.current_rows or self.all_rows
        if not rows_pool:
            messagebox.showinfo("Croissant Kick Check", "No players in the list to check.")
            return

        kick_count = self._get_kick_count(silent=False)
        now = datetime.now()
        candidates = self._pick_kick_candidates(rows_pool, now, count=kick_count)
        if not candidates:
            messagebox.showinfo(
                "Croissant Kick Check",
                "No eligible kick candidates — owners/officers are excluded, or everyone has < 24h tenure.",
            )
            return

        self._focus_player_row(candidates[0][0])

        dialog = CroissantKickDialog(self.root, candidates, now)
        self.root.wait_window(dialog)
        if not dialog.confirmed:
            preview = ", ".join(
                f"{r[1]} ({calc_days_and_pace(int(r[3]), str(r[4]), now)[1]:.1f}/d)"
                for r in candidates
            )
            self._set_status(f"Kick candidates ({len(candidates)}): {preview}.", WARNING)
            return

        target_ids = [int(c[0]) for c in candidates]
        target_names = [str(c[1]) for c in candidates]

        def db_op():
            delete_players(target_ids)
            return fetch_players(SORT_MODES[self.sort_index][2])

        def on_done(rows):
            self.all_rows = rows
            self._render_rows()
            self._set_status(f"🥐 Kicked {len(target_names)} player(s): {', '.join(target_names)}.", WARNING)

        self._run_async(f"Kicking {len(target_ids)} player(s)...", db_op, on_done, "Failed to kick players.")

    def refresh_player_list(self, preserve_id: int | None = None, keep_focus: bool = False):
        order_clause = SORT_MODES[self.sort_index][2]
        selected = self._get_selected_player(silent=True) if preserve_id is None else None
        target_id = preserve_id if preserve_id is not None else (selected[0] if selected else None)

        def db_op():
            return fetch_players(order_clause)

        def on_done(rows):
            self.all_rows = rows
            self._render_rows(preserve_id=target_id, keep_focus=keep_focus)

        self._run_async("Refreshing leaderboard...", db_op, on_done, "Could not load players.")

    def _render_rows(self, preserve_id: int | None = None, keep_focus: bool = False):
        selected = self._get_selected_player(silent=True) if preserve_id is None else None
        target_id = preserve_id if preserve_id is not None else (selected[0] if selected else None)
        top_fraction = self.tree.yview()[0] if self.tree.get_children() else None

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
        elif sort_key == "gain_24h_desc":
            rows = sorted(
                rows,
                key=lambda r: (
                    -(int(r[5]) if len(r) > 5 and r[5] is not None else 0),
                    -int(r[3]),
                    str(r[1]).lower(),
                ),
            )
        elif sort_key == "gain_24h_asc":
            rows = sorted(
                rows,
                key=lambda r: (
                    int(r[5]) if len(r) > 5 and r[5] is not None else 0,
                    int(r[3]),
                    str(r[1]).lower(),
                ),
            )

        for item in self.tree.get_children():
            self.tree.delete(item)

        self.current_rows = rows

        kick_count = self._get_kick_count(silent=True)
        candidates = self._pick_kick_candidates(rows, now, count=kick_count) if len(rows) > 1 else []
        risk_ids = {int(c[0]) for c in candidates}

        for idx, row in enumerate(rows, start=1):
            player_id, player_name, player_role, player_score, joined_at = row[:5]
            gain_24h = int(row[5]) if len(row) > 5 and row[5] is not None else 0
            _, pace = calc_days_and_pace(int(player_score), str(joined_at), now)

            tags = ["even" if idx % 2 == 0 else "odd"]
            if int(player_id) in risk_ids:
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
        self.count_label.configure(text=f"Showing {len(rows)} player(s)  •  Kick check: {len(risk_ids)}")

        if target_id is not None:
            self._focus_player_row(target_id, focus_tree=keep_focus)
        elif top_fraction is not None:
            self.tree.yview_moveto(top_fraction)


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

# don't delete this
# !pyinstaller --noconfirm --onefile --windowed --name "SquadTracker" --icon "icon.ico" --add-data "icon.ico;." --collect-all psycopg --collect-all psycopg_binary main.py