#!/usr/bin/env python
"""reviewer.py - browse and replay A's recorded losses from match.py.

    python reviewer.py

match.py, when "Record A's losses (ms mode)" is ticked, writes one JSON file
per loss to losed/ - see match.py's write_loss_file(). Each file is a flat
list of 64-char board snapshots (boards[0] = the true starting position,
boards[-1] = the true terminal position, one entry per ply in between), plus
the branch/net/limit metadata the match was run under.

This tool needs NO rules engine: it only renders the snapshots the driver
already computed. Pick a loss on the left, step through its boards on the
right with Prev/Next or the slider.

Board encoding (identical across brazilian and filipino, the only two
variants that can produce a loss file - see match.py's build_argv note):
row-major, 8x8, one char per square -
    .  empty        O  white man     Q  white king
    X  black man     K  black king
"""

import os
import json
import tkinter as tk
from tkinter import ttk

HERE = os.path.dirname(os.path.abspath(__file__))
LOSED = os.path.join(HERE, "losed")

BOARD_SIZE = 8
CELL = 56
PAD = 24

# Dark/light square fill, and piece fill/outline per character. Kings get a
# thicker ring rather than a different shape, so the man/king relationship
# stays visually obvious at a glance.
DARK_SQ = "#4a4a4a"
LIGHT_SQ = "#d8d8d8"
PIECE = {
    "O": ("#f4f4f4", "#222222"),   # white man   : fill, outline
    "Q": ("#f4f4f4", "#c9a227"),   # white king  : gold outline
    "X": ("#2b2b2b", "#f4f4f4"),   # black man
    "K": ("#2b2b2b", "#c9a227"),   # black king  : gold outline
}


def load_losses():
    """[(filename, record)], newest first. A record with an unreadable/partial
    file is skipped rather than crashing the whole list - one bad file should
    not hide every other loss."""
    out = []
    if not os.path.isdir(LOSED):
        return out
    for fn in sorted(os.listdir(LOSED), reverse=True):
        if not fn.endswith(".json"):
            continue
        path = os.path.join(LOSED, fn)
        try:
            with open(path, "r", encoding="utf-8") as f:
                rec = json.load(f)
            if "boards" not in rec or not rec["boards"]:
                continue
        except (OSError, json.JSONDecodeError):
            continue
        out.append((fn, rec))
    return out


def label_for(rec):
    limit = (f"depth {rec['depth_a']}/{rec['depth_b']}" if rec["mode"] == "depth"
             else f"{rec['ms_a']}/{rec['ms_b']} ms")
    return (f"{rec['variant']:<8} {rec['branch_a']} vs {rec['branch_b']}  "
            f"[{limit}]  seed={rec['seed']} g={rec['game']}  "
            f"A={rec['a_side']}  {rec['plies']}pl")


class BoardCanvas(tk.Canvas):
    def __init__(self, parent):
        w = PAD * 2 + CELL * BOARD_SIZE
        super().__init__(parent, width=w, height=w, bg="#202020",
                         highlightthickness=0)

    def draw(self, board64):
        self.delete("all")
        for r in range(BOARD_SIZE):
            for c in range(BOARD_SIZE):
                x0, y0 = PAD + c * CELL, PAD + r * CELL
                x1, y1 = x0 + CELL, y0 + CELL
                sq = DARK_SQ if (r + c) % 2 else LIGHT_SQ
                self.create_rectangle(x0, y0, x1, y1, fill=sq, outline="")
                ch = board64[r * BOARD_SIZE + c]
                if ch in PIECE:
                    fill, outline = PIECE[ch]
                    cx, cy = x0 + CELL / 2, y0 + CELL / 2
                    rad = CELL * 0.38
                    width = 4 if ch in ("Q", "K") else 2
                    self.create_oval(cx - rad, cy - rad, cx + rad, cy + rad,
                                     fill=fill, outline=outline, width=width)


class App:
    def __init__(self, root):
        self.root = root
        root.title("reviewer - z-match-ui loss browser")
        root.geometry("1180x680")

        left = ttk.Frame(root, padding=8)
        left.pack(side="left", fill="y")
        ttk.Label(left, text=f"losed/  ({LOSED})", font=("Consolas", 8)).pack(anchor="w")

        self.listbox = tk.Listbox(left, width=64, height=34, font=("Consolas", 9),
                                  exportselection=False)
        self.listbox.pack(fill="y", expand=True, pady=(4, 4))
        self.listbox.bind("<<ListboxSelect>>", self.on_select)

        ttk.Button(left, text="Refresh", command=self.reload).pack(fill="x")

        right = ttk.Frame(root, padding=8)
        right.pack(side="left", fill="both", expand=True)

        self.meta_lbl = ttk.Label(right, text="Select a loss on the left.",
                                  font=("Consolas", 10), justify="left")
        self.meta_lbl.pack(anchor="w", pady=(0, 8))

        self.canvas = BoardCanvas(right)
        self.canvas.pack()

        nav = ttk.Frame(right, padding=(0, 10))
        nav.pack(fill="x")
        self.prev_btn = ttk.Button(nav, text="< Prev", command=self.prev_ply)
        self.prev_btn.pack(side="left")
        self.next_btn = ttk.Button(nav, text="Next >", command=self.next_ply)
        self.next_btn.pack(side="left", padx=(6, 14))
        self.ply_lbl = ttk.Label(nav, text="ply 0 / 0")
        self.ply_lbl.pack(side="left")

        self.slider = ttk.Scale(right, from_=0, to=0, orient="horizontal",
                                command=self.on_slide)
        self.slider.pack(fill="x", pady=(6, 0))

        root.bind("<Left>", lambda e: self.prev_ply())
        root.bind("<Right>", lambda e: self.next_ply())

        self.losses = []
        self.rec = None
        self.ply = 0
        # Guards render()'s own slider.set() from re-firing on_slide, which
        # would otherwise call render() again - an infinite loop the moment
        # any navigation (Next/Prev/selecting a different loss) runs.
        self._updating = False
        self.reload()

    def reload(self):
        self.losses = load_losses()
        self.listbox.delete(0, "end")
        for fn, rec in self.losses:
            self.listbox.insert("end", label_for(rec))
        if self.losses:
            self.listbox.selection_set(0)
            self.show(0)
        else:
            self.meta_lbl.config(
                text=f"No losses recorded yet.\n\nRun a match with 'Record A's "
                     f"losses (ms mode)' ticked - only brazilian and filipino "
                     f"support it.\n\nLooking in: {LOSED}")
            self.canvas.delete("all")

    def on_select(self, _e=None):
        sel = self.listbox.curselection()
        if sel:
            self.show(sel[0])

    def show(self, idx):
        fn, rec = self.losses[idx]
        self.rec = rec
        self.ply = len(rec["boards"]) - 1   # open on the TERMINAL position -
                                             # the actual point of reviewing a loss
        self.slider.config(to=len(rec["boards"]) - 1)
        self.slider.set(self.ply)
        limit = (f"fixed depth  A={rec['depth_a']}  B={rec['depth_b']}"
                 if rec["mode"] == "depth"
                 else f"ms/move  A={rec['ms_a']}  B={rec['ms_b']}")
        self.meta_lbl.config(text=(
            f"{fn}\n"
            f"variant={rec['variant']}   A={rec['branch_a']} ({rec['sha_a']}, "
            f"net {rec['net_a']})   B={rec['branch_b']} ({rec['sha_b']}, net {rec['net_b']})\n"
            f"{limit}   openPlies={rec['open_plies']}\n"
            f"seed={rec['seed']}  game={rec['game']}  A played {rec['a_side']}  "
            f"result: A LOST  plies={rec['plies']}"
        ))
        self.render()

    def render(self):
        if not self.rec:
            return
        boards = self.rec["boards"]
        self.ply = max(0, min(self.ply, len(boards) - 1))
        self.canvas.draw(boards[self.ply])
        tag = " (start)" if self.ply == 0 else " (TERMINAL)" if self.ply == len(boards) - 1 else ""
        self.ply_lbl.config(text=f"ply {self.ply} / {len(boards) - 1}{tag}")
        self._updating = True
        try:
            self.slider.set(self.ply)
        finally:
            self._updating = False

    def prev_ply(self):
        if self.rec:
            self.ply -= 1
            self.render()

    def next_ply(self):
        if self.rec:
            self.ply += 1
            self.render()

    def on_slide(self, val):
        if self._updating or not self.rec:
            return
        self.ply = int(float(val))
        self.render()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
