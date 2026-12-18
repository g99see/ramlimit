"""TUI for ramlimit (curses, no external dependencies)."""

import curses
import locale
import os
import shlex
import subprocess
import time

import ramlimit as rl

REFRESH = 2.0  # seconds between data refreshes


# ---------- data ----------

def meminfo():
    d = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            d[k] = int(v.split()[0]) * 1024
    return d


class Data:
    def __init__(self, system):
        self.system = system
        self.procs = []   # dict(name, pids, rss, unit)
        self.limits = []  # dict(unit, pids, names, rss, cur, max, high, swapmax, swapcur, oom)
        self.mem = {}
        self.stamp = 0

    def refresh(self):
        self.mem = meminfo()
        limits = []
        for unit, p in rl.list_units(self.system):
            if not (rl.num(p.get("MemoryMax")) or rl.num(p.get("MemoryHigh"))):
                continue  # limit removed but process still lives in our scope — hide it
            cg = p.get("ControlGroup", "")
            pids = rl.cgroup_pids(cg)
            limits.append(dict(
                unit=unit, pids=pids, pid=rl.main_pid(pids),
                names=sorted({rl.proc_name(x) for x in pids}),
                rss=sum(rl.proc_rss(x) for x in pids),
                cur=rl.num(p.get("MemoryCurrent")),
                max=rl.num(p.get("MemoryMax")),
                high=rl.num(p.get("MemoryHigh")),
                swapmax=rl.num(p.get("MemorySwapMax")),
                swapcur=rl.num(p.get("MemorySwapCurrent")),
                oom=rl.oom_kills(cg)))
        self.limits = limits
        by_unit = {l["unit"]: l for l in limits}
        procs = []
        for rss, name, pids in rl.top_procs(10_000):
            units = {rl.unit_of_pid(p) for p in pids} - {None}
            unit = units.pop() if len(units) == 1 else None
            procs.append(dict(name=name, pids=pids, pid=rl.main_pid(pids), rss=rss, unit=unit,
                              lim=by_unit.get(unit)))
        self.procs = procs
        self.stamp = time.time()


def lim_value(l):
    """(bytes, 'hard'|'soft'|None)"""
    if not l:
        return None, None
    if l["max"]:
        return l["max"], "hard"
    if l["high"]:
        return l["high"], "soft"
    return None, None


# ---------- drawing ----------

C_OK, C_WARN, C_BAD, C_HEAD, C_DIM, C_ACC = range(1, 7)


def init_colors():
    curses.start_color()
    try:
        curses.use_default_colors()
        bg = -1
    except curses.error:
        bg = curses.COLOR_BLACK
    curses.init_pair(C_OK, curses.COLOR_GREEN, bg)
    curses.init_pair(C_WARN, curses.COLOR_YELLOW, bg)
    curses.init_pair(C_BAD, curses.COLOR_RED, bg)
    curses.init_pair(C_HEAD, curses.COLOR_BLACK, curses.COLOR_CYAN)
    curses.init_pair(C_DIM, 8 if curses.COLORS > 8 else curses.COLOR_WHITE, bg)
    curses.init_pair(C_ACC, curses.COLOR_CYAN, bg)


def put(win, y, x, text, attr=0):
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return
    text = text[: max(0, w - x - (1 if y == h - 1 else 0))]
    try:
        win.addstr(y, x, text, attr)
    except curses.error:
        pass


def level_color(frac):
    if frac is None:
        return curses.color_pair(C_DIM)
    if frac >= 0.9:
        return curses.color_pair(C_BAD) | curses.A_BOLD
    if frac >= 0.7:
        return curses.color_pair(C_WARN)
    return curses.color_pair(C_OK)


def bar(win, y, x, width, frac):
    frac = max(0.0, min(1.0, frac or 0))
    full = int(round(frac * width))
    put(win, y, x, "█" * full, level_color(frac))
    put(win, y, x + full, "░" * (width - full), curses.color_pair(C_DIM))


# ---------- input ----------

_ESC_SEQ = {"[A": curses.KEY_UP, "[B": curses.KEY_DOWN, "[C": curses.KEY_RIGHT, "[D": curses.KEY_LEFT,
            "OA": curses.KEY_UP, "OB": curses.KEY_DOWN, "OC": curses.KEY_RIGHT, "OD": curses.KEY_LEFT,
            "[H": curses.KEY_HOME, "[F": curses.KEY_END, "OH": curses.KEY_HOME, "OF": curses.KEY_END,
            "[5~": curses.KEY_PPAGE, "[6~": curses.KEY_NPAGE, "[3~": curses.KEY_DC, "[Z": curses.KEY_BTAB}


def read_key(win):
    """get_wch plus parsing of escape sequences curses did not recognise itself."""
    ch = win.get_wch()
    if ch != "\x1b":
        return ch
    win.nodelay(True)
    seq = ""
    try:
        while len(seq) < 4:
            try:
                c = win.get_wch()
            except curses.error:
                break
            if not isinstance(c, str):
                break
            seq += c
            if seq in _ESC_SEQ:
                return _ESC_SEQ[seq]
    finally:
        win.nodelay(False)
    return "\x1b" if not seq else _ESC_SEQ.get(seq, None)

class Field:
    def __init__(self, label, value="", hint="", choices=None):
        self.label, self.value, self.hint, self.choices = label, value, hint, choices


def form(stdscr, title, fields, info="", err=""):
    """Simple modal form. Returns a list of values, or None on Esc."""
    curses.curs_set(1)
    idx = 0
    while True:
        H, W = stdscr.getmaxyx()
        w = min(70, W - 4)
        h = len(fields) * 2 + 6 + (1 if info else 0)
        y0, x0 = max(0, (H - h) // 2), max(0, (W - w) // 2)
        win = curses.newwin(h, w, y0, x0)
        win.keypad(True)
        win.bkgd(" ", curses.color_pair(0))
        win.erase()
        win.box()
        put(win, 0, 2, f" {title} ", curses.A_BOLD | curses.color_pair(C_ACC))
        row = 1
        if info:
            put(win, row, 2, info, curses.color_pair(C_DIM))
            row += 1
        cursor = None
        for i, f in enumerate(fields):
            row += 1
            sel = i == idx
            put(win, row, 2, f"{f.label:<8}", curses.A_BOLD if sel else 0)
            if f.choices:
                txt = f"‹ {f.value} ›"
                put(win, row, 11, txt, curses.A_REVERSE if sel else curses.color_pair(C_ACC))
            else:
                box_w = w - 14
                shown = f.value[-(box_w - 1):]
                put(win, row, 11, shown.ljust(box_w), curses.A_UNDERLINE | (curses.A_BOLD if sel else 0))
                if sel:
                    cursor = (row, 11 + len(shown))
            put(win, row + 1, 11, f.hint, curses.color_pair(C_DIM))
            row += 1
        put(win, h - 2, 2, err, curses.color_pair(C_BAD))
        put(win, h - 1, 2, " Enter apply · Esc cancel · Tab/↑↓ field · ←→ choose ",
            curses.color_pair(C_DIM))
        if cursor:
            win.move(*cursor)
        else:
            curses.curs_set(0)
        win.refresh()
        if cursor:
            curses.curs_set(1)

        try:
            ch = read_key(win)
        except curses.error:
            continue
        f = fields[idx]
        if ch == "\x1b":
            curses.curs_set(0)
            return None
        if ch in ("\n", "\r", curses.KEY_ENTER):
            curses.curs_set(0)
            return [x.value for x in fields]
        if ch in ("\t", curses.KEY_DOWN):
            idx = (idx + 1) % len(fields)
        elif ch in (curses.KEY_BTAB, curses.KEY_UP):
            idx = (idx - 1) % len(fields)
        elif f.choices and ch in (curses.KEY_LEFT, curses.KEY_RIGHT, " "):
            step = -1 if ch == curses.KEY_LEFT else 1
            f.value = f.choices[(f.choices.index(f.value) + step) % len(f.choices)]
        elif not f.choices and ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            f.value = f.value[:-1]
        elif not f.choices and ch == "\x15":  # Ctrl+U
            f.value = ""
        elif not f.choices and isinstance(ch, str) and ch.isprintable():
            f.value += ch
        elif ch == curses.KEY_RESIZE:
            stdscr.erase()
            stdscr.refresh()
        err = ""


def confirm(stdscr, text):
    H, W = stdscr.getmaxyx()
    w = min(max(len(text) + 6, 30), W - 2)
    win = curses.newwin(5, w, (H - 5) // 2, (W - w) // 2)
    win.box()
    put(win, 1, 2, text, curses.A_BOLD)
    put(win, 3, 2, "y — yes · any other key — no", curses.color_pair(C_DIM))
    win.refresh()
    ch = read_key(win)
    return ch in ("y", "Y", "д", "Д", "н", "Н")  # н is the y key on the Russian layout, д is "да" (yes)


# ---------- application ----------

class App:
    def __init__(self, stdscr, system):
        self.s = stdscr
        self.d = Data(system)
        self.system = system
        self.tab = 0
        self.sel = [0, 0]
        self.top = [0, 0]
        self.filter = ""
        self.msg = ("", 0)
        self.msg_t = 0

    # --- messages ---
    def say(self, text, color=C_OK):
        self.msg = (text, color)
        self.msg_t = time.time()

    # --- rows of the current tab ---
    def rows(self):
        if self.tab == 0:
            f = self.filter.lower()
            if not f:
                return self.d.procs
            if f.isdigit():  # a number filters by PID (any process of the group)
                return [p for p in self.d.procs if f in p["name"].lower() or int(f) in p["pids"]]
            return [p for p in self.d.procs if f in p["name"].lower()]
        return self.d.limits

    # --- drawing ---
    def draw(self):
        s = self.s
        s.erase()
        H, W = s.getmaxyx()
        m = self.d.mem
        tot, avail = m.get("MemTotal", 1), m.get("MemAvailable", 0)
        used = tot - avail
        st, sf = m.get("SwapTotal", 0), m.get("SwapFree", 0)

        put(s, 0, 0, " " * W, curses.color_pair(C_HEAD))
        put(s, 0, 1, "ramlimit", curses.color_pair(C_HEAD) | curses.A_BOLD)
        put(s, 0, 11, "limit RAM usage of processes" + (" · system" if self.system else ""),
            curses.color_pair(C_HEAD))

        x = 1
        put(s, 2, x, "RAM ")
        bw = max(10, min(30, W // 4))
        bar(s, 2, x + 4, bw, used / tot)
        put(s, 2, x + 5 + bw, f"{rl.human(used)} / {rl.human(tot)}")
        x2 = x + 5 + bw + 18
        if st:
            put(s, 2, x2, "Swap ")
            bar(s, 2, x2 + 5, bw // 2, (st - sf) / st)
            put(s, 2, x2 + 6 + bw // 2, f"{rl.human(st - sf)} / {rl.human(st)}")

        # tabs
        tabs = [f" 1 Processes ({len(self.d.procs)}) ", f" 2 Limits ({len(self.d.limits)}) "]
        x = 1
        for i, t in enumerate(tabs):
            put(s, 4, x, t, curses.A_REVERSE | curses.A_BOLD if i == self.tab else curses.color_pair(C_DIM))
            x += len(t) + 1
        if self.tab == 0 and self.filter:
            put(s, 4, x + 2, f"filter: {self.filter}", curses.color_pair(C_WARN))

        list_y = 6
        list_h = H - list_y - 2
        if self.tab == 0:
            self.draw_procs(list_y, list_h, W)
        else:
            self.draw_limits(list_y, list_h, W)

        # status and key hints
        text, color = self.msg
        if text and time.time() - self.msg_t < 8:
            put(s, H - 2, 1, text, curses.color_pair(color) | curses.A_BOLD)
        keys = ("↑↓ select  Enter limit  r remove  n run  / filter  Tab switch tab  q quit"
                if self.tab == 0 else
                "↑↓ select  Enter edit  r remove  n run  Tab switch tab  q quit")
        put(s, H - 1, 0, " " * W, curses.color_pair(C_HEAD))
        put(s, H - 1, 1, keys, curses.color_pair(C_HEAD))
        s.refresh()

    def scroll(self, n_rows, list_h):
        t = self.tab
        self.sel[t] = max(0, min(self.sel[t], n_rows - 1))
        if self.sel[t] < self.top[t]:
            self.top[t] = self.sel[t]
        if self.sel[t] >= self.top[t] + list_h:
            self.top[t] = self.sel[t] - list_h + 1
        self.top[t] = max(0, min(self.top[t], max(0, n_rows - list_h)))
        return self.top[t]

    def draw_procs(self, y, h, W):
        s = self.s
        put(s, y, 1, f"{'MEMORY':>8} {'PROC':>4} {'PID':>7}  {'LIMIT':>8}  {'USED OF LIMIT':<16}  NAME", curses.A_BOLD)
        rows = self.rows()
        h -= 1
        top = self.scroll(len(rows), h)
        tot = self.d.mem.get("MemTotal", 1)
        for i, p in enumerate(rows[top: top + h]):
            idx = top + i
            yy = y + 1 + i
            selected = idx == self.sel[0]
            lim, mode = lim_value(p["lim"])
            if selected:
                put(s, yy, 0, " " * W, curses.A_REVERSE)
            base = curses.A_REVERSE if selected else 0
            put(s, yy, 1, f"{rl.human(p['rss']):>8} {len(p['pids']):>4} ", base)
            put(s, yy, 15, f"{p['pid']:>7}  ", base | curses.color_pair(C_ACC))
            if lim:
                usage = p["lim"]["cur"] or 0
                usage = max(usage, p["rss"])
                frac = usage / lim
                put(s, yy, 24, f"{rl.human(lim):>8}{'~' if mode == 'soft' else ' '}",
                    base | curses.color_pair(C_ACC) | curses.A_BOLD)
                bar(s, yy, 35, 10, frac)
                put(s, yy, 46, f"{int(frac * 100):>4}%", base | level_color(frac))
            else:
                put(s, yy, 24, f"{'—':>8}", base | curses.color_pair(C_DIM))
                put(s, yy, 35, f"{p['rss'] * 100 / tot:>4.1f}% RAM", base | curses.color_pair(C_DIM))
            put(s, yy, 53, p["name"], base | (curses.A_BOLD if lim else 0))
        if not rows:
            put(s, y + 2, 3, "nothing found", curses.color_pair(C_DIM))

    def draw_limits(self, y, h, W):
        s = self.s
        put(s, y, 1, f"{'USED':>8} {'LIMIT':>8} {'MODE':<8} {'':<12} {'SWAP':>7} {'OOM':>4} {'PID':>7}  PROCESSES",
            curses.A_BOLD)
        rows = self.rows()
        h -= 1
        top = self.scroll(len(rows), h)
        for i, l in enumerate(rows[top: top + h]):
            idx = top + i
            yy = y + 1 + i
            selected = idx == self.sel[1]
            base = curses.A_REVERSE if selected else 0
            if selected:
                put(s, yy, 0, " " * W, curses.A_REVERSE)
            lim, mode = lim_value(l)
            usage = max(l["cur"] or 0, l["rss"])
            frac = usage / lim if lim else None
            put(s, yy, 1, f"{rl.human(usage):>8} {rl.human(lim) if lim else 'none':>8} {mode or 'removed':<8} ", base)
            if lim:
                bar(s, yy, 28, 8, frac)
                put(s, yy, 36, f"{int(frac * 100):>3}%", base | level_color(frac))
            sw = rl.human(l["swapcur"]) if l["swapcur"] else "0"
            if l["swapmax"] == 0:
                sw = "off"
            put(s, yy, 41, f"{sw:>7} ", base)
            put(s, yy, 49, f"{l['oom']:>4}", base | (curses.color_pair(C_BAD) | curses.A_BOLD if l["oom"] else 0))
            put(s, yy, 54, f"{l['pid'] or '—':>7}", base | curses.color_pair(C_ACC))
            put(s, yy, 63, f"{len(l['pids'])}: {', '.join(l['names'])}", base | curses.A_BOLD)
        if not rows:
            put(s, y + 2, 3, "no active limits — pick a process in tab 1 and press Enter",
                curses.color_pair(C_DIM))

    # --- actions ---
    def current(self):
        rows = self.rows()
        if not rows:
            return None
        return rows[max(0, min(self.sel[self.tab], len(rows) - 1))]

    def limit_form(self, title, info, lim=None, mode=None, need_cmd=False):
        fields = []
        if need_cmd:
            fields.append(Field("Command", "", "e.g. firefox  or  steam -silent"))
        fields += [
            Field("Limit", rl.human(lim).replace(".0", "") if lim else "",
                  "512M · 1G · 2.5G · 25% (of total RAM)"),
            Field("Mode", mode or "hard", "←→: hard — killed when exceeded, soft — only throttled",
                  choices=["hard", "soft"]),
            Field("Swap", "", "empty — unchanged · 0 — no swap · 1G · max"),
        ]
        err = ""
        while True:
            vals = form(self.s, title, fields, info, err)
            if vals is None:
                return None
            try:
                if need_cmd:
                    cmd = shlex.split(vals[0])
                    if not cmd:
                        rl.die("enter a command")
                    vals = vals[1:]
                else:
                    cmd = None
                limit = rl.parse_size(vals[0]) if vals[0].strip() else rl.die("enter a limit")
                if limit is None:
                    rl.die("to remove a limit press r")
                swap = rl.parse_swap(vals[2])
                return cmd, limit, vals[1] == "soft", swap
            except (rl.RamlimitError, ValueError) as e:
                err = str(e)  # show the error in the form and reopen it
                self.draw()

    def act_limit(self):
        cur = self.current()
        if not cur:
            return
        if self.tab == 0:
            lim, mode = lim_value(cur["lim"])
            info = f"{len(cur['pids'])} process(es), using {rl.human(cur['rss'])} now"
            res = self.limit_form(f"Limit: {cur['name']}", info, lim, mode)
            if not res:
                return
            _, limit, soft, swap = res
            try:
                pids = rl.with_descendants([p for p in cur["pids"] if os.path.exists(f"/proc/{p}")])
                if not pids:
                    rl.die("the process has already exited")
                unit, existed = rl.apply_limit(pids, limit, swap, soft, self.system)
                warn = ""
                if cur["rss"] > limit and not soft:
                    warn = " ⚠ already above the limit — may be killed"
                self.say(f"✔ {cur['name']}: limit {rl.human(limit)}{' (soft)' if soft else ''}{warn}",
                         C_WARN if warn else C_OK)
            except rl.RamlimitError as e:
                self.say(str(e), C_BAD)
        else:
            lim, mode = lim_value(cur)
            res = self.limit_form(f"Limit: {', '.join(cur['names']) or cur['unit']}", cur["unit"], lim, mode)
            if not res:
                return
            _, limit, soft, swap = res
            try:
                rl.set_props(cur["unit"], rl.mem_props(limit, swap, soft), self.system)
                self.say(f"✔ limit updated: {rl.human(limit)}{' (soft)' if soft else ''}")
            except rl.RamlimitError as e:
                self.say(str(e), C_BAD)
        self.d.refresh()

    def act_remove(self):
        cur = self.current()
        if not cur:
            return
        unit = cur["unit"]
        if not unit:
            self.say("this process is not limited", C_WARN)
            return
        name = cur.get("name") or ", ".join(cur["names"])
        if not confirm(self.s, f"Remove the limit from \"{name}\"?"):
            return
        try:
            rl.remove_limit(unit, self.system)
            self.say(f"✔ limit removed: {name} (process keeps running)")
        except rl.RamlimitError as e:
            self.say(str(e), C_BAD)
        self.d.refresh()

    def act_run(self):
        res = self.limit_form("Run with a limit", "the program runs independently of this window",
                              need_cmd=True)
        if not res:
            return
        cmd, limit, soft, swap = res
        try:
            full, unit = rl.build_run_cmd(cmd, limit, swap, soft, self.system)
            proc = subprocess.Popen(full, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, start_new_session=True)
            time.sleep(0.4)
            if proc.poll() not in (None, 0):
                err = proc.stderr.read().decode(errors="replace").strip().splitlines()
                rl.die(err[-1] if err else f"failed to start (exit code {proc.returncode})")
            self.say(f"✔ started: {' '.join(cmd)} · limit {rl.human(limit)}")
        except (rl.RamlimitError, OSError) as e:
            self.say(str(e), C_BAD)
        self.d.refresh()

    def act_filter(self):
        vals = form(self.s, "Filter by name", [Field("Name", self.filter, "name or PID · empty — show all")])
        if vals is not None:
            self.filter = vals[0].strip()
            self.sel[0] = 0

    # --- main loop ---
    def loop(self):
        curses.curs_set(0)
        self.s.keypad(True)
        self.s.timeout(250)
        curses.mousemask(curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED | curses.BUTTON4_PRESSED
                         | getattr(curses, "BUTTON5_PRESSED", 0))
        self.d.refresh()
        while True:
            if time.time() - self.d.stamp > REFRESH:
                try:
                    self.d.refresh()
                except rl.RamlimitError as e:
                    self.say(str(e), C_BAD)
            self.draw()
            try:
                ch = read_key(self.s)
            except curses.error:
                continue
            finally:
                self.s.timeout(250)
            H, _ = self.s.getmaxyx()
            page = max(1, H - 8)
            t = self.tab
            if ch in ("q", "й"):
                return
            elif ch == "\x1b":
                self.filter = ""
            elif ch in ("\t", curses.KEY_BTAB):
                self.tab = 1 - self.tab
            elif ch == "1":
                self.tab = 0
            elif ch == "2":
                self.tab = 1
            elif ch in (curses.KEY_UP, "k", "л"):
                self.sel[t] -= 1
            elif ch in (curses.KEY_DOWN, "j", "о"):
                self.sel[t] += 1
            elif ch == curses.KEY_PPAGE:
                self.sel[t] -= page
            elif ch == curses.KEY_NPAGE:
                self.sel[t] += page
            elif ch == curses.KEY_HOME:
                self.sel[t] = 0
            elif ch == curses.KEY_END:
                self.sel[t] = 10 ** 9
            elif ch in ("\n", "\r", curses.KEY_ENTER, "e", "l", "у", "д"):
                self.act_limit()
            elif ch in ("r", "к", curses.KEY_DC):
                self.act_remove()
            elif ch in ("n", "т"):
                self.act_run()
            elif ch in ("/", ".") and self.tab == 0:
                self.act_filter()
            elif ch in ("u", "г"):  # force refresh (Cyrillic aliases = same keys on the Russian layout)
                self.d.refresh()
            elif ch == curses.KEY_MOUSE:
                try:
                    _, mx, my, _, bstate = curses.getmouse()
                except curses.error:
                    continue
                if bstate & curses.BUTTON4_PRESSED:
                    self.sel[t] -= 3
                elif bstate & getattr(curses, "BUTTON5_PRESSED", 0):
                    self.sel[t] += 3
                elif my == 4:
                    self.tab = 0 if mx < 22 else 1
                elif my >= 7:
                    self.sel[t] = self.top[t] + (my - 7)
            self.sel[t] = max(0, min(self.sel[t], len(self.rows()) - 1))


def run_tui(system=False):
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")

    def main(stdscr):
        init_colors()
        App(stdscr, system).loop()

    curses.wrapper(main)
