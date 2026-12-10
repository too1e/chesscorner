"""Think time vs move quality.

Every timed game is run through the bundled Stockfish (the same WASM build the page uses, driven by Node), once,
and cached per game. For each of my moves we keep how long I spent (from the PGN clock), how much winning chance
the move gave away, whether it was the engine's top move, and how hard the position was (the gap between the best
and second-best move: a big gap means only one move worked). `summary()` pools that into the Time tab.
"""
import io
import json
import math
import os
import shutil
import statistics
from multiprocessing import Pool

import chess
import chess.engine
import chess.pgn

import stats

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(stats.APP, "chesscom", "thinktime.json")
ENGINE_JS = os.path.join(HERE, "engine", "stockfish-17.1-lite-single-03e3232.js")
DEPTH = 12
VERSION = 1
CONTROLS = {"600": "Rapid 10 min", "300": "Blitz 5 min", "180": "Blitz 3 min", "180+2": "Blitz 3+2", "60": "Bullet 1 min"}
CUTS = {600: [5, 10, 20, 40], 300: [2, 4, 8, 15], 180: [1, 2, 4, 8], 60: [0.5, 1, 2, 4]}   # think-time buckets (s)
CLIP = 1000
BALANCED = 500       # only judge moves while the game was still in the balance (|eval| <= 5 pawns)
MIN_MOVES = 800      # a clock needs this many judged moves to get its own view
# each cached move: [move number, seconds spent, clock before (s), win% given away, played the top move,
#                    eval before (cp, my side), best-vs-second gap (win%), pieces on the board]
NUM, SPENT, CLK, DROP, BEST, EVAL, GAP, PIECES = range(8)


def win_pct(cp):
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


def move_acc(d):
    return max(0.0, min(100.0, 103.1668 * math.exp(-0.04354 * d) - 3.1669))


def node():
    return shutil.which("node") or next((p for p in ("/opt/homebrew/bin/node", "/usr/local/bin/node") if os.path.exists(p)), None)


def load():
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            c = json.load(f)
        return c if c.get("v") == VERSION else {"v": VERSION, "games": {}}
    except Exception:
        return {"v": VERSION, "games": {}}


# ---------- analysing a game (runs in worker processes) ----------
_eng = None


def _init(cmd):
    global _eng
    _eng = chess.engine.SimpleEngine.popen_uci(cmd)


def _score(info, color):
    return max(-CLIP, min(CLIP, info["score"].pov(color).score(mate_score=10000)))


def _analyse(g):
    me_white = g["white"]["username"].lower() == stats.USERNAME
    me = chess.WHITE if me_white else chess.BLACK
    base, inc = (int(x) for x in (g["time_control"].split("+") + ["0"])[:2])
    game = chess.pgn.read_game(io.StringIO(g["pgn"]))
    nodes = list(game.mainline())
    board = game.board()
    white_evals, best, gap, pieces = [], {}, {}, {}
    for k in range(len(nodes) + 1):
        if board.is_game_over():
            w = board.outcome().winner
            white_evals.append(0 if w is None else (CLIP if w else -CLIP))
        else:
            mine = board.turn == me
            infos = _eng.analyse(board, chess.engine.Limit(depth=DEPTH), multipv=2 if mine else 1)
            white_evals.append(_score(infos[0], chess.WHITE))
            if mine:
                best[k] = infos[0]["pv"][0] if infos[0].get("pv") else None
                gap[k] = win_pct(_score(infos[0], me)) - win_pct(_score(infos[1], me)) if len(infos) > 1 else 100.0
                pieces[k] = len(board.piece_map())
        if k < len(nodes):
            board.push(nodes[k].move)
    clock = {True: float(base), False: float(base)}
    out = []
    for i, nd in enumerate(nodes):
        white = i % 2 == 0
        clk = nd.clock()
        before = clock[white]
        spent = None if clk is None else max(0.0, before - clk + (inc if i >= 2 else 0))
        if clk is not None:
            clock[white] = clk
        if white != me_white or spent is None or i not in best:
            continue
        b, a = white_evals[i], white_evals[i + 1]
        if not me_white:
            b, a = -b, -a
        out.append([i // 2 + 1, round(spent, 1), round(before, 1), round(max(0.0, win_pct(b) - win_pct(a)), 1),
                    int(nd.move == best[i]), b, round(gap[i], 1), pieces[i]])
    return g["uuid"], out


def update(raw):
    """Analyse any timed game not in the cache yet. Returns how many were added (0 if Node isn't available)."""
    cache = load()
    todo = [g for g in raw if g.get("time_control") in CONTROLS and g.get("pgn") and g.get("rules", "chess") == "chess"
            and g.get("uuid") and g["uuid"] not in cache["games"]]
    exe = node()
    if not todo or not exe or not os.path.exists(ENGINE_JS):
        return 0
    added = 0
    with Pool(min(7, max(1, (os.cpu_count() or 2) - 1)), initializer=_init, initargs=([exe, ENGINE_JS],)) as pool:
        for uid, moves in pool.imap_unordered(_safe, todo, chunksize=2):
            cache["games"][uid] = moves
            added += 1
    tmp = CACHE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, separators=(",", ":"))
    os.replace(tmp, CACHE_PATH)
    return added


def _safe(g):
    try:
        return _analyse(g)
    except Exception:
        return g["uuid"], []


# ---------- pooling it into the tab ----------
def _rate(ms, test):
    return round(100 * sum(1 for m in ms if test(m)) / len(ms), 1) if ms else None


def _row(ms, **extra):
    if not ms:
        return {"n": 0, **extra}
    return {"n": len(ms), "blunder": _rate(ms, lambda m: m[DROP] > 20), "mistake": _rate(ms, lambda m: m[DROP] > 10),
            "best": _rate(ms, lambda m: m[BEST]), "acc": round(sum(move_acc(m[DROP]) for m in ms) / len(ms), 1), **extra}


def _med(xs):
    xs = list(xs)
    return round(statistics.median(xs), 1) if xs else None


def _phase(m):
    return "opening" if m[NUM] <= 10 else "endgame" if m[PIECES] <= 12 else "middlegame"


def _buckets(ms, cuts):
    edges = [0] + cuts + [None]
    return [_row([m for m in ms if m[SPENT] >= lo and (hi is None or m[SPENT] < hi)], lo=lo, hi=hi) for lo, hi in zip(edges, edges[1:])]


def summary(raw):
    cache = load()["games"]
    by_ctl = {}
    for g in raw:
        ctl = g.get("time_control")
        if ctl in CONTROLS and g.get("uuid") in cache:
            by_ctl.setdefault(ctl, []).append((g, cache[g["uuid"]]))
    out = []
    for ctl, label in CONTROLS.items():
        games = by_ctl.get(ctl, [])
        base = int(ctl.split("+")[0])
        cuts = CUTS[base]
        allm = [m for _, ms in games for m in ms]
        live = [m for m in allm if abs(m[EVAL]) <= BALANCED]
        if len(live) < MIN_MOVES:
            continue
        blunders = [m for m in live if m[DROP] > 20]
        phases = []
        for ph in ("opening", "middlegame", "endgame"):
            p = [m for m in live if _phase(m) == ph]
            phases.append(_row(p, key=ph, found=_med(m[SPENT] for m in p if m[BEST]),
                               blundered=_med(m[SPENT] for m in p if m[DROP] > 20), typical=_med(m[SPENT] for m in p)))
        diff = []
        for key, lo, hi in (("easy", 0, 5), ("medium", 5, 20), ("critical", 20, None)):
            d = [m for m in live if m[GAP] >= lo and (hi is None or m[GAP] < hi)]
            diff.append(_row(d, key=key, share=_rate(blunders, lambda m: m[GAP] >= lo and (hi is None or m[GAP] < hi)),
                             typical=_med(m[SPENT] for m in d), by_time=_buckets(d, cuts)))
        crit = next(d for d in diff if d["key"] == "critical")
        # how long you can look for the one good move before more time stops helping: the last bucket where you
        # still found it at least 60% of the time (needs 20+ moves in a bucket to count)
        decide = None
        for b in crit["by_time"]:
            if b["n"] >= 20 and b["best"] is not None and b["best"] >= 60 and b["hi"] is not None:
                decide = b["hi"]
        own = [len(ms) for _, ms in games if ms]
        left = [ms[-1][CLK] / base for _, ms in games if ms]
        out.append({
            "control": ctl, "label": label, "base": base, "games": len(games), "moves": len(live),
            "typical": _med(m[SPENT] for m in live), "cuts": cuts,
            "by_time": _buckets(live, cuts),
            "blunders": {"n": len(blunders), "fast": _rate(blunders, lambda m: m[SPENT] < cuts[0]),
                         "typical": _med(m[SPENT] for m in blunders)},
            "by_clock": [_row([m for m in live if lo <= m[CLK] / base < hi], lo=lo, hi=hi) for lo, hi in ((0.5, 9), (0.25, 0.5), (0.1, 0.25), (0, 0.1))],
            "phases": phases, "difficulty": diff, "decide_by": decide,
            "game": {"moves": _med(own), "clock_left": _med(left)},
        })
    return {"controls": out, "depth": DEPTH}
