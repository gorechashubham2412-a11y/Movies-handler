#!/usr/bin/env python3
"""
Movie Vault — a personal movie & TV-series library for Windows.

Keep track of your movies (video files) and series, with cover images,
extra details and your own personal ratings. Click any movie to play it
instantly in VLC; open a series to browse its seasons and episodes.

Series episode adding:
  * Single episode        -> Add Episode
  * Combined season batch -> Add Season Episodes (pick many files at once)

Data is stored in JSON files next to this script (data/movies.json).
No external services, no internet needed. Everything runs locally.

Run it with:
    python movie_vault.py
"""

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
import urllib.request
import uuid

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from PIL import (
    Image,
    ImageDraw,
    ImageEnhance,
    ImageFilter,
    ImageFont,
    ImageOps,
    ImageTk,
)

# --------------------------------------------------------------------------- #
#  Paths & constants
# --------------------------------------------------------------------------- #
APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(APP_DIR, "data")
COVERS_DIR = os.path.join(DATA_DIR, "covers")
DB_FILE = os.path.join(DATA_DIR, "movies.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")

THUMB_W, THUMB_H = 192, 278      # 2:3-ish Netflix poster size
CARD_W = 212                     # width of a card slot on the grid
PAD = 14                         # spacing between cards
HERO_H = 260                     # featured hero banner height

DEFAULT_VLC_CANDIDATES = [
    r"C:\Program Files\VideoLAN\VLC\vlc.exe",
    r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
]

KIND_MOVIE = "movie"
KIND_SERIES = "series"

VIDEO_FILETYPES = [
    ("Video files",
     "*.mp4 *.mkv *.avi *.mov *.wmv *.flv *.webm *.m4v *.mpg *.mpeg *.ts"),
    ("All files", "*.*"),
]

# Netflix-inspired dark theme palette
THEME = {
    "bg": "#141414",
    "nav_bg": "#0b0b0b",
    "surface": "#181818",
    "surface_alt": "#222222",
    "surface_hover": "#2b2b2b",
    "border": "#2a2a2a",
    "border_hover": "#555555",
    "red": "#E50914",
    "red_hover": "#F40612",
    "text": "#FFFFFF",
    "text_sec": "#B3B3B3",
    "text_muted": "#808080",
    "gold": "#F5C518",
    "green": "#46D369",
}


# --------------------------------------------------------------------------- #
#  Small helpers
# --------------------------------------------------------------------------- #
def new_id():
    return uuid.uuid4().hex


def find_vlc_path():
    """Return the path to the VLC executable, or None if not found."""
    for candidate in DEFAULT_VLC_CANDIDATES:
        if candidate and os.path.exists(candidate):
            return candidate
    return shutil.which("vlc")


def rating_stars(value):
    """Render a rating (0-10) as stars + number, e.g. '★★★★★ 7.5'."""
    value = max(0.0, min(10.0, float(value or 0)))
    filled = int(round(value))                 # out of 10
    stars = "\u2605" * filled + "\u2606" * (10 - filled)
    return stars, value


def basename_stem(path):
    return os.path.splitext(os.path.basename(path))[0]


GENRE_OPTIONS = [
    "Action", "Adventure", "Animation", "Biography", "Comedy", "Crime",
    "Documentary", "Drama", "Family", "Fantasy", "History", "Horror",
    "Music", "Mystery", "Romance", "Sci-Fi", "Thriller", "War", "Western",
]


def normalize_genres(value):
    """Return a clean list of genres from a stored value (list or legacy str)."""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(g).strip() for g in value if str(g).strip()]
    text = str(value).strip()
    if not text:
        return []
    parts = re.split(r"[,;|/\u00B7\u2022]+", text)
    return [p.strip() for p in parts if p.strip()]


def genres_text(genres):
    return ", ".join(normalize_genres(genres))


def is_image_url(value):
    return bool(value) and value.strip().lower().startswith(
        ("http://", "https://")
    )


def _cover_cache_path(url):
    digest = hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:24]
    return os.path.join(COVERS_DIR, f"{digest}.png")


def _load_font(size, bold=False):
    """Load a crisp Windows UI font with safe fallback."""
    candidates = (
        ["segoeuib.ttf", "arialbd.ttf"] if bold
        else ["segoeui.ttf", "arial.ttf"]
    )
    for name in candidates:
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


# --------------------------------------------------------------------------- #
#  Series data helpers (kept as pure functions so they are easy to test)
# --------------------------------------------------------------------------- #
def get_episodes(series, season_num):
    """Return the episode list for a season, creating the season if needed."""
    seasons = series.setdefault("seasons", [])
    season_num = int(season_num)
    for s in seasons:
        if int(s.get("number", 0)) == season_num:
            return s["episodes"]
    new_season = {"number": season_num, "episodes": []}
    seasons.append(new_season)
    seasons.sort(key=lambda s: int(s.get("number", 0)))
    return new_season["episodes"]


def _sort_episodes(episodes):
    episodes.sort(key=lambda e: int(e.get("number", 0)))


def add_single_episode(series, season_num, ep_num, title, file_, rating=None,
                       description=""):
    """Add one episode to a series/season. Mutates and returns the series."""
    episodes = get_episodes(series, season_num)
    episodes.append({
        "id": new_id(),
        "number": int(ep_num),
        "title": title or basename_stem(file_),
        "file": file_,
        "rating": rating,
        "description": description,
    })
    _sort_episodes(episodes)
    return series


def add_season_episodes(series, season_num, start_num, files, prefix=""):
    """Add a batch of episodes (combined season) to a series. Returns count."""
    start_num = int(start_num)
    episodes = get_episodes(series, season_num)
    added = 0
    for idx, file_ in enumerate(files):
        number = start_num + idx
        title = (prefix + str(number)) if prefix else basename_stem(file_)
        episodes.append({
            "id": new_id(),
            "number": number,
            "title": title,
            "file": file_,
            "rating": None,
            "description": "",
        })
        added += 1
    _sort_episodes(episodes)
    return added


def series_stats(series):
    """Return (season_count, episode_count) for a series."""
    seasons = series.get("seasons", []) or []
    eps = sum(len(s.get("episodes", []) or []) for s in seasons)
    return len(seasons), eps


# --------------------------------------------------------------------------- #
#  UI widget helpers (Netflix flat buttons & dark inputs)
# --------------------------------------------------------------------------- #
def make_btn(parent, text, command, variant="secondary", padx=14, pady=6,
             font_size=10, bold=True):
    """Create a flat, hover-animated Netflix-style button."""
    palettes = {
        "primary": (THEME["red"], THEME["red_hover"], "#FFFFFF"),
        "white": ("#FFFFFF", "#E2E2E2", "#141414"),
        "secondary": ("#2a2a2a", "#3c3c3c", "#FFFFFF"),
        "ghost": (THEME["surface"], "#2c2c2c", THEME["text_sec"]),
        "danger": ("#241818", THEME["red"], "#FFFFFF"),
    }
    bg, hover_bg, fg = palettes.get(variant, palettes["secondary"])
    weight = "bold" if bold else "normal"
    btn = tk.Label(
        parent,
        text=text,
        bg=bg,
        fg=fg,
        font=("Segoe UI", font_size, weight),
        padx=padx,
        pady=pady,
        cursor="hand2",
    )
    btn._base_bg = bg
    btn._hover_bg = hover_bg

    def on_enter(_e):
        btn.configure(bg=btn._hover_bg)

    def on_leave(_e):
        btn.configure(bg=btn._base_bg)

    def on_click(_e):
        if callable(command):
            command()

    btn.bind("<Enter>", on_enter)
    btn.bind("<Leave>", on_leave)
    btn.bind("<Button-1>", on_click)
    return btn


def make_entry(parent, textvariable, width=None, font_size=10):
    """Create a sleek dark-themed Entry widget."""
    kw = {}
    if width is not None:
        kw["width"] = width
    entry = tk.Entry(
        parent,
        textvariable=textvariable,
        bg=THEME["surface_alt"],
        fg=THEME["text"],
        insertbackground=THEME["text"],
        selectbackground=THEME["red"],
        selectforeground="#FFFFFF",
        relief="flat",
        bd=6,
        highlightthickness=1,
        highlightbackground="#333333",
        highlightcolor=THEME["red"],
        font=("Segoe UI", font_size),
        **kw,
    )
    return entry


def configure_dark_toplevel(win, title, geometry=None):
    """Apply consistent Netflix dark styling to a dialog window."""
    win.title(title)
    win.configure(bg=THEME["bg"])
    if geometry:
        win.geometry(geometry)


# --------------------------------------------------------------------------- #
#  The application
# --------------------------------------------------------------------------- #
class MovieApp:
    def __init__(self, root):
        self.root = root
        os.makedirs(DATA_DIR, exist_ok=True)
        os.makedirs(COVERS_DIR, exist_ok=True)

        self.movies = self.load_db()
        self.settings = self.load_settings()
        self._thumbs = {}          # movie id -> PhotoImage (keep references!)
        self._hero_photo = None    # keep hero backdrop reference!
        self._fetching_urls = set()
        self._failed_urls = set()
        self._filter_kind = "all"  # "all", "movie", "series"
        self._sort_mode = "default"
        self._last_hero_width = 0

        self._style()
        self.build_ui()
        self.render_cards()
        self.update_status()

    # ---- persistence ------------------------------------------------------- #
    def load_db(self):
        if os.path.exists(DB_FILE):
            with open(DB_FILE, encoding="utf-8") as fh:
                data = json.load(fh)
                if isinstance(data, list):
                    return data
        return []

    def save_db(self):
        with open(DB_FILE, "w", encoding="utf-8") as fh:
            json.dump(self.movies, fh, ensure_ascii=False, indent=2)

    def load_settings(self):
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, encoding="utf-8") as fh:
                return json.load(fh)
        return {}

    def save_settings(self):
        with open(SETTINGS_FILE, "w", encoding="utf-8") as fh:
            json.dump(self.settings, fh, ensure_ascii=False, indent=2)

    def vlc_path(self):
        return self.settings.get("vlc_path") or find_vlc_path()

    # ---- styling ----------------------------------------------------------- #
    def _style(self):
        self.root.configure(bg=THEME["bg"])
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure("App.TFrame", background=THEME["bg"])
        style.configure("Dark.TLabel", background=THEME["bg"],
                        foreground=THEME["text_sec"], font=("Segoe UI", 9))
        style.configure("Rate.TLabel", background=THEME["bg"],
                        foreground=THEME["gold"], font=("Segoe UI", 10, "bold"))

        # Dark themed vertical scrollbar
        style.configure(
            "Dark.Vertical.TScrollbar",
            background="#2c2c2c",
            troughcolor=THEME["bg"],
            bordercolor=THEME["bg"],
            arrowcolor="#888888",
            relief="flat",
        )
        style.map(
            "Dark.Vertical.TScrollbar",
            background=[("active", "#4a4a4a"), ("pressed", THEME["red"])],
        )

        # Dark themed Treeview for SeriesWindow
        style.configure(
            "Netflix.Treeview",
            background=THEME["surface"],
            foreground=THEME["text"],
            fieldbackground=THEME["surface"],
            borderwidth=0,
            rowheight=32,
            font=("Segoe UI", 10),
        )
        style.configure(
            "Netflix.Treeview.Heading",
            background=THEME["nav_bg"],
            foreground=THEME["text_sec"],
            borderwidth=0,
            font=("Segoe UI", 10, "bold"),
            padding=(8, 6),
        )
        style.map(
            "Netflix.Treeview",
            background=[("selected", THEME["red"])],
            foreground=[("selected", "#FFFFFF")],
        )
        style.map(
            "Netflix.Treeview.Heading",
            background=[("active", "#222222")],
        )

        # Dark themed Scale
        style.configure("Dark.Horizontal.TScale", background=THEME["bg"],
                        troughcolor=THEME["surface_alt"])

    # ---- UI build ---------------------------------------------------------- #
    def build_ui(self):
        # 1. Top Netflix Navigation Bar
        navbar = tk.Frame(self.root, bg=THEME["nav_bg"], height=64)
        navbar.pack(fill="x")
        navbar.pack_propagate(False)

        # Left: Brand wordmark + Nav Tabs
        nav_left = tk.Frame(navbar, bg=THEME["nav_bg"])
        nav_left.pack(side="left", padx=(20, 0), fill="y")

        brand = tk.Label(
            nav_left,
            text="MOVIE VAULT",
            bg=THEME["nav_bg"],
            fg=THEME["red"],
            font=("Segoe UI", 16, "bold"),
            cursor="hand2",
        )
        brand.pack(side="left", pady=14)
        brand.bind("<Button-1>", lambda e: self._set_filter("all"))

        tk.Frame(nav_left, bg="#262626", width=1, height=24).pack(
            side="left", padx=(18, 14), pady=20)

        self._nav_tabs = {}
        for key, label in [("all", "Home"), ("movie", "Movies"),
                           ("series", "TV Series")]:
            tab_wrap = tk.Frame(nav_left, bg=THEME["nav_bg"], cursor="hand2")
            tab_wrap.pack(side="left", padx=10, fill="y")

            lbl = tk.Label(
                tab_wrap,
                text=label,
                bg=THEME["nav_bg"],
                fg=THEME["text_sec"],
                font=("Segoe UI", 10),
                cursor="hand2",
            )
            lbl.pack(side="top", pady=(19, 6))

            bar = tk.Frame(tab_wrap, bg=THEME["nav_bg"], height=3)
            bar.pack(side="bottom", fill="x")

            for w in (tab_wrap, lbl, bar):
                w.bind("<Button-1>", lambda e, k=key: self._set_filter(k))

            self._nav_tabs[key] = (lbl, bar)

        # Right: Search + Sort + Action Buttons
        nav_right = tk.Frame(navbar, bg=THEME["nav_bg"])
        nav_right.pack(side="right", padx=(0, 20), fill="y")

        # Action buttons (rightmost)
        btn_wrap = tk.Frame(nav_right, bg=THEME["nav_bg"])
        btn_wrap.pack(side="right", pady=14)

        make_btn(btn_wrap, "+ Movie", self.open_add_dialog,
                 variant="primary", padx=12, pady=5, font_size=9).pack(
                     side="left")
        make_btn(btn_wrap, "+ Series", self.open_add_series_dialog,
                 variant="secondary", padx=12, pady=5, font_size=9).pack(
                     side="left", padx=(8, 0))
        make_btn(btn_wrap, "\u2699", self.open_settings_dialog,
                 variant="secondary", padx=10, pady=5, font_size=10,
                 bold=False).pack(side="left", padx=(8, 0))

        # Sort menu button
        sort_wrap = tk.Frame(nav_right, bg=THEME["nav_bg"])
        sort_wrap.pack(side="right", padx=(0, 12), pady=15)
        self._sort_var = tk.StringVar(value="Sort: Default")
        sort_mb = tk.Menubutton(
            sort_wrap,
            textvariable=self._sort_var,
            bg=THEME["surface_alt"],
            fg=THEME["text_sec"],
            activebackground=THEME["surface_hover"],
            activeforeground=THEME["text"],
            relief="flat",
            bd=0,
            padx=10,
            pady=5,
            font=("Segoe UI", 9),
            cursor="hand2",
        )
        sort_menu = tk.Menu(
            sort_mb,
            tearoff=0,
            bg=THEME["surface_alt"],
            fg=THEME["text"],
            activebackground=THEME["red"],
            activeforeground="#FFFFFF",
            bd=0,
        )
        for mode, label in [
            ("default", "Default Order"),
            ("rating", "Highest Rated"),
            ("year", "Newest First"),
            ("title", "Title (A–Z)"),
        ]:
            sort_menu.add_command(
                label=label,
                command=lambda m=mode, l=label: self._set_sort(m, l),
            )
        sort_mb.configure(menu=sort_menu)
        sort_mb.pack()

        # Search box pill
        search_box = tk.Frame(
            nav_right,
            bg=THEME["surface_alt"],
            highlightthickness=1,
            highlightbackground="#333333",
        )
        search_box.pack(side="right", padx=(0, 12), pady=15)

        tk.Label(
            search_box,
            text="\U0001F50D",
            bg=THEME["surface_alt"],
            fg=THEME["text_muted"],
            font=("Segoe UI", 9),
            padx=8,
        ).pack(side="left")

        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *a: self._on_search_change())
        self.search_entry = tk.Entry(
            search_box,
            textvariable=self.search_var,
            bg=THEME["surface_alt"],
            fg=THEME["text"],
            insertbackground=THEME["text"],
            selectbackground=THEME["red"],
            relief="flat",
            bd=4,
            width=22,
            font=("Segoe UI", 9),
        )
        self.search_entry.pack(side="left")
        self.search_entry.bind("<FocusIn>",
                               lambda e: search_box.configure(
                                   highlightbackground=THEME["red"]))
        self.search_entry.bind("<FocusOut>",
                               lambda e: search_box.configure(
                                   highlightbackground="#333333"))

        self._clear_btn = tk.Label(
            search_box,
            text="\u2715",
            bg=THEME["surface_alt"],
            fg=THEME["text_muted"],
            font=("Segoe UI", 8, "bold"),
            padx=6,
            cursor="hand2",
        )
        self._clear_btn.bind("<Button-1>", lambda e: self.search_var.set(""))

        # Subtle divider under navbar
        tk.Frame(self.root, bg="#1f1f1f", height=1).pack(fill="x")

        # 2. Main scrollable area
        canvas_frame = tk.Frame(self.root, bg=THEME["bg"])
        canvas_frame.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(canvas_frame, bg=THEME["bg"],
                                highlightthickness=0, bd=0)
        vsb = ttk.Scrollbar(canvas_frame, orient="vertical",
                             command=self.canvas.yview,
                             style="Dark.Vertical.TScrollbar")
        self.canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.scroll_body = tk.Frame(self.canvas, bg=THEME["bg"])
        self._win = self.canvas.create_window((0, 0), window=self.scroll_body,
                                              anchor="nw")

        self.hero_container = tk.Frame(self.scroll_body, bg=THEME["bg"])
        self.hero_container.pack(fill="x")

        self.section_header = tk.Frame(self.scroll_body, bg=THEME["bg"])
        self.section_header.pack(fill="x", padx=24, pady=(16, 8))
        self.section_lbl = tk.Label(
            self.section_header,
            text="",
            bg=THEME["bg"],
            fg=THEME["text"],
            font=("Segoe UI", 13, "bold"),
        )
        self.section_lbl.pack(side="left")

        self.cards_container = tk.Frame(self.scroll_body, bg=THEME["bg"])
        self.cards_container.pack(fill="both", expand=True, padx=18,
                                  pady=(0, 24))

        self.scroll_body.bind("<Configure>", lambda e: self.canvas.configure(
            scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._on_canvas_resize)
        self.root.bind_all("<MouseWheel>", self._on_wheel)

        # 3. Bottom status bar
        status_bar = tk.Frame(self.root, bg=THEME["nav_bg"], height=30)
        status_bar.pack(fill="x", side="bottom")
        status_bar.pack_propagate(False)

        self.status_var = tk.StringVar()
        tk.Label(
            status_bar,
            textvariable=self.status_var,
            bg=THEME["nav_bg"],
            fg=THEME["text_muted"],
            font=("Segoe UI", 8),
        ).pack(side="left", padx=20)

        self.vlc_badge = tk.Label(
            status_bar,
            text="",
            bg=THEME["nav_bg"],
            fg=THEME["green"],
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        )
        self.vlc_badge.pack(side="right", padx=20)
        self.vlc_badge.bind("<Button-1>",
                            lambda e: self.open_settings_dialog())

        self._update_nav_tabs()

    def _on_search_change(self):
        if self.search_var.get():
            self._clear_btn.pack(side="right")
        else:
            self._clear_btn.pack_forget()
        self.render_cards()

    def _set_filter(self, kind):
        self._filter_kind = kind
        self._update_nav_tabs()
        self.render_cards()

    def _set_sort(self, mode, label):
        self._sort_mode = mode
        short = {"default": "Default", "rating": "Rating",
                 "year": "Newest", "title": "A–Z"}.get(mode, label)
        self._sort_var.set(f"Sort: {short}")
        self.render_cards()

    def _update_nav_tabs(self):
        for key, (lbl, bar) in self._nav_tabs.items():
            if key == self._filter_kind:
                lbl.configure(fg=THEME["text"], font=("Segoe UI", 10, "bold"))
                bar.configure(bg=THEME["red"])
            else:
                lbl.configure(fg=THEME["text_sec"], font=("Segoe UI", 10))
                bar.configure(bg=THEME["nav_bg"])

    def _on_wheel(self, event):
        # Scroll main canvas only when pointer is inside the main window
        w = event.widget
        try:
            if w.winfo_toplevel() is not self.root:
                return
        except Exception:
            return
        self.canvas.yview_scroll(int(-event.delta / 120), "units")

    def _on_canvas_resize(self, event=None):
        width = self.canvas.winfo_width() or 1060
        self.canvas.itemconfigure(self._win, width=width)
        self._flow_cards(width)
        if abs(width - self._last_hero_width) > 40:
            self._last_hero_width = width
            self._render_hero(self._filtered_items(), width)

    # ---- filtering & sorting ----------------------------------------------- #
    def _filtered_items(self):
        query = self.search_var.get().strip().lower()
        items = []
        for m in self.movies:
            kind = m.get("kind", KIND_MOVIE)
            if self._filter_kind != "all" and kind != self._filter_kind:
                continue
            if query:
                haystack = " ".join([
                    str(m.get("title") or ""),
                    " ".join(normalize_genres(m.get("genre"))),
                    str(m.get("year") or ""),
                ]).lower()
                if query not in haystack:
                    continue
            items.append(m)

        if self._sort_mode == "rating":
            items.sort(key=lambda x: float(x.get("rating") or 0), reverse=True)
        elif self._sort_mode == "year":
            items.sort(key=lambda x: int(x.get("year") or 0)
                       if str(x.get("year") or "").isdigit() else 0,
                       reverse=True)
        elif self._sort_mode == "title":
            items.sort(key=lambda x: (x.get("title") or "").lower())

        return items

    # ---- hero banner ------------------------------------------------------- #
    def _render_hero(self, items, width=None):
        for child in self.hero_container.winfo_children():
            child.destroy()
        self._hero_photo = None

        w = width or self.canvas.winfo_width() or 1060
        if w < 200:
            w = 1060

        if not self.movies:
            self._build_empty_hero()
            return

        if not items:
            self._build_no_results_hero()
            return

        # Pick featured item: highest rated in current view (or first)
        featured = max(items, key=lambda x: float(x.get("rating") or 0))
        kind = featured.get("kind", KIND_MOVIE)

        hero = tk.Canvas(
            self.hero_container,
            width=w,
            height=HERO_H,
            bg=THEME["bg"],
            highlightthickness=0,
            bd=0,
        )
        hero.pack(fill="x")

        backdrop = self.make_hero_backdrop(featured, w, HERO_H)
        self._hero_photo = backdrop
        hero.create_image(0, 0, image=backdrop, anchor="nw")

        # Overlay content frame on the left side of the hero
        content = tk.Frame(hero, bg=THEME["bg"])
        hero.create_window(36, HERO_H // 2, window=content, anchor="w")

        tag_text = "FEATURED SERIES" if kind == KIND_SERIES else "FEATURED MOVIE"
        tk.Label(
            content,
            text=f"\u2605  {tag_text}",
            bg=THEME["bg"],
            fg=THEME["red"],
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w")

        title_text = featured.get("title") or "(untitled)"
        tk.Label(
            content,
            text=title_text,
            bg=THEME["bg"],
            fg=THEME["text"],
            font=("Segoe UI", 22, "bold"),
            wraplength=max(320, int(w * 0.52)),
            justify="left",
        ).pack(anchor="w", pady=(2, 4))

        # Meta line
        meta_row = tk.Frame(content, bg=THEME["bg"])
        meta_row.pack(anchor="w", pady=(0, 6))
        rating_val = float(featured.get("rating") or 0)
        if rating_val > 0:
            tk.Label(
                meta_row,
                text=f"\u2605 {rating_val:g}/10",
                bg=THEME["bg"],
                fg=THEME["green"],
                font=("Segoe UI", 10, "bold"),
            ).pack(side="left", padx=(0, 12))

        meta_parts = []
        if featured.get("year"):
            meta_parts.append(str(featured["year"]))
        g_text = genres_text(featured.get("genre"))
        if g_text:
            meta_parts.append(g_text)
        if kind == KIND_SERIES:
            s_cnt, e_cnt = series_stats(featured)
            meta_parts.append(f"{s_cnt} Season(s) \u00B7 {e_cnt} Episode(s)")
        if meta_parts:
            tk.Label(
                meta_row,
                text="  \u00B7  ".join(meta_parts),
                bg=THEME["bg"],
                fg=THEME["text_sec"],
                font=("Segoe UI", 10),
            ).pack(side="left")

        desc = (featured.get("description") or "").strip()
        if desc:
            if len(desc) > 160:
                desc = desc[:157].rstrip() + "..."
            tk.Label(
                content,
                text=desc,
                bg=THEME["bg"],
                fg="#D0D0D0",
                font=("Segoe UI", 10),
                wraplength=max(320, int(w * 0.48)),
                justify="left",
            ).pack(anchor="w", pady=(0, 10))

        actions = tk.Frame(content, bg=THEME["bg"])
        actions.pack(anchor="w", pady=(4, 0))

        play_label = (
            "\u25B6  Browse Episodes" if kind == KIND_SERIES else "\u25B6  Play"
        )
        make_btn(
            actions,
            play_label,
            lambda m=featured: self.invoke(m),
            variant="white",
            padx=18,
            pady=7,
            font_size=10,
        ).pack(side="left")

        make_btn(
            actions,
            "\u24D8  Edit Info",
            lambda m=featured: self.open_edit_dialog(m),
            variant="secondary",
            padx=16,
            pady=7,
            font_size=10,
        ).pack(side="left", padx=(10, 0))

    def _build_empty_hero(self):
        box = tk.Frame(self.hero_container, bg=THEME["surface"], pady=46)
        box.pack(fill="x", padx=24, pady=(20, 10))

        tk.Label(
            box,
            text="WELCOME TO MOVIE VAULT",
            bg=THEME["surface"],
            fg=THEME["red"],
            font=("Segoe UI", 10, "bold"),
        ).pack()
        tk.Label(
            box,
            text="Your Personal Offline Cinema",
            bg=THEME["surface"],
            fg=THEME["text"],
            font=("Segoe UI", 22, "bold"),
        ).pack(pady=(4, 6))
        tk.Label(
            box,
            text="Add your favorite movies and TV series with poster art "
                 "and stream them in VLC with one click.",
            bg=THEME["surface"],
            fg=THEME["text_sec"],
            font=("Segoe UI", 10),
        ).pack(pady=(0, 18))

        btns = tk.Frame(box, bg=THEME["surface"])
        btns.pack()
        make_btn(btns, "+ Add Your First Movie", self.open_add_dialog,
                 variant="primary", padx=18, pady=8).pack(side="left")
        make_btn(btns, "+ Add TV Series", self.open_add_series_dialog,
                 variant="secondary", padx=18, pady=8).pack(
                     side="left", padx=(12, 0))

    def _build_no_results_hero(self):
        box = tk.Frame(self.hero_container, bg=THEME["surface"], pady=36)
        box.pack(fill="x", padx=24, pady=(20, 10))

        tk.Label(
            box,
            text="No titles match your current filter",
            bg=THEME["surface"],
            fg=THEME["text"],
            font=("Segoe UI", 15, "bold"),
        ).pack(pady=(0, 6))
        tk.Label(
            box,
            text="Try another search term or switch back to Home.",
            bg=THEME["surface"],
            fg=THEME["text_sec"],
            font=("Segoe UI", 10),
        ).pack(pady=(0, 14))
        make_btn(
            box,
            "Clear Filters",
            self._clear_filters,
            variant="primary",
            padx=16,
            pady=6,
        ).pack()

    def _clear_filters(self):
        self.search_var.set("")
        self._set_filter("all")

    # ---- cards ------------------------------------------------------------- #
    def render_cards(self):
        for child in self.cards_container.winfo_children():
            child.destroy()
        self._thumbs.clear()

        items = self._filtered_items()
        width = self.canvas.winfo_width() or 1060
        self._last_hero_width = width
        self._render_hero(items, width)

        if not self.movies:
            self.section_lbl.configure(text="")
        else:
            heading = {
                "all": "Your Library",
                "movie": "Movies",
                "series": "TV Series",
            }.get(self._filter_kind, "Library")
            self.section_lbl.configure(text=f"{heading}  ({len(items)})")

        for item in items:
            self.make_card(item)
        self._flow_cards(width)

    def _flow_cards(self, width=None):
        w = (width or self.canvas.winfo_width() or 1060) - 36
        cols = max(1, w // (CARD_W + PAD))
        for i, child in enumerate(self.cards_container.winfo_children()):
            row, col = divmod(i, cols)
            child.grid(row=row, column=col, padx=PAD // 2, pady=PAD // 2,
                       sticky="n")

    def make_card(self, item):
        kind = item.get("kind", KIND_MOVIE)
        card = tk.Frame(
            self.cards_container,
            bg=THEME["surface"],
            width=CARD_W,
            height=THUMB_H + 106,
            highlightthickness=1,
            highlightbackground=THEME["border"],
        )
        card.pack_propagate(False)
        card.grid_propagate(False)

        cover = self.load_cover(item)
        cover_lbl = tk.Label(card, image=cover, bg=THEME["surface"],
                             cursor="hand2", bd=0)
        cover_lbl.image = cover
        cover_lbl.pack(pady=(8, 6))
        cover_lbl.bind("<Button-1>", lambda e, m=item: self.invoke(m))

        info = tk.Frame(card, bg=THEME["surface"])
        info.pack(fill="x", padx=10)

        title_lbl = tk.Label(
            info,
            text=item.get("title") or "(untitled)",
            bg=THEME["surface"],
            fg=THEME["text"],
            font=("Segoe UI", 10, "bold"),
            anchor="w",
            justify="left",
            cursor="hand2",
        )
        title_lbl.pack(fill="x")
        title_lbl.bind("<Button-1>", lambda e, m=item: self.invoke(m))

        # Compact metadata row
        parts = []
        if item.get("year"):
            parts.append(str(item["year"]))
        g_text = genres_text(item.get("genre"))
        if g_text:
            parts.append(g_text)
        if kind == KIND_SERIES:
            seasons, eps = series_stats(item)
            if seasons or eps:
                parts.append(f"{seasons}S \u00B7 {eps}E")
        meta = " \u00B7 ".join(parts) if parts else (
            "TV Series" if kind == KIND_SERIES else "Movie"
        )
        meta_lbl = tk.Label(
            info,
            text=meta,
            bg=THEME["surface"],
            fg=THEME["text_sec"],
            font=("Segoe UI", 8),
            anchor="w",
        )
        meta_lbl.pack(fill="x", pady=(1, 6))

        # Action row
        btns = tk.Frame(card, bg=THEME["surface"])
        btns.pack(fill="x", padx=10, pady=(0, 8))

        play_text = "Episodes" if kind == KIND_SERIES else "\u25B6 Play"
        play_btn = make_btn(
            btns,
            play_text,
            lambda m=item: self.invoke(m),
            variant="white",
            padx=10,
            pady=4,
            font_size=8,
        )
        play_btn.pack(side="left")

        edit_btn = make_btn(
            btns,
            "Edit",
            lambda m=item: self.open_edit_dialog(m),
            variant="secondary",
            padx=9,
            pady=4,
            font_size=8,
            bold=False,
        )
        edit_btn.pack(side="left", padx=(6, 0))

        del_btn = make_btn(
            btns,
            "\u2715",
            lambda m=item: self.delete_movie(m),
            variant="danger",
            padx=8,
            pady=4,
            font_size=8,
        )
        del_btn.pack(side="right")

        # Hover highlight across the card surface
        hover_widgets = (card, cover_lbl, info, title_lbl, meta_lbl, btns)

        def on_enter(_e):
            card.configure(bg=THEME["surface_hover"],
                           highlightbackground=THEME["red"])
            for w in (cover_lbl, info, title_lbl, meta_lbl, btns):
                w.configure(bg=THEME["surface_hover"])

        def on_leave(_e):
            # Only reset if pointer actually left the card bounds
            x, y = card.winfo_pointerxy()
            rx, ry = card.winfo_rootx(), card.winfo_rooty()
            if rx <= x <= rx + card.winfo_width() and ry <= y <= ry + card.winfo_height():
                return
            card.configure(bg=THEME["surface"],
                           highlightbackground=THEME["border"])
            for w in (cover_lbl, info, title_lbl, meta_lbl, btns):
                w.configure(bg=THEME["surface"])

        for w in hover_widgets:
            w.bind("<Enter>", on_enter)
            w.bind("<Leave>", on_leave)

        return card

    # ---- images ------------------------------------------------------------ #
    def _open_raw_cover(self, item):
        cover_path = (item.get("cover") or "").strip()
        if not cover_path:
            return None
        if is_image_url(cover_path):
            cache_path = _cover_cache_path(cover_path)
            if os.path.exists(cache_path):
                try:
                    return Image.open(cache_path).convert("RGBA")
                except Exception:
                    pass
            if (cover_path not in self._fetching_urls
                    and cover_path not in self._failed_urls):
                self._fetching_urls.add(cover_path)
                threading.Thread(
                    target=self._download_cover,
                    args=(cover_path, cache_path),
                    daemon=True,
                ).start()
            return None
        if os.path.exists(cover_path):
            try:
                return Image.open(cover_path).convert("RGBA")
            except Exception:
                pass
        return None

    def _download_cover(self, url, cache_path):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = resp.read()
            img = Image.open(io.BytesIO(data)).convert("RGBA")
            img.save(cache_path, format="PNG")
            self.root.after(0, self.render_cards)
        except Exception:
            self._failed_urls.add(url)
        finally:
            self._fetching_urls.discard(url)

    def load_cover(self, item):
        img = self._open_raw_cover(item)
        if img is None:
            img = self.placeholder_cover(item.get("title") or "No Title")

        img = ImageOps.fit(img, (THUMB_W, THUMB_H), Image.LANCZOS).convert("RGBA")

        # Subtle bottom gradient vignette for sleek poster finish
        overlay = Image.new("RGBA", (THUMB_W, THUMB_H), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)
        fade_h = 64
        for i in range(fade_h):
            alpha = int(170 * (i / fade_h) ** 1.4)
            odraw.line(
                [(0, THUMB_H - fade_h + i), (THUMB_W, THUMB_H - fade_h + i)],
                fill=(20, 20, 20, alpha),
            )
        img = Image.alpha_composite(img, overlay)

        # Corner badges on the poster
        draw = ImageDraw.Draw(img)
        badge_font = _load_font(10, bold=True)
        kind = item.get("kind", KIND_MOVIE)
        kind_text = "SERIES" if kind == KIND_SERIES else "MOVIE"
        kind_bg = (20, 20, 20, 210) if kind == KIND_SERIES else (229, 9, 20, 230)
        draw.rounded_rectangle([8, 8, 62, 26], radius=4, fill=kind_bg)
        draw.text((35, 17), kind_text, fill=(255, 255, 255, 255),
                  font=badge_font, anchor="mm")

        rating_val = float(item.get("rating") or 0)
        if rating_val > 0:
            r_text = f"\u2605 {rating_val:g}"
            draw.rounded_rectangle([THUMB_W - 56, 8, THUMB_W - 8, 26],
                                   radius=4, fill=(20, 20, 20, 215))
            draw.text((THUMB_W - 32, 17), r_text, fill=(245, 197, 24, 255),
                      font=badge_font, anchor="mm")

        # Rounded poster corners composited over card surface
        mask = Image.new("L", (THUMB_W, THUMB_H), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            [0, 0, THUMB_W, THUMB_H], radius=8, fill=255
        )
        base = Image.new("RGBA", (THUMB_W, THUMB_H), THEME["surface"])
        base.paste(img, (0, 0), mask)

        photo = ImageTk.PhotoImage(base)
        self._thumbs[item.get("id")] = photo
        return photo

    def make_hero_backdrop(self, item, width, height):
        """Create a blurred, Netflix-gradient wide hero backdrop."""
        raw = self._open_raw_cover(item)
        if raw is None:
            # Atmospheric dark crimson-to-obsidian gradient
            base = Image.new("RGB", (width, height), "#141414")
            draw = ImageDraw.Draw(base)
            for x in range(width // 2, width):
                t = (x - width // 2) / max(1, width // 2)
                r = int(20 + 60 * t)
                g = int(20 + 6 * t)
                b = int(20 + 10 * t)
                draw.line([(x, 0), (x, height)], fill=(r, g, b))
            return ImageTk.PhotoImage(base)

        fitted = ImageOps.fit(raw.convert("RGB"), (width, height),
                              Image.LANCZOS)
        blurred = fitted.filter(ImageFilter.GaussianBlur(radius=14))
        dimmed = ImageEnhance.Brightness(blurred).enhance(0.55)

        # Horizontal + bottom fade into #141414
        bg = Image.new("RGBA", (width, height), (20, 20, 20, 255))
        fg = dimmed.convert("RGBA")

        mask = Image.new("L", (width, height), 0)
        mdraw = ImageDraw.Draw(mask)
        fade_start = int(width * 0.28)
        fade_end = int(width * 0.68)
        for x in range(fade_start, width):
            if x < fade_end:
                alpha = int(235 * (x - fade_start) / max(1, fade_end - fade_start))
            else:
                alpha = 235
            mdraw.line([(x, 0), (x, height)], fill=alpha)

        # Bottom fade
        comp = Image.composite(fg, bg, mask)
        b_overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        bdraw = ImageDraw.Draw(b_overlay)
        for y in range(height - 70, height):
            alpha = int(255 * ((y - (height - 70)) / 70))
            bdraw.line([(0, y), (width, y)], fill=(20, 20, 20, alpha))
        comp = Image.alpha_composite(comp, b_overlay)
        return ImageTk.PhotoImage(comp)

    @staticmethod
    def placeholder_cover(title):
        img = Image.new("RGB", (THUMB_W, THUMB_H), "#1e1e24")
        draw = ImageDraw.Draw(img)
        # Subtle diagonal/top accent bar
        draw.rectangle([0, 0, THUMB_W, 5], fill=THEME["red"])
        draw.rounded_rectangle([10, 14, THUMB_W - 10, THUMB_H - 10],
                               radius=10, outline="#32323c", width=2)
        font = _load_font(18, bold=True)
        words = title.split()
        lines, cur = [], ""
        for w in words:
            if len(cur) + len(w) + 1 > 16:
                if cur:
                    lines.append(cur)
                cur = w
            else:
                cur = (cur + " " + w).strip()
        if cur:
            lines.append(cur)
        text = "\n".join(lines[:4])
        draw.multiline_text((THUMB_W // 2, THUMB_H // 2), text,
                            fill="#d0d0d8", font=font, anchor="mm",
                            align="center", spacing=6)
        return img

    # ---- dispatch ---------------------------------------------------------- #
    def invoke(self, item):
        if item.get("kind", KIND_MOVIE) == KIND_SERIES:
            self.open_series_window(item)
        else:
            self.play_movie(item)

    def player_mode(self):
        """Return the playback method: 'default' (OS) or 'vlc'."""
        return self.settings.get("player_mode", "default")

    def play_movie(self, item):
        raw_file = (item.get("file") or "").strip().strip('"')
        file_ = os.path.normpath(raw_file) if raw_file else ""
        if not file_ or not os.path.exists(file_):
            messagebox.showerror("File not found",
                                 f"The video file could not be found:\n{file_}")
            return
        try:
            if self.player_mode() == "vlc":
                self._play_with_vlc(file_, item)
            else:
                # Play with the OS default application for this video file.
                os.startfile(file_)
                self.update_status(f"Playing: {item.get('title', '')}")
        except Exception as exc:
            messagebox.showerror("Failed to play", str(exc))

    def _play_with_vlc(self, file_, item):
        raw_vlc = (self.vlc_path() or "").strip().strip('"')
        vlc = os.path.normpath(raw_vlc) if raw_vlc else ""
        if not vlc or (os.path.sep in vlc and not os.path.exists(vlc)):
            messagebox.showerror(
                "VLC not found",
                "Could not locate VLC. Open Settings and set the VLC path.")
            return
        cwd = os.path.dirname(vlc) or None
        subprocess.Popen([vlc, file_], cwd=cwd)
        self.update_status(f"Playing: {item.get('title', '')}")

    def delete_movie(self, item):
        ok = messagebox.askyesno(
            "Delete",
            f"Remove \u201C{item.get('title', '')}\u201D from your library?")
        if not ok:
            return
        self.movies = [m for m in self.movies if m.get("id") != item.get("id")]
        self.save_db()
        self.render_cards()
        self.update_status()

    def update_status(self, message=None):
        if message is None:
            movies = sum(1 for m in self.movies
                         if m.get("kind", KIND_MOVIE) == KIND_MOVIE)
            series = len(self.movies) - movies
            total_eps = sum(series_stats(m)[1] for m in self.movies
                            if m.get("kind") == KIND_SERIES)
            message = (f"{movies} movie(s)  \u00B7  {series} series "
                       f"({total_eps} episodes)")
        self.status_var.set(message)

        if self.player_mode() == "vlc":
            vlc = self.vlc_path()
            if vlc:
                self.vlc_badge.configure(text="\u25CF VLC Ready",
                                         fg=THEME["green"])
            else:
                self.vlc_badge.configure(
                    text="\u25CF VLC Not Set (Click to fix)",
                    fg=THEME["red"])
        else:
            self.vlc_badge.configure(text="\u25CF Default Player",
                                     fg=THEME["green"])

    # ---- dialogs ----------------------------------------------------------- #
    def open_add_dialog(self):
        MovieForm(self, None, kind=KIND_MOVIE)

    def open_add_series_dialog(self):
        MovieForm(self, None, kind=KIND_SERIES)

    def open_edit_dialog(self, item):
        MovieForm(self, item, kind=item.get("kind", KIND_MOVIE))

    def open_series_window(self, series):
        SeriesWindow(self, series)

    def open_settings_dialog(self):
        SettingsDialog(self)


# --------------------------------------------------------------------------- #
#  Add / Edit form (works for both movies and series)
# --------------------------------------------------------------------------- #
class MovieForm(tk.Toplevel):
    def __init__(self, app, item, kind=KIND_MOVIE):
        super().__init__(app.root)
        self.app = app
        self.item = item or {}
        self.kind = kind
        title = ("Edit Series" if kind == KIND_SERIES and item
                 else "Add Series" if kind == KIND_SERIES
                 else "Edit Movie" if item else "Add Movie")
        configure_dark_toplevel(self, title)
        self.resizable(False, False)
        self.grab_set()

        body = tk.Frame(self, bg=THEME["bg"], padx=22, pady=18)
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text=title.upper(),
            bg=THEME["bg"],
            fg=THEME["red"],
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w", pady=(0, 10))

        self.vars = {
            "title": tk.StringVar(value=self.item.get("title", "")),
            "file": tk.StringVar(value=self.item.get("file", "")),
            "cover": tk.StringVar(value=self.item.get("cover", "")),
            "year": tk.StringVar(value=str(self.item.get("year", ""))),
            "description": tk.StringVar(value=self.item.get("description", "")),
        }
        self.rating_var = tk.DoubleVar(
            value=float(self.item.get("rating", 0) or 0))

        existing_genres = set(normalize_genres(self.item.get("genre")))
        self.genre_vars = {
            g: tk.BooleanVar(value=(g in existing_genres))
            for g in GENRE_OPTIONS
        }

        self._field(body, "Title", "title")
        if kind == KIND_MOVIE:
            self._field(body, "Video file", "file", browse="video")
        self._field(body, "Cover file or URL", "cover", browse="image")
        hint = tk.Frame(body, bg=THEME["bg"])
        hint.pack(fill="x", pady=(2, 0))
        tk.Label(hint, text="", width=18, bg=THEME["bg"]).pack(side="left")
        tk.Label(
            hint,
            text="Paste an image URL (https://...) or click Browse... for a local file",
            bg=THEME["bg"],
            fg=THEME["text_muted"],
            font=("Segoe UI", 8),
            anchor="w",
        ).pack(side="left")

        # Genre multi-select (tick-boxes)
        genre_head = tk.Frame(body, bg=THEME["bg"])
        genre_head.pack(fill="x", pady=(10, 0))
        tk.Label(genre_head, text="Genres", width=18, anchor="w",
                 bg=THEME["bg"], fg=THEME["text_sec"],
                 font=("Segoe UI", 9)).pack(side="left")
        tk.Label(genre_head, text="(tick all that apply)", bg=THEME["bg"],
                 fg=THEME["text_muted"], font=("Segoe UI", 8)).pack(side="left")

        genre_box = tk.Frame(body, bg=THEME["bg"])
        genre_box.pack(fill="x", padx=(24, 0), pady=(6, 0))
        for i, g in enumerate(GENRE_OPTIONS):
            cb = tk.Checkbutton(
                genre_box,
                text=g,
                variable=self.genre_vars[g],
                bg=THEME["bg"],
                fg=THEME["text_sec"],
                selectcolor=THEME["bg"],
                activebackground=THEME["bg"],
                activeforeground=THEME["text"],
                font=("Segoe UI", 9),
                anchor="w",
            )
            cb.grid(row=i // 3, column=i % 3, sticky="w", padx=(0, 14),
                    pady=2)

        row = self._field(body, "Year", None)
        make_entry(row, self.vars["year"], width=8).pack(
            side="left", padx=(8, 0))

        rate_row = tk.Frame(body, bg=THEME["bg"])
        rate_row.pack(fill="x", pady=(12, 0))
        tk.Label(rate_row, text="My rating", width=18, anchor="w",
                 bg=THEME["bg"], fg=THEME["text_sec"],
                 font=("Segoe UI", 9)).pack(side="left")
        scale = ttk.Scale(rate_row, from_=0, to=10, variable=self.rating_var,
                          style="Dark.Horizontal.TScale",
                          command=lambda v: rate_lbl.configure(
                              text=f"\u2605 {float(v):.1f}/10"))
        scale.pack(side="left", fill="x", expand=True, padx=(0, 10))
        rate_lbl = tk.Label(
            rate_row,
            text=f"\u2605 {float(self.rating_var.get()):.1f}/10",
            bg=THEME["bg"],
            fg=THEME["gold"],
            font=("Segoe UI", 10, "bold"),
            width=9,
            anchor="e",
        )
        rate_lbl.pack(side="left")

        tk.Label(body, text="Notes / description", bg=THEME["bg"],
                 fg=THEME["text_sec"], font=("Segoe UI", 9)).pack(
                     anchor="w", pady=(12, 4))
        make_entry(body, self.vars["description"], width=48).pack(fill="x")

        btns = tk.Frame(body, bg=THEME["bg"])
        btns.pack(fill="x", pady=(18, 0))
        make_btn(btns, "Cancel", self.destroy, variant="secondary",
                 padx=14, pady=6).pack(side="right")
        make_btn(btns, "Save", self.save, variant="primary",
                 padx=18, pady=6).pack(side="right", padx=(0, 10))

    def _field(self, parent, label, key, browse=None):
        row = tk.Frame(parent, bg=THEME["bg"])
        row.pack(fill="x", pady=(8, 0))
        tk.Label(row, text=label, width=18, anchor="w", bg=THEME["bg"],
                 fg=THEME["text_sec"], font=("Segoe UI", 9)).pack(side="left")
        if key is not None:
            entry = make_entry(row, self.vars[key], width=32)
            entry.pack(side="left", fill="x", expand=True)
        if browse:
            make_btn(
                row,
                "Browse...",
                lambda: self._browse(browse, key),
                variant="secondary",
                padx=10,
                pady=5,
                font_size=9,
                bold=False,
            ).pack(side="left", padx=(8, 0))
        return row

    def _browse(self, kind, key):
        if kind == "video":
            path = filedialog.askopenfilename(title="Select video file",
                                              filetypes=VIDEO_FILETYPES)
        else:
            path = filedialog.askopenfilename(
                title="Select cover image",
                filetypes=[("Images", "*.jpg *.jpeg *.png *.bmp *.gif *.webp"),
                           ("All files", "*.*")])
        if path:
            self.vars[key].set(os.path.normpath(path))
            if key == "file" and not self.vars["title"].get():
                self.vars["title"].set(basename_stem(path))

    def save(self):
        title = self.vars["title"].get().strip()
        if not title:
            messagebox.showwarning("Missing title", "Please enter a title.",
                                   parent=self)
            return

        if self.kind == KIND_MOVIE:
            file_ = self.vars["file"].get().strip()
            if not title and file_:
                title = basename_stem(file_)
            if not file_:
                messagebox.showwarning("Missing video",
                                       "Please choose the video file.",
                                       parent=self)
                return

        year = self.vars["year"].get().strip()
        year = int(year) if year.isdigit() else ""

        checked = [g for g in GENRE_OPTIONS if self.genre_vars[g].get()]
        # Preserve any previously stored genres that aren't among the fixed
        # checkboxes (legacy strings or custom genres) so editing never
        # silently drops them. Listed genres are fully controlled by the
        # checkboxes (they can be added/removed); unlisted ones are kept.
        preserved = sorted(g for g in normalize_genres(self.item.get("genre"))
                           if g not in GENRE_OPTIONS)
        selected_genres = checked + preserved

        data = {
            "id": self.item.get("id") or new_id(),
            "kind": self.kind,
            "title": title,
            "cover": self.vars["cover"].get().strip(),
            "genre": selected_genres,
            "year": year,
            "rating": round(float(self.rating_var.get()), 1),
            "description": self.vars["description"].get().strip(),
        }
        if self.kind == KIND_MOVIE:
            data["file"] = file_
        else:
            data["seasons"] = (self.item.get("seasons", [])
                               if self.item.get("id") else [])

        if self.item.get("id"):
            for i, m in enumerate(self.app.movies):
                if m.get("id") == data["id"]:
                    self.app.movies[i] = data
                    break
        else:
            self.app.movies.append(data)

        self.app.save_db()
        self.app.render_cards()
        self.app.update_status()
        self.destroy()


# --------------------------------------------------------------------------- #
#  Series window (browse seasons/episodes + add episodes)
# --------------------------------------------------------------------------- #
class SeriesWindow(tk.Toplevel):
    def __init__(self, app, series):
        super().__init__(app.root)
        self.app = app
        self.series = series
        configure_dark_toplevel(self, series.get("title") or "Series",
                                "980x600")
        self._thumbs = {}
        self.protocol("WM_DELETE_WINDOW", self._close)

        self._build()
        self._populate()
        self._update_header()

    def _build(self):
        # Top hero-style header strip
        head_bg = THEME["surface"]
        head = tk.Frame(self, bg=head_bg, padx=22, pady=18)
        head.pack(fill="x")

        cover = self.app.load_cover(self.series)
        cover_lbl = tk.Label(head, image=cover, bg=head_bg)
        cover_lbl.image = cover
        cover_lbl.pack(side="left")
        self._thumbs["cover"] = cover

        info = tk.Frame(head, bg=head_bg)
        info.pack(side="left", padx=22, fill="both", expand=True)

        tk.Label(
            info,
            text="TV SERIES",
            bg=head_bg,
            fg=THEME["red"],
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w")

        self.title_lbl = tk.Label(
            info,
            bg=head_bg,
            fg=THEME["text"],
            font=("Segoe UI", 20, "bold"),
            anchor="w",
        )
        self.title_lbl.pack(anchor="w", pady=(2, 4))

        self.meta_lbl = tk.Label(
            info,
            bg=head_bg,
            fg=THEME["text_sec"],
            font=("Segoe UI", 10),
            anchor="w",
        )
        self.meta_lbl.pack(anchor="w")

        self.rate_lbl = tk.Label(
            info,
            bg=head_bg,
            fg=THEME["gold"],
            font=("Segoe UI", 10, "bold"),
            anchor="w",
        )
        self.rate_lbl.pack(anchor="w", pady=(6, 4))

        self.desc_lbl = tk.Label(
            info,
            bg=head_bg,
            fg="#CCCCCC",
            font=("Segoe UI", 9),
            wraplength=540,
            justify="left",
            anchor="w",
        )
        self.desc_lbl.pack(anchor="w", pady=(2, 0))

        make_btn(
            head,
            "Edit Info",
            lambda: self.app.open_edit_dialog(self.series),
            variant="secondary",
            padx=12,
            pady=6,
            font_size=9,
        ).pack(side="top", anchor="ne")

        tk.Frame(self, bg="#262626", height=1).pack(fill="x")

        # Body: toolbar + episodes tree
        body = tk.Frame(self, bg=THEME["bg"], padx=22, pady=14)
        body.pack(fill="both", expand=True)

        bar = tk.Frame(body, bg=THEME["bg"])
        bar.pack(fill="x", pady=(0, 12))

        make_btn(bar, "\u25B6  Play Selected", self._play_selected,
                 variant="white", padx=14, pady=6, font_size=9).pack(
                     side="left")
        make_btn(bar, "+ Add Episode", self._add_episode,
                 variant="primary", padx=14, pady=6, font_size=9).pack(
                     side="left", padx=(10, 0))
        make_btn(bar, "+ Add Season Episodes", self._add_season,
                 variant="secondary", padx=14, pady=6, font_size=9).pack(
                     side="left", padx=(10, 0))
        make_btn(bar, "Delete Selected", self._delete_selected,
                 variant="danger", padx=12, pady=6, font_size=9).pack(
                     side="right")

        tree_frame = tk.Frame(body, bg=THEME["surface"],
                              highlightthickness=1,
                              highlightbackground=THEME["border"])
        tree_frame.pack(fill="both", expand=True)

        self.tree = ttk.Treeview(
            tree_frame,
            columns=("file",),
            selectmode="browse",
            style="Netflix.Treeview",
        )
        self.tree.heading("#0", text="Seasons & Episodes", anchor="w")
        self.tree.heading("file", text="Video File", anchor="w")
        self.tree.column("#0", width=380)
        self.tree.column("file", width=520)

        vsb = ttk.Scrollbar(tree_frame, orient="vertical",
                             command=self.tree.yview,
                             style="Dark.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda e: self._play_selected())

    def _update_header(self):
        s = self.series
        stars, value = rating_stars(s.get("rating"))
        self.title_lbl.configure(text=s.get("title") or "Series")
        parts = []
        if s.get("year"):
            parts.append(str(s["year"]))
        g_text = genres_text(s.get("genre"))
        if g_text:
            parts.append(g_text)
        seasons, eps = series_stats(s)
        parts.append(f"{seasons} Season(s)  \u00B7  {eps} Episode(s)")
        self.meta_lbl.configure(text="  \u00B7  ".join(parts) if parts else "")
        self.desc_lbl.configure(text=s.get("description") or "")
        self.rate_lbl.configure(text=f"{stars}  {value:g}/10")

    def _populate(self):
        self.tree.delete(*self.tree.get_children())
        for season in self.series.get("seasons", []) or []:
            s_num = int(season.get("number", 0))
            s_iid = f"season-{s_num}"
            ep_count = len(season.get("episodes", []) or [])
            self.tree.insert("", "end", iid=s_iid,
                             text=f"Season {s_num}  ({ep_count} episodes)",
                             open=True, values=("",))
            for ep in season.get("episodes", []) or []:
                label = f"E{int(ep.get('number', 0)):02d}"
                if ep.get("title"):
                    label += f"  \u00B7  {ep['title']}"
                self.tree.insert(s_iid, "end", iid=ep["id"], text=label,
                                 values=(ep.get("file", ""),))

    def _selected_episode(self):
        sel = self.tree.focus()
        if not sel or sel.startswith("season-"):
            return None
        for season in self.series.get("seasons", []) or []:
            for ep in season.get("episodes", []) or []:
                if ep.get("id") == sel:
                    return season, ep
        return None

    def _play_selected(self):
        found = self._selected_episode()
        if not found:
            messagebox.showinfo("No episode selected",
                                "Select an episode first.", parent=self)
            return
        season, ep = found
        self.app.play_movie(ep)

    def _delete_selected(self):
        sel = self.tree.focus()
        if not sel:
            return
        if sel.startswith("season-"):
            s_num = int(sel.split("-")[1])
            if not messagebox.askyesno("Delete season",
                                       f"Remove Season {s_num} entirely?",
                                       parent=self):
                return
            self.series["seasons"] = [s for s in self.series["seasons"]
                                      if int(s.get("number", 0)) != s_num]
        else:
            found = self._selected_episode()
            if not found:
                return
            season, ep = found
            if not messagebox.askyesno("Delete episode",
                                       f"Remove {ep.get('title', '')}?",
                                       parent=self):
                return
            season["episodes"] = [e for e in season["episodes"]
                                  if e.get("id") != ep["id"]]
        self.app.save_db()
        self._populate()
        self._update_header()
        self.app.update_status()

    def _add_episode(self):
        EpisodeForm(self.app, self.series, self._on_change)

    def _add_season(self):
        SeasonEpisodesForm(self.app, self.series, self._on_change)

    def _on_change(self):
        self.app.save_db()
        self._populate()
        self._update_header()
        self.app.update_status()

    def _close(self):
        self.app.render_cards()
        self.app.update_status()
        self.destroy()


# --------------------------------------------------------------------------- #
#  Add single episode dialog
# --------------------------------------------------------------------------- #
class EpisodeForm(tk.Toplevel):
    def __init__(self, app, series, on_change):
        super().__init__(app.root)
        self.app = app
        self.series = series
        self.on_change = on_change
        configure_dark_toplevel(self, "Add Episode")
        self.resizable(False, False)
        self.grab_set()

        body = tk.Frame(self, bg=THEME["bg"], padx=22, pady=18)
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text="ADD EPISODE",
            bg=THEME["bg"],
            fg=THEME["red"],
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w", pady=(0, 10))

        seasons = series.get("seasons", []) or []
        next_season = (max((int(s.get("number", 0)) for s in seasons),
                           default=0) or 1)
        next_ep = 1
        if seasons:
            eps = max(seasons, key=lambda s: int(s.get("number", 0)))
            next_ep = (max((int(e.get("number", 0)) for e in
                            eps.get("episodes", [])), default=0) or 0) + 1

        self.vars = {
            "season": tk.StringVar(value=str(next_season)),
            "ep": tk.StringVar(value=str(next_ep)),
            "title": tk.StringVar(value=""),
            "file": tk.StringVar(value=""),
            "description": tk.StringVar(value=""),
        }
        self.rating_var = tk.DoubleVar(value=0.0)

        row = tk.Frame(body, bg=THEME["bg"])
        row.pack(fill="x", pady=(4, 0))
        tk.Label(row, text="Season", bg=THEME["bg"], fg=THEME["text_sec"],
                 font=("Segoe UI", 9)).pack(side="left")
        make_entry(row, self.vars["season"], width=6).pack(
            side="left", padx=(8, 20))
        tk.Label(row, text="Episode", bg=THEME["bg"], fg=THEME["text_sec"],
                 font=("Segoe UI", 9)).pack(side="left")
        make_entry(row, self.vars["ep"], width=6).pack(side="left", padx=8)

        self._field(body, "Title (optional)", "title")
        self._field(body, "Episode video file", "file", browse=True)

        rate_row = tk.Frame(body, bg=THEME["bg"])
        rate_row.pack(fill="x", pady=(12, 0))
        tk.Label(rate_row, text="My rating", width=18, anchor="w",
                 bg=THEME["bg"], fg=THEME["text_sec"],
                 font=("Segoe UI", 9)).pack(side="left")
        ttk.Scale(rate_row, from_=0, to=10, variable=self.rating_var,
                  style="Dark.Horizontal.TScale",
                  command=lambda v: rate_lbl.configure(
                      text=f"\u2605 {float(v):.1f}/10")).pack(
                          side="left", fill="x", expand=True, padx=(0, 10))
        rate_lbl = tk.Label(rate_row, text="\u2605 0.0/10", bg=THEME["bg"],
                            fg=THEME["gold"], font=("Segoe UI", 10, "bold"),
                            width=9, anchor="e")
        rate_lbl.pack(side="left")

        tk.Label(body, text="Notes", bg=THEME["bg"], fg=THEME["text_sec"],
                 font=("Segoe UI", 9)).pack(anchor="w", pady=(12, 4))
        make_entry(body, self.vars["description"], width=48).pack(fill="x")

        btns = tk.Frame(body, bg=THEME["bg"])
        btns.pack(fill="x", pady=(18, 0))
        make_btn(btns, "Cancel", self.destroy, variant="secondary",
                 padx=14, pady=6).pack(side="right")
        make_btn(btns, "Add", self.save, variant="primary",
                 padx=18, pady=6).pack(side="right", padx=(0, 10))

    def _field(self, parent, label, key, browse=False):
        row = tk.Frame(parent, bg=THEME["bg"])
        row.pack(fill="x", pady=(8, 0))
        tk.Label(row, text=label, width=18, anchor="w", bg=THEME["bg"],
                 fg=THEME["text_sec"], font=("Segoe UI", 9)).pack(side="left")
        entry = make_entry(row, self.vars[key], width=32)
        entry.pack(side="left", fill="x", expand=True)
        if browse:
            make_btn(row, "Browse...", self._browse_file,
                     variant="secondary", padx=10, pady=5, font_size=9,
                     bold=False).pack(side="left", padx=(8, 0))
        return row

    def _browse_file(self):
        path = filedialog.askopenfilename(title="Select episode video",
                                          filetypes=VIDEO_FILETYPES)
        if path:
            self.vars["file"].set(os.path.normpath(path))
            if not self.vars["title"].get():
                self.vars["title"].set(basename_stem(path))

    def save(self):
        file_ = self.vars["file"].get().strip()
        if not file_:
            messagebox.showwarning("Missing video", "Choose the episode file.",
                                   parent=self)
            return
        try:
            season = int(self.vars["season"].get())
            ep_num = int(self.vars["ep"].get())
        except ValueError:
            messagebox.showwarning("Bad number", "Season and episode must be "
                                   "whole numbers.", parent=self)
            return
        add_single_episode(
            self.series, season, ep_num,
            self.vars["title"].get().strip(), file_,
            round(float(self.rating_var.get()), 1),
            self.vars["description"].get().strip())
        self.on_change()
        self.destroy()


# --------------------------------------------------------------------------- #
#  Add combined season episodes dialog
# --------------------------------------------------------------------------- #
class SeasonEpisodesForm(tk.Toplevel):
    def __init__(self, app, series, on_change):
        super().__init__(app.root)
        self.app = app
        self.series = series
        self.on_change = on_change
        configure_dark_toplevel(self, "Add Season Episodes")
        self.resizable(False, False)
        self.grab_set()
        self.files = []

        body = tk.Frame(self, bg=THEME["bg"], padx=22, pady=18)
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text="ADD SEASON EPISODES",
            bg=THEME["bg"],
            fg=THEME["red"],
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w", pady=(0, 10))

        seasons = series.get("seasons", []) or []
        next_season = (max((int(s.get("number", 0)) for s in seasons),
                           default=0) or 1)
        self.vars = {
            "season": tk.StringVar(value=str(next_season)),
            "start": tk.StringVar(value="1"),
            "prefix": tk.StringVar(value=""),
        }

        row = tk.Frame(body, bg=THEME["bg"])
        row.pack(fill="x", pady=(4, 0))
        tk.Label(row, text="Season", bg=THEME["bg"], fg=THEME["text_sec"],
                 font=("Segoe UI", 9)).pack(side="left")
        make_entry(row, self.vars["season"], width=6).pack(
            side="left", padx=(8, 20))
        tk.Label(row, text="Start episode #", bg=THEME["bg"],
                 fg=THEME["text_sec"], font=("Segoe UI", 9)).pack(side="left")
        make_entry(row, self.vars["start"], width=6).pack(
            side="left", padx=8)

        row2 = tk.Frame(body, bg=THEME["bg"])
        row2.pack(fill="x", pady=(10, 0))
        tk.Label(row2, text="Title prefix (optional)", bg=THEME["bg"],
                 fg=THEME["text_sec"], font=("Segoe UI", 9)).pack(side="left")
        make_entry(row2, self.vars["prefix"], width=20).pack(
            side="left", fill="x", expand=True, padx=(8, 0))
        tk.Label(row2, text="  (e.g. \u201CEpisode \u201D)",
                 bg=THEME["bg"], fg=THEME["text_muted"],
                 font=("Segoe UI", 8)).pack(side="left")

        tk.Label(body, text="Video files (pick several at once)",
                 bg=THEME["bg"], fg=THEME["text_sec"],
                 font=("Segoe UI", 9)).pack(anchor="w", pady=(14, 4))
        files_row = tk.Frame(body, bg=THEME["bg"])
        files_row.pack(fill="x")
        self.files_var = tk.StringVar(value="No files selected")
        tk.Label(files_row, textvariable=self.files_var, bg=THEME["bg"],
                 fg=THEME["text"], font=("Segoe UI", 9)).pack(
                     side="left", fill="x", expand=True, anchor="w")
        make_btn(files_row, "Choose files...", self._browse_files,
                 variant="secondary", padx=12, pady=5, font_size=9,
                 bold=False).pack(side="right")

        btns = tk.Frame(body, bg=THEME["bg"])
        btns.pack(fill="x", pady=(18, 0))
        make_btn(btns, "Cancel", self.destroy, variant="secondary",
                 padx=14, pady=6).pack(side="right")
        make_btn(btns, "Add All", self.save, variant="primary",
                 padx=18, pady=6).pack(side="right", padx=(0, 10))

    def _browse_files(self):
        paths = filedialog.askopenfilenames(title="Select episode videos",
                                            filetypes=VIDEO_FILETYPES)
        if paths:
            self.files = [os.path.normpath(p) for p in paths]
            self.files_var.set(f"{len(self.files)} file(s) selected")

    def save(self):
        if not self.files:
            messagebox.showwarning("No files",
                                   "Choose at least one video file.",
                                   parent=self)
            return
        try:
            season = int(self.vars["season"].get())
            start = int(self.vars["start"].get())
        except ValueError:
            messagebox.showwarning("Bad number", "Season and start episode "
                                   "must be whole numbers.", parent=self)
            return
        added = add_season_episodes(
            self.series, season, start, self.files,
            self.vars["prefix"].get().strip())
        self.on_change()
        messagebox.showinfo("Added", f"{added} episode(s) added to "
                            f"Season {season}.", parent=self)
        self.destroy()


# --------------------------------------------------------------------------- #
#  Settings dialog
# --------------------------------------------------------------------------- #
class SettingsDialog(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        configure_dark_toplevel(self, "Settings")
        self.resizable(False, False)
        self.grab_set()

        body = tk.Frame(self, bg=THEME["bg"], padx=22, pady=18)
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text="SETTINGS",
            bg=THEME["bg"],
            fg=THEME["red"],
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w", pady=(0, 10))

        # Playback method
        tk.Label(body, text="Playback method", bg=THEME["bg"],
                 fg=THEME["text_sec"], font=("Segoe UI", 9)).pack(anchor="w")
        self.mode_var = tk.StringVar(value=app.player_mode())
        mode_row = tk.Frame(body, bg=THEME["bg"])
        mode_row.pack(fill="x", pady=(6, 14))
        for key, label in (("default", "Default player (Windows)"),
                           ("vlc", "VLC player")):
            tk.Radiobutton(
                mode_row, text=label, value=key, variable=self.mode_var,
                bg=THEME["bg"], fg=THEME["text_sec"],
                selectcolor=THEME["bg"], activebackground=THEME["bg"],
                activeforeground=THEME["text"], font=("Segoe UI", 9),
                command=self._toggle_vlc,
            ).pack(side="left", padx=(0, 18))

        # VLC path (only relevant when VLC mode is chosen)
        self.vlc_label = tk.Label(body, text="VLC player path",
                                  bg=THEME["bg"], fg=THEME["text_sec"],
                                  font=("Segoe UI", 9))
        self.vlc_label.pack(anchor="w")
        row = tk.Frame(body, bg=THEME["bg"])
        row.pack(fill="x", pady=(6, 0))
        self.vlc_var = tk.StringVar(value=app.vlc_path() or "")
        self.vlc_entry = make_entry(row, self.vlc_var, width=48)
        self.vlc_entry.pack(side="left", fill="x", expand=True)
        self.vlc_btn = make_btn(row, "Browse...", self._browse,
                                variant="secondary", padx=10, pady=5,
                                font_size=9, bold=False)
        self.vlc_btn.pack(side="left", padx=(8, 0))

        btns = tk.Frame(body, bg=THEME["bg"])
        btns.pack(fill="x", pady=(18, 0))
        make_btn(btns, "Cancel", self.destroy, variant="secondary",
                 padx=14, pady=6).pack(side="right")
        make_btn(btns, "Save", self.save, variant="primary",
                 padx=18, pady=6).pack(side="right", padx=(0, 10))

        self._toggle_vlc()

    def _toggle_vlc(self):
        enabled = self.mode_var.get() == "vlc"
        state = "normal" if enabled else "disabled"
        self.vlc_entry.configure(state=state)
        self.vlc_btn.configure(state=state)

    def _browse(self):
        path = filedialog.askopenfilename(
            title="Select vlc.exe",
            filetypes=[("Executable", "*.exe"), ("All files", "*.*")])
        if path:
            self.vlc_var.set(os.path.normpath(path))

    def save(self):
        self.app.settings["player_mode"] = self.mode_var.get()
        self.app.settings["vlc_path"] = self.vlc_var.get().strip()
        self.app.save_settings()
        self.app.update_status()
        self.destroy()


# --------------------------------------------------------------------------- #
#  Entry point
# --------------------------------------------------------------------------- #
def main():
    root = tk.Tk()
    root.title("Movie Vault")
    root.geometry("1160x760")
    root.minsize(820, 540)
    MovieApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
