#!/usr/bin/env python
"""match.py - a Tkinter front end for engine A/B matches across the draughts variants.

    python match.py

Pick a variant, pick two git branches, pick fixed-depth or time-budget, press Run.
The tool builds both engines from those branches, plays the block, and shows a
W-L-D / Elo / CI table which it also writes to result/.

The two sides can be given DIFFERENT limits - candidate at 10 ms/move against
baseline at 1000 ms/move, say. Leave "same limit both sides" ticked and it is
the ordinary symmetric match; untick it and you are asking how much search the
baseline needs to hold the candidate. Read ASYMMETRIC LIMITS below before
trusting such a number.

WHY THIS EXISTS
    The loop is: self-play -> train -> MATCH -> promote the winner -> self-play again.
    The match is the gate that keeps the loop honest, and doing it by hand meant
    hand-building DLLs from worktrees, remembering each repo's argv order, and
    walking into stale-harness traps that cost an afternoon.

WHAT IT DOES NOT DO
    Self-play generation (that is stand-alone-selfplay) and training (Colab).
    Chess is excluded: chess-cli speaks FEN and chess_best_move_ex, has no
    fixed-depth mode at all, and no ABI guard - it needs its own tool.

THE FIVE TRAPS THIS ENCODES
    1. Argument shape differs. brazilian's driver takes <pairs>; the dama lineage
       takes <games>, in a different order entirely. Pass 200 to the wrong one and
       you get 100 or 400 games without any error.
    2. Result vocabulary differs. brazilian prints "Aside=X result=A|B|DRAW";
       everyone else prints "newSide=X result=NEW|OLD|DRAW". The two tally
       scripts in the repos parse zero of each other's lines.
    3. ABI versioning is not universal. Only brazilian-cli defines
       DAMA_ABI_VERSION (3). Where it exists we refuse a mismatched pair before
       building; where it does not, there is nothing to check and a changed
       signature crashes with an access violation instead.
    4. Opening plies are variant-specific. 1 is right for 8x8 draughts, but
       international needs 4: FMJD has only 9 legal first moves, so 1 ply would
       collapse a 200-game block into ~18 distinct games.
    5. The transposition table defaults to ~512 MB PER DLL and a driver loads
       TWO. Two shards wanted ~2 GB on a box with 0.33 GB free. We build both
       sides at 32 MB - equal on both sides, so the A/B stays fair.

ASYMMETRIC LIMITS
    An Elo from two DIFFERENT limits is not a net-vs-net measurement. It compares
    two CONFIGURATIONS: "this net at 10 ms" against "that net at 1000 ms". A
    candidate that holds even there is genuinely better per unit of thinking, and
    that is the number a player feels - but it cannot be quoted as the net's
    strength, and it cannot be pooled with a symmetric block.

    Time-limited blocks are not poolable at all, symmetric or not: a ms budget is
    wall-clock, so the same command on a busier box or a different day plays a
    different match. Only fixed-depth blocks with equal depths pool.

    All drivers already accept per-side limits. The dama lineage
    (match_driver_depth.c / match_driver_ms.c) was written that way from the
    start - <newDepth> <oldDepth> - and this tool simply used to mirror one value
    into both slots. brazilian's gate_match_depth.c gained two optional trailing
    arguments; omitted, they default to A's, so every older script still runs.

RECORDING A's LOSSES (ms-per-move only)
    Tick "Record A's losses" and every game A loses gets its full board history
    written to losed/ as one JSON file, for reviewer.py to step through. Only
    brazilian and filipino have an ms driver that understands this - the flag
    is disabled for every other variant and for fixed-depth mode. The drivers
    gate the cost themselves: wins and draws never print the extra lines, so a
    large ms block only pays for the games worth looking at.
"""

import os
import re
import json
import math
import queue
import shutil
import string
import subprocess
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from datetime import datetime
from tkinter import ttk, scrolledtext, messagebox

HERE = os.path.dirname(os.path.abspath(__file__))
WORKSPACE = os.path.dirname(HERE)
BUILD = os.path.join(HERE, "build")
RESULT = os.path.join(HERE, "result")
LOSED = os.path.join(HERE, "losed")

# 1398101 entries * 24 B = 32 MB. Deliberately far below the engine's ~512 MB
# default: the driver loads two DLLs, and shards multiply that again. Identical
# on both sides, so it cannot masquerade as an Elo difference.
TT_ENTRIES = "1398101ull"

ZIG = shutil.which("zig") or r"D:\env\zig\zig.exe"


# ── variant registry ────────────────────────────────────────────────────────
# The only variant knowledge in this file. `argv` is the shape of the driver's
# command line; `unit` says whether the count argument means games or pairs.

ARGV_ASIDE = "aside"        # brazilian: dllA dllB pairs seed depth [safety] [rand] [pair] [tbA] [tbB] [depthB] [safetyB]
ARGV_NEWSIDE = "newside"    # dama lineage: new old pair newD oldD games seed [openPlies] [safetyMs]


@dataclass
class Variant:
    name: str
    repo: str
    driver_src: str                 # path to the driver .c, relative to repo root
    driver_extra: tuple             # extra .c files it links, relative to repo/c_port
    argv: str
    unit: str                       # "games" or "pairs"
    open_plies: int                 # sensible default for THIS variant
    ms_mode: str                    # "same" | "ms_driver" | "tier_driver" | ""
    ms_driver_src: str = ""
    note: str = ""

    @property
    def root(self):
        return os.path.join(WORKSPACE, self.repo)

    @property
    def cport(self):
        return os.path.join(self.root, "c_port")


VARIANTS = {
    "brazilian": Variant(
        name="brazilian", repo="brazilian-cli",
        driver_src="c_port/tools/match/gate_match_depth.c",
        driver_extra=("rules.c", "search.c", "bitboard.c"),
        argv=ARGV_ASIDE, unit="pairs", open_plies=1, ms_mode="same",
        note="Only variant with DAMA_ABI_VERSION. Driver takes a depth cap AND a "
             "ms budget, so a casual block is the same binary with depth capped at 50. "
             "Per-side limits ride two optional trailing args.",
    ),
    "filipino": Variant(
        name="filipino", repo="dama-cli",
        driver_src="c_port/tools/probes/match_driver_depth.c",
        driver_extra=("rules.c", "search.c", "bitboard.c"),
        argv=ARGV_NEWSIDE, unit="games", open_plies=1, ms_mode="ms_driver",
        ms_driver_src="match_harness/match_driver_ms.c",
        note="dama-cli. No ABI symbol in dama_api.h, so no ABI gate is possible.",
    ),
    "english": Variant(
        name="english", repo="english-dama-cli",
        driver_src="match_harness/match_driver_depth.c",
        driver_extra=("rules.c", "search.c", "bitboard.c"),
        argv=ARGV_NEWSIDE, unit="games", open_plies=1, ms_mode="",
        note="No ms driver in this repo; fixed depth only.",
    ),
    "international": Variant(
        name="international", repo="international-dama-cli",
        driver_src="match_harness/match_driver_depth.c",
        driver_extra=("rules.c", "search.c", "bitboard.c"),
        argv=ARGV_NEWSIDE, unit="games", open_plies=4, ms_mode="",
        note="10x10. Defaults to 4 opening plies ON PURPOSE: FMJD has only 9 legal "
             "first moves, so 1 ply would collapse 200 games into ~18 distinct ones.",
    ),
    "russian": Variant(
        name="russian", repo="rusian-dama-cli",
        driver_src="match_harness/match_driver_depth.c",
        driver_extra=("rules.c", "search.c", "bitboard.c"),
        argv=ARGV_NEWSIDE, unit="games", open_plies=1, ms_mode="",
        note="No ms driver in this repo; fixed depth only.",
    ),
    "turkish": Variant(
        name="turkish", repo="turkish-cli",
        driver_src="c_port/tools/probes/match_driver_depth.c",
        driver_extra=("rules.c", "search.c", "bitboard.c"),
        argv=ARGV_NEWSIDE, unit="games", open_plies=1, ms_mode="",
        note="Driver lives in c_port/tools/probes (match_harness is gitignored here). "
             "Men move orthogonally; no wrappers ever existed for this repo.",
    ),
}


# ── small helpers ───────────────────────────────────────────────────────────

def run(cmd, cwd=None, timeout=None):
    """Run to completion, return (code, combined output). No shell."""
    p = subprocess.run([str(c) for c in cmd], cwd=cwd, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, timeout=timeout,
                       errors="replace")
    return p.returncode, p.stdout


def git(repo, *args):
    code, out = run(["git"] + list(args), cwd=repo)
    return code, out.strip()


def branches(repo):
    code, out = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    if code != 0:
        return []
    return [b for b in out.splitlines() if b.strip()]


def short_sha(repo, ref):
    code, out = git(repo, "rev-parse", "--short", ref)
    return out if code == 0 else "?"


def net_blob(repo, ref):
    code, out = git(repo, "rev-parse", f"{ref}:c_port/nnue_weights.h")
    return out[:10] if code == 0 else "-"


def abi_of(repo, ref):
    """DAMA_ABI_VERSION for a branch, or None when the repo has no such symbol.

    Only brazilian-cli defines it. Returning None is a real answer, not an
    error: it means there is nothing to gate on, and a changed engine signature
    will crash the driver rather than be refused.
    """
    code, out = git(repo, "show", f"{ref}:c_port/dama_api.h")
    if code != 0:
        return None
    m = re.search(r"#define\s+DAMA_ABI_VERSION\s+(\d+)", out)
    return int(m.group(1)) if m else None


def safe_tag(s):
    keep = string.ascii_letters + string.digits
    return "".join(c if c in keep else "-" for c in s)


# ── build ───────────────────────────────────────────────────────────────────

def build_dll(v, branch, log):
    """Compile <branch>'s engine into build/. Uses a throwaway worktree so the
    working tree (which may hold uncommitted edits) cannot leak into a binary."""
    os.makedirs(BUILD, exist_ok=True)
    out = os.path.join(BUILD, f"{v.name}_{safe_tag(branch)}.dll")
    if os.path.exists(out):
        os.remove(out)
    wt = os.path.join(os.environ.get("TEMP", HERE), f"zmu_{v.name}_{safe_tag(branch)}")

    run(["git", "worktree", "remove", wt, "--force"], cwd=v.root)
    code, msg = run(["git", "worktree", "add", wt, branch, "--detach"], cwd=v.root)
    if code != 0:
        raise RuntimeError(f"worktree add failed for {branch}:\n{msg}")
    try:
        cmd = [ZIG, "cc", "-O2", "-std=c11", "-mcpu=baseline", "-shared",
               "-DDAMA_BUILD_DLL", "-DDAMA_SMP", f"-DTT_SIZE={TT_ENTRIES}",
               "-o", out, "dama_api.c", "bitboard.c", "search.c", "rules.c"]
        log(f"  building {branch} ...")
        code, msg = run(cmd, cwd=os.path.join(wt, "c_port"))
        if code != 0 or not os.path.exists(out):
            raise RuntimeError(f"engine build failed for {branch} (exit {code}):\n{msg[-1500:]}")
    finally:
        run(["git", "worktree", "remove", wt, "--force"], cwd=v.root)
    log(f"  {branch}: {os.path.getsize(out):,} B  net {net_blob(v.root, branch)}")
    return out


def build_driver(v, src_rel, out_name, log):
    """Rebuild the match driver from the repo's CURRENT sources into build/.

    Never reuse the checked-in .exe: brazilian's was three days stale, predating
    an ABI bump, and no amount of rebuilding the DLLs could fix it. Building into
    build/ rather than the repo keeps every engine repo untouched.
    """
    os.makedirs(BUILD, exist_ok=True)
    out = os.path.join(BUILD, out_name)
    src = os.path.join(v.root, src_rel.replace("/", os.sep))
    if not os.path.exists(src):
        raise RuntimeError(f"driver source missing: {src}")
    cmd = [ZIG, "cc", "-O2", "-std=c11", "-mcpu=baseline", f"-I{v.cport}",
           "-Wl,--stack,33554432", "-o", out, src]
    cmd += [os.path.join(v.cport, f) for f in v.driver_extra]
    log(f"  building driver {os.path.basename(src)} ...")
    code, msg = run(cmd, cwd=v.cport)
    if code != 0 or not os.path.exists(out):
        raise RuntimeError(f"driver build failed (exit {code}):\n{msg[-2000:]}")
    return out


# ── match ───────────────────────────────────────────────────────────────────

def build_argv(v, exe, dll_a, dll_b, pair, games, seed, mode,
               depth_a, depth_b, ms_a, ms_b, open_plies, safety_ms=30000,
               losslog=False):
    """The two argv shapes. Getting this wrong is silent, not an error.

    Both shapes carry a limit for each side. Passing the same value twice is the
    symmetric match; that is all this used to do.

    losslog is appended ONLY where a driver understands it: gate_match_depth.c
    (brazilian, any mode - the C side defaults it to 0 either way) and
    match_driver_ms.c (filipino's ms driver). match_driver_depth.c, used by the
    fixed-depth NEWSIDE path, was never touched, so nothing is appended there -
    an extra positional argument would either be silently misread as something
    else or trip that driver's own argc check.
    """
    if v.argv == ARGV_ASIDE:
        # gate_match_depth: <dllA> <dllB> <pairs> <seed> <depth>
        #                   [safety_ms] [rand_plies] [pairName] [tbA] [tbB]
        #                   [depthB] [safety_msB] [losslog]
        # A casual block is the same binary: depth capped out of the way, budget
        # in the safety_ms slot. B's two limits are LAST, after the tablebase
        # slots, because they were appended to an argv that scripts already
        # passed positionally.
        pairs = games // 2
        da, db = (50, 50) if mode == "ms" else (depth_a, depth_b)
        ga, gb = (ms_a, ms_b) if mode == "ms" else (safety_ms, safety_ms)
        return [exe, dll_a, dll_b, str(pairs), str(seed), str(da),
                str(ga), str(open_plies), pair, "none", "none", str(db), str(gb),
                "1" if losslog else "0"]
    # match_driver_depth / _ms: <new> <old> <pair> <newX> <oldX> <games> <seed> [openPlies] ...
    if mode == "ms":
        return [exe, dll_a, dll_b, pair, str(ms_a), str(ms_b), str(games), str(seed),
                str(open_plies), "1" if losslog else "0"]
    return [exe, dll_a, dll_b, pair, str(depth_a), str(depth_b), str(games), str(seed),
            str(open_plies), str(safety_ms)]


def limit_text(c, side):
    """'fixed depth 10' / '10 ms/move' for one side of the config."""
    if c["mode"] == "depth":
        return f"fixed depth {c['depth_' + side]}"
    return f"{c['ms_' + side]} ms/move"


def is_asym(c):
    if c["mode"] == "depth":
        return c["depth_a"] != c["depth_b"]
    return c["ms_a"] != c["ms_b"]


RE_ASIDE = re.compile(r"game=(\d+)\s+Aside=(\S)\s+result=(\S+)\s+plies=(\d+)")
RE_NEWSIDE = re.compile(r"game=(\d+)\s+newSide=(\S)\s+result=(\S+)\s+plies=(\d+)")


def parse_line(v, line, seed):
    """-> (game_index, side, 'A'|'B'|'D', plies) or None."""
    if v.argv == ARGV_ASIDE:
        m = RE_ASIDE.search(line)
        win_a, win_b = "A", "B"
    else:
        m = RE_NEWSIDE.search(line)
        win_a, win_b = "NEW", "OLD"
    if not m:
        return None
    g, side, res, plies = int(m.group(1)), m.group(2), m.group(3), int(m.group(4))
    if res == win_a:
        r = "A"
    elif res == win_b:
        r = "B"
    else:
        r = "D"
    return (seed, g, side, r, plies)


# ── loss recording (ms mode only - see build_argv's losslog note) ───────────

RE_LOSS_BEGIN = re.compile(r"LOSSLOG_BEGIN game=(\d+) side=(\S) plies=(\d+)")
RE_LOSS_BOARD = re.compile(r"LOSSLOG_BOARD (\d+) (\S+)")


def write_loss_file(v, branch_a, branch_b, sha_a, sha_b, net_a, net_b, c,
                    stamp, seed, game, side, plies, boards, log):
    """One JSON file per A-loss. JSON, not a custom format, because
    reviewer.py is new and gains nothing from inventing a parser when
    json.load does the job - it only needs to render `boards`, a flat list of
    64-char snapshots, one per ply plus the terminal position. No rules engine
    needed on the reviewing side.
    """
    rec = dict(
        variant=v.name, branch_a=branch_a, branch_b=branch_b,
        sha_a=sha_a, sha_b=sha_b, net_a=net_a, net_b=net_b,
        mode=c["mode"],
        depth_a=c["depth_a"], depth_b=c["depth_b"],
        ms_a=c["ms_a"], ms_b=c["ms_b"],
        open_plies=c["open_plies"],
        seed=seed, game=game, a_side=side, result="B", plies=plies,
        boards=boards,
    )
    name = (f"{v.name}_{safe_tag(branch_a)}_vs_{safe_tag(branch_b)}_{stamp}"
            f"_seed{seed}_g{game}.json")
    path = os.path.join(LOSED, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rec, f, indent=1)
    log(f"    loss recorded: {name}  ({plies} plies, A played {side})")


# ── tally (ported from the repos' tally_pair.ps1 - same maths, same fields) ──

def elo_of(score):
    if score <= 0:
        return -800.0
    if score >= 1:
        return 800.0
    return round(-400.0 * math.log10(1.0 / score - 1.0), 1)


def tally(games):
    """games: list of (seed, g, side, 'A'|'B'|'D', plies)."""
    n = len(games)
    if n == 0:
        return None
    w = sum(1 for x in games if x[3] == "A")
    l = sum(1 for x in games if x[3] == "B")
    d = sum(1 for x in games if x[3] == "D")
    score = (w + d / 2.0) / n
    var = (w * (1 - score) ** 2 + l * (0 - score) ** 2 + d * (0.5 - score) ** 2) / n
    se = math.sqrt(var / n)
    lo = max(0.0001, score - 1.96 * se)
    hi = min(0.9999, score + 1.96 * se)

    # Paired-genuine / bias. Games 2k and 2k+1 share one opening with colours
    # swapped. If both are decisive and the SAME COLOUR won both, that is the
    # opening talking, not the engine - count it as bias and drop it. Group by
    # seed too, so shards cannot contaminate each other's pairs.
    pairs = {}
    for seed, g, side, r, plies in games:
        pairs.setdefault((seed, g // 2), []).append((side, r))
    gA = gB = bias = 0
    for _, members in pairs.items():
        dec = [m for m in members if m[1] != "D"]
        if len(dec) == 2:
            def winner_colour(side, r):
                if r == "A":
                    return side
                return "O" if side == "X" else "X"
            c0 = winner_colour(*dec[0])
            c1 = winner_colour(*dec[1])
            if c0 == c1:
                bias += 1
                continue
        for _side, r in dec:
            if r == "A":
                gA += 1
            elif r == "B":
                gB += 1
    return dict(
        games=n, w=w, l=l, d=d, score=score, se=se,
        elo=elo_of(score), ci=(elo_of(lo), elo_of(hi)),
        genuine_a=gA, genuine_b=gB, bias=bias,
        draw_pct=round(100.0 * d / n, 1),
        plies=round(sum(x[4] for x in games) / float(n), 1),
    )


def format_table(meta, t, shortfalls):
    L = []
    L.append("=" * 66)
    L.append(f"  {meta['variant']}   {meta['branch_a']}  vs  {meta['branch_b']}")
    L.append("=" * 66)
    L.append(f"  when      : {meta['when']}")
    L.append(f"  A limit   : {meta['limit_a']}")
    L.append(f"  B limit   : {meta['limit_b']}")
    L.append(f"  A         : {meta['branch_a']}  {meta['sha_a']}  net {meta['net_a']}")
    L.append(f"  B         : {meta['branch_b']}  {meta['sha_b']}  net {meta['net_b']}")
    L.append(f"  openPlies : {meta['open_plies']}   shards: {meta['shards']}   TT: 32 MB/side")
    L.append("")
    if t is None:
        L.append("  NO GAMES PARSED - see the log above for the driver's error.")
    else:
        L.append(f"  Games   : {t['games']}")
        L.append(f"  W-L-D   : {t['w']}-{t['l']}-{t['d']}   (W = A = {meta['branch_a']})")
        L.append(f"  Score%  : {round(100 * t['score'], 2)} +/-{round(100 * 1.96 * t['se'], 2)}")
        L.append(f"  Elo     : {t['elo']}")
        L.append(f"  CI95    : [{t['ci'][0]}, {t['ci'][1]}]")
        L.append(f"  Genuine : +{t['genuine_a']}/-{t['genuine_b']}")
        L.append(f"  Bias    : {t['bias']}")
        L.append(f"  Draw%   : {t['draw_pct']}")
        L.append(f"  Plies   : {t['plies']}")
    L.append("")
    for s in shortfalls:
        L.append(f"  {s}")
    if shortfalls:
        L.append("")
        L.append("  Asymmetric shortfall does NOT always mean a handicap: an engine that")
        L.append("  proves a win returns before nominal depth, so the winning side shows")
        L.append("  more. Read it alongside the W-L-D.")
    if meta["asym"]:
        L.append("")
        L.append("  !! THE TWO SIDES RAN DIFFERENT LIMITS. This Elo is NOT a net-vs-net")
        L.append("     measurement - it compares two CONFIGURATIONS. A candidate holding")
        L.append("     its own at a smaller limit is better per unit of search, which is")
        L.append("     what a player feels; it is not the net's strength at equal search,")
        L.append("     and it must not be pooled with a symmetric block.")
    if meta["timed"]:
        L.append("")
        L.append("  Time-budget block: wall-clock, so it is NOT poolable with any other")
        L.append("  run. Machine load changes the result. Only equal fixed depth pools.")
    L.append("=" * 66)
    return "\n".join(L)


# ── the run, on a worker thread ─────────────────────────────────────────────

class Runner(threading.Thread):
    def __init__(self, cfg, q, stop):
        super().__init__(daemon=True)
        self.cfg, self.q, self.stop = cfg, q, stop
        self.procs = []

    def log(self, s):
        self.q.put(("log", s))

    def run(self):
        try:
            self._go()
        except Exception as e:                                  # noqa: BLE001
            self.log(f"\nERROR: {e}")
            self.q.put(("done", None))

    def _go(self):
        c = self.cfg
        v = VARIANTS[c["variant"]]
        a, b = c["branch_a"], c["branch_b"]

        # ABI gate, where the symbol exists at all.
        abi_a, abi_b = abi_of(v.root, a), abi_of(v.root, b)
        if abi_a is not None and abi_b is not None and abi_a != abi_b:
            raise RuntimeError(
                f"ABI mismatch: {a} is ABI {abi_a}, {b} is ABI {abi_b}.\n"
                "  These cannot be matched - the engine's function signature changed\n"
                "  between them, so one side would be called through the wrong typedef.")
        if abi_a is None:
            self.log(f"note: {v.repo} has no DAMA_ABI_VERSION - no ABI gate possible here.")

        self.log(f"\n[1/3] building engines  (TT 32 MB/side, identical both sides)")
        dll_a = build_dll(v, a, self.log)
        dll_b = build_dll(v, b, self.log) if b != a else dll_a
        if b == a:
            self.log(f"  {b}: same branch as A - null test, expect ~50%")
        elif os.path.getsize(dll_a) == os.path.getsize(dll_b):
            import hashlib

            def h(p):
                return hashlib.sha256(open(p, "rb").read()).hexdigest()
            if h(dll_a) == h(dll_b):
                self.log("  WARNING: the two DLLs are byte-identical - this will measure nothing.")
        if self.stop.is_set():
            return

        self.log(f"\n[2/3] building driver from {v.repo}'s current sources")
        src = v.ms_driver_src if (c["mode"] == "ms" and v.ms_mode == "ms_driver") else v.driver_src
        exe = build_driver(v, src, f"{v.name}_driver.exe", self.log)

        # Computed once, shared by every loss file AND the final table - a loss
        # written mid-run must carry the SAME identity the summary reports, not
        # a value re-queried later (irrelevant here since branches do not move
        # mid-run, but it also means one stamp ties a run's losses to its table).
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        sha_a, sha_b = short_sha(v.root, a), short_sha(v.root, b)
        net_a, net_b = net_blob(v.root, a), net_blob(v.root, b)

        losslog = bool(c.get("losslog"))
        if losslog:
            os.makedirs(LOSED, exist_ok=True)

        self.log(f"\n[3/3] playing {c['games']} games")
        games, shortfalls = [], []
        losses_written = 0
        shards = max(1, c["shards"])
        per = (c["games"] // 2) // shards * 2          # even games per shard
        if per == 0:
            per, shards = c["games"], 1
        stride = per + 100                              # seeds must not overlap
        total = per * shards
        done = 0
        self.q.put(("progress", 0, total))

        for i in range(shards):
            if self.stop.is_set():
                break
            seed = c["seed"] + i * stride
            argv = build_argv(v, exe, dll_a, dll_b, c["pair"], per, seed,
                              c["mode"], c["depth_a"], c["depth_b"],
                              c["ms_a"], c["ms_b"], c["open_plies"],
                              losslog=losslog)
            self.log(f"  shard {i}: seed {seed}, {per} games")
            p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, bufsize=1, errors="replace")
            self.procs.append(p)
            # None outside a LOSSLOG block; a list (possibly empty) while
            # buffering one. The driver only ever emits a block for a real
            # A-loss, so every block that reaches LOSSLOG_END gets written.
            loss_ctx = None
            for line in p.stdout:
                if self.stop.is_set():
                    p.terminate()
                    break
                line = line.rstrip()
                if losslog:
                    m_begin = RE_LOSS_BEGIN.match(line)
                    if m_begin:
                        loss_ctx = (int(m_begin.group(1)), m_begin.group(2),
                                   int(m_begin.group(3)), [])
                        continue
                    if loss_ctx is not None:
                        if line == "LOSSLOG_END":
                            g, side, plies, boards = loss_ctx
                            write_loss_file(v, a, b, sha_a, sha_b, net_a, net_b, c,
                                            stamp, seed, g, side, plies, boards, self.log)
                            losses_written += 1
                            loss_ctx = None
                            continue
                        m_board = RE_LOSS_BOARD.match(line)
                        if m_board:
                            loss_ctx[3].append(m_board.group(2))
                            continue
                        # unrecognized line inside a block - fall through
                        # rather than silently swallowing it
                rec = parse_line(v, line, seed)
                if rec:
                    games.append(rec)
                    done += 1
                    self.q.put(("progress", done, total))
                elif "shortfall" in line:
                    shortfalls.append(line)
                    self.log(f"    {line}")
                elif line and not line.startswith("pairs="):
                    self.log(f"    {line}")
            p.wait()
            if p.returncode != 0 and not self.stop.is_set():
                self.log(f"    driver exited {p.returncode}")

        if losslog:
            self.log(f"\n  recorded {losses_written} loss(es) to {LOSED}")

        t = tally(games)
        meta = dict(
            variant=v.name, branch_a=a, branch_b=b,
            sha_a=sha_a, sha_b=sha_b,
            net_a=net_a, net_b=net_b,
            limit_a=limit_text(c, "a"), limit_b=limit_text(c, "b"),
            asym=is_asym(c), timed=(c["mode"] == "ms"),
            open_plies=c["open_plies"], shards=shards,
            when=datetime.now().strftime("%Y-%m-%d %H:%M"),
        )
        table = format_table(meta, t, shortfalls)

        os.makedirs(RESULT, exist_ok=True)
        path = os.path.join(RESULT, f"{v.name}_{safe_tag(a)}_vs_{safe_tag(b)}_{stamp}.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(table + "\n")
        self.log(f"\nwrote {path}")
        self.q.put(("done", table))

    def kill(self):
        for p in self.procs:
            try:
                p.terminate()
            except Exception:                                   # noqa: BLE001
                pass


# ── UI ──────────────────────────────────────────────────────────────────────

class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.runner = None
        self.stop = threading.Event()
        root.title("z-match-ui  -  engine A/B")
        root.geometry("1000x740")

        top = ttk.Frame(root, padding=10)
        top.pack(fill="x")

        ttk.Label(top, text="Variant").grid(row=0, column=0, sticky="w")
        self.variant = ttk.Combobox(top, state="readonly", width=16,
                                    values=list(VARIANTS.keys()))
        self.variant.grid(row=1, column=0, padx=(0, 12))
        self.variant.bind("<<ComboboxSelected>>", self.on_variant)

        ttk.Label(top, text="Branch A  (candidate)").grid(row=0, column=1, sticky="w")
        self.br_a = ttk.Combobox(top, state="readonly", width=30)
        self.br_a.grid(row=1, column=1, padx=(0, 12))

        ttk.Label(top, text="Branch B  (baseline)").grid(row=0, column=2, sticky="w")
        self.br_b = ttk.Combobox(top, state="readonly", width=30)
        self.br_b.grid(row=1, column=2, padx=(0, 12))

        ttk.Label(top, text="Mode").grid(row=0, column=3, sticky="w")
        self.mode = ttk.Combobox(top, state="readonly", width=14,
                                 values=["fixed depth", "ms per move"])
        self.mode.set("fixed depth")
        self.mode.grid(row=1, column=3, padx=(0, 12))
        self.mode.bind("<<ComboboxSelected>>", self.on_mode)

        # Search limits, one per side. Both sides use the same KIND (whatever
        # Mode says); only the value differs. Untick "same limit both sides" to
        # ask e.g. "does A at 10 ms hold B at 1000 ms?" - see ASYMMETRIC LIMITS
        # in the module docstring before quoting the Elo that comes back.
        row2 = ttk.Frame(root, padding=(10, 6))
        row2.pack(fill="x")
        self.depth_a, self.w_depth_a = self._spin(row2, "Depth A", 0, 10, 1, 30)
        self.depth_b, self.w_depth_b = self._spin(row2, "Depth B", 1, 10, 1, 30)
        self.ms_a, self.w_ms_a = self._spin(row2, "ms/move A", 2, 300, 10, 60000)
        self.ms_b, self.w_ms_b = self._spin(row2, "ms/move B", 3, 300, 10, 60000)
        self.same = tk.BooleanVar(value=True)
        ttk.Checkbutton(row2, text="same limit both sides", variable=self.same,
                        command=self.on_same).grid(row=0, column=8, sticky="w")

        row3 = ttk.Frame(root, padding=(10, 0))
        row3.pack(fill="x")
        self.games, _ = self._spin(row3, "Games", 0, 100, 2, 100000)
        self.shards, _ = self._spin(row3, "Shards", 1, 2, 1, 8)
        self.open_plies, _ = self._spin(row3, "Open plies", 2, 1, 0, 12)
        # ms-per-move only, and only where the driver understands it
        # (brazilian / filipino) - see build_argv's losslog note. Defaults ON
        # so a candidate that turns out to be losing gets caught by habit
        # rather than by remembering to tick a box.
        self.losslog = tk.BooleanVar(value=True)
        self.losslog_chk = ttk.Checkbutton(
            row3, text="Record A's losses (ms mode)", variable=self.losslog)
        self.losslog_chk.grid(row=0, column=6, sticky="w", padx=(14, 0))

        btns = ttk.Frame(root, padding=10)
        btns.pack(fill="x")
        self.run_btn = ttk.Button(btns, text="Run match", command=self.on_run)
        self.run_btn.pack(side="left")
        self.stop_btn = ttk.Button(btns, text="Stop", command=self.on_stop, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        self.pb = ttk.Progressbar(btns, length=340, mode="determinate")
        self.pb.pack(side="left", padx=12)
        self.pb_lbl = ttk.Label(btns, text="idle")
        self.pb_lbl.pack(side="left")

        self.note = ttk.Label(root, text="", foreground="#555", padding=(12, 0), wraplength=960)
        self.note.pack(fill="x")

        self.log = scrolledtext.ScrolledText(root, height=30, font=("Consolas", 9))
        self.log.pack(fill="both", expand=True, padx=10, pady=10)

        for var in (self.depth_a, self.ms_a):
            var.trace_add("write", self._mirror)
        self.on_same()

        self.variant.set("brazilian")
        self.on_variant()
        self.on_mode()
        self.root.after(100, self.poll)

    def _spin(self, parent, label, col, default, lo, hi):
        ttk.Label(parent, text=label).grid(row=0, column=col * 2, sticky="e", padx=(0, 4))
        var = tk.StringVar(value=str(default))
        w = ttk.Spinbox(parent, from_=lo, to=hi, textvariable=var, width=9)
        w.grid(row=0, column=col * 2 + 1, padx=(0, 14))
        return var, w

    def _mirror(self, *_):
        """Keep B's boxes showing what B will actually be given while linked -
        a stale number in a greyed box is how you talk yourself into believing
        a match ran at settings it never ran at."""
        if self.same.get():
            self.depth_b.set(self.depth_a.get())
            self.ms_b.set(self.ms_a.get())

    def on_same(self):
        state = "disabled" if self.same.get() else "normal"
        self.w_depth_b.config(state=state)
        self.w_ms_b.config(state=state)
        self._mirror()

    def on_mode(self, _e=None):
        """Loss recording only makes sense in ms mode, and only where a driver
        understands the flag - keep the checkbox greyed out and forced off
        everywhere else, so a stale tick from a prior variant/mode can never
        silently do nothing (build_argv also refuses to send it anywhere else,
        but a disabled+unticked box is the honest UI state to show for it)."""
        v = VARIANTS.get(self.variant.get())
        available = self.mode.get() == "ms per move" and v is not None and bool(v.ms_mode)
        self.losslog_chk.config(state="normal" if available else "disabled")
        if not available:
            self.losslog.set(False)

    def say(self, s):
        self.log.insert("end", s + "\n")
        self.log.see("end")

    def on_variant(self, _e=None):
        v = VARIANTS[self.variant.get()]
        if not os.path.isdir(v.root):
            self.note.config(text=f"{v.repo} not found at {v.root}")
            self.br_a["values"] = self.br_b["values"] = []
            return
        bs = branches(v.root)
        self.br_a["values"] = self.br_b["values"] = bs
        if bs:
            self.br_a.set(bs[-1])
            self.br_b.set(bs[-2] if len(bs) > 1 else bs[-1])
        self.open_plies.set(str(v.open_plies))
        extra = "" if v.ms_mode else "   ms-per-move is not available for this repo."
        self.note.config(text=f"{v.note}{extra}")
        self.on_mode()
        self.say(f"\n{v.name}: {len(bs)} branches in {v.repo}")
        for b in bs:
            a = abi_of(v.root, b)
            self.say(f"   {b:<28} {short_sha(v.root, b):<10} net {net_blob(v.root, b):<12}"
                     f" abi {a if a is not None else '-'}")

    def on_run(self):
        v = VARIANTS[self.variant.get()]
        mode = "depth" if self.mode.get() == "fixed depth" else "ms"
        if mode == "ms" and not v.ms_mode:
            messagebox.showerror("Not available",
                                 f"{v.repo} has no time-budget driver. Use fixed depth.")
            return
        try:
            games = int(self.games.get())
            depth_a, depth_b = int(self.depth_a.get()), int(self.depth_b.get())
            ms_a, ms_b = int(self.ms_a.get()), int(self.ms_b.get())
        except ValueError:
            messagebox.showerror("Numbers", "Games, depths and ms budgets must be numbers.")
            return
        if games % 2:
            messagebox.showerror("Games", "Games must be even - they are played as "
                                          "colour-swapped pairs sharing one opening.")
            return
        if min(depth_a, depth_b, ms_a, ms_b) < 1:
            messagebox.showerror("Limits", "Every depth and ms budget must be at least 1 - "
                                           "the drivers reject 0 rather than treating it "
                                           "as 'no limit'.")
            return
        # Belt-and-suspenders, matching on_mode's own condition: even if the
        # checkbox were somehow ticked while disabled, losslog only ever goes
        # to True when the mode is actually ms.
        losslog = mode == "ms" and bool(self.losslog.get())
        cfg = dict(
            variant=v.name, branch_a=self.br_a.get(), branch_b=self.br_b.get(),
            mode=mode, depth_a=depth_a, depth_b=depth_b, ms_a=ms_a, ms_b=ms_b,
            games=games, shards=int(self.shards.get()),
            open_plies=int(self.open_plies.get()),
            seed=int(time.time()) % 100000,
            pair=f"{v.name[:3].upper()}{datetime.now().strftime('%H%M%S')}",
            losslog=losslog,
        )
        self.stop.clear()
        self.run_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.say("\n" + "=" * 60)
        self.say(f"A {cfg['branch_a']} @ {limit_text(cfg, 'a')}   vs   "
                 f"B {cfg['branch_b']} @ {limit_text(cfg, 'b')}   |  {games} games")
        if is_asym(cfg):
            self.say("ASYMMETRIC LIMITS: the Elo below compares two CONFIGURATIONS, "
                     "not two nets, and does not pool with a symmetric block.")
        if losslog:
            self.say(f"Recording every A-loss to {LOSED}")
        self.runner = Runner(cfg, self.q, self.stop)
        self.runner.start()

    def on_stop(self):
        self.stop.set()
        if self.runner:
            self.runner.kill()
        self.say("stopping ...")

    def poll(self):
        try:
            while True:
                kind, *rest = self.q.get_nowait()
                if kind == "log":
                    self.say(rest[0])
                elif kind == "progress":
                    done, total = rest
                    self.pb["maximum"] = max(1, total)
                    self.pb["value"] = done
                    self.pb_lbl.config(text=f"{done} / {total} games")
                elif kind == "done":
                    if rest[0]:
                        self.say("\n" + rest[0])
                    self.run_btn.config(state="normal")
                    self.stop_btn.config(state="disabled")
                    self.pb_lbl.config(text="done")
        except queue.Empty:
            pass
        self.root.after(100, self.poll)


def main():
    if not os.path.exists(ZIG):
        raise SystemExit(f"error: zig not found at {ZIG} - needed to build the engines.")
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
