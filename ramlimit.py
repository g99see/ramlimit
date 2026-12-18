#!/usr/bin/env python3
"""ramlimit — limit RAM usage of processes via cgroups v2 (systemd).

Examples:
  ramlimit                         TUI (same as: ramlimit tui)
  ramlimit run 2G -- firefox       run a program with a 2 GB limit
  ramlimit limit firefox 1.5G      limit a running process (by name or PID)
  ramlimit list                    show active limits
  ramlimit set <unit|pid> 3G       change a limit
  ramlimit remove <unit|pid>       remove a limit
  ramlimit top                     processes using the most memory
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time

__version__ = "0.1.1"
PREFIX = "ramlimit-"
UID = os.getuid()


# ---------- helpers ----------

class RamlimitError(Exception):
    pass


def die(msg):
    raise RamlimitError(msg)


def total_ram():
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    return 0


def parse_size(s):
    """'512M', '2G', '1.5G', '30%', '1073741824', 'max' -> bytes (or None for 'max')."""
    s = s.strip().lower()
    if s in ("max", "infinity", "none", "0"):
        return None
    if s.endswith("%"):
        pct = float(s[:-1])
        if not 0 < pct <= 100:
            die(f"percentage must be between 0 and 100: {s}")
        return int(total_ram() * pct / 100)
    m = re.fullmatch(r"([\d.]+)\s*([kmgt]?)i?b?", s)
    if not m:
        die(f"invalid size '{s}' (examples: 512M, 2G, 1.5G, 30%)")
    num, unit = float(m.group(1)), m.group(2)
    mult = {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}[unit]
    val = int(num * mult)
    if val < 16 << 20:
        die("limit below 16M — the process would die immediately, this is surely a mistake")
    return val


def parse_swap(s):
    """'' -> None (leave as is), '0' -> 0 (no swap), '1G' -> bytes, 'max' -> -1 (unlimited)."""
    s = (s or "").strip().lower()
    if not s:
        return None
    if s == "0":
        return 0
    if s in ("max", "infinity"):
        return -1
    m = re.fullmatch(r"([\d.]+)\s*([kmgt]?)i?b?", s)
    if not m:
        die(f"invalid swap size '{s}'")
    return int(float(m.group(1)) * {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}[m.group(2)])


def human(n):
    if n is None:
        return "—"
    n = float(n)
    for u in ("B", "K", "M", "G", "T"):
        if n < 1024 or u == "T":
            return f"{n:.0f}{u}" if u in ("B", "K") else f"{n:.1f}{u}"
        n /= 1024


def run(cmd, check=True, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if check and r.returncode != 0:
        die(f"{' '.join(cmd[:4])}...: {r.stderr.strip() or r.stdout.strip()}")
    return r


def proc_name(pid):
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip()
    except OSError:
        return "?"


def proc_cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode(errors="replace").strip()
    except OSError:
        return ""


def proc_rss(pid):
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def proc_uid(pid):
    try:
        return os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return -1


def proc_cgroup(pid):
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            for line in f:
                if line.startswith("0::"):
                    return line[3:].strip()
    except OSError:
        pass
    return ""


def proc_ppid(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            data = f.read()
        return int(data[data.rfind(")") + 2:].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def main_pid(pids):
    """The group's root process: the one whose parent is not in the group (lowest PID if several)."""
    if not pids:
        return None
    group = set(pids)
    roots = [p for p in pids if proc_ppid(p) not in group]
    return min(roots or pids)


def all_pids():
    return [int(p) for p in os.listdir("/proc") if p.isdigit()]


def children_map():
    kids = {}
    for pid in all_pids():
        try:
            with open(f"/proc/{pid}/stat") as f:
                data = f.read()
            ppid = int(data[data.rfind(")") + 2:].split()[1])
            kids.setdefault(ppid, []).append(pid)
        except (OSError, ValueError, IndexError):
            pass
    return kids


def with_descendants(pids):
    kids = children_map()
    out, stack = set(), list(pids)
    while stack:
        p = stack.pop()
        if p in out:
            continue
        out.add(p)
        stack.extend(kids.get(p, []))
    return sorted(out)


def resolve_target(target):
    """PID or process name -> list of PIDs (own processes only unless root)."""
    if target.isdigit():
        pid = int(target)
        if not os.path.exists(f"/proc/{pid}"):
            die(f"no process with PID {pid}")
        return [pid]
    me = os.getpid()
    pids = []
    for pid in all_pids():
        if pid == me:
            continue
        if UID != 0 and proc_uid(pid) != UID:
            continue
        name = proc_name(pid)
        exe = os.path.basename(proc_cmdline(pid).split(" ")[0]) if proc_cmdline(pid) else ""
        if name == target or exe == target:
            pids.append(pid)
    if not pids:
        die(f"no processes named '{target}'")
    return pids


def unit_of_pid(pid):
    """If the process is already in one of our scopes, return the unit name."""
    for part in reversed(proc_cgroup(pid).split("/")):
        if part.startswith(PREFIX) and part.endswith(".scope"):
            return part
    return None


def safe_name(s):
    s = re.sub(r"[^A-Za-z0-9_.-]", "_", s)[:40] or "proc"
    return s


def systemctl(system):
    return ["systemctl"] if system else ["systemctl", "--user"]


def mem_props(limit, swap, soft):
    """systemd properties."""
    props = []
    if soft:
        props.append(("MemoryHigh", limit))
        props.append(("MemoryMax", None))
    else:
        props.append(("MemoryMax", limit))
        # soft threshold slightly below the hard one: the kernel starts reclaiming
        # memory (cache, swap) before the OOM killer kicks in
        props.append(("MemoryHigh", int(limit * 0.9)))
    if swap is not None:
        props.append(("MemorySwapMax", None if swap < 0 else swap))
    return props


# ---------- commands ----------

def build_run_cmd(command, limit, swap, soft, system, name=None):
    name = name or safe_name(os.path.basename(command[0]))
    unit = f"{PREFIX}{name}-{int(time.time())}.scope"
    cmd = ["systemd-run", "--scope", "--quiet", f"--unit={unit}", "--collect"]
    if not system:
        cmd.insert(1, "--user")
    for k, v in mem_props(limit, swap, soft):
        if v is not None:
            cmd.append(f"--property={k}={v}")
    return cmd + ["--", *command], unit


def cmd_run(a):
    if not a.command:
        die("put the command after --, e.g.: ramlimit run 2G -- firefox")
    limit = parse_size(a.size)
    if limit is None:
        die("run needs an actual limit")
    cmd, unit = build_run_cmd(a.command, limit, parse_swap(a.swap), a.soft, a.system, a.name)
    print(f"▶ {' '.join(a.command)}  [limit {human(limit)}"
          f"{', soft' if a.soft else ''}{', swap ' + a.swap if a.swap else ''}]  unit: {unit}",
          file=sys.stderr)
    os.execvp(cmd[0], cmd)


def start_scope_with_pids(unit, pids, props, system):
    bus = "--system" if system else "--user"
    args = ["busctl", bus, "call", "org.freedesktop.systemd1",
            "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
            "StartTransientUnit", "ssa(sv)a(sa(sv))", unit, "fail"]
    plist = [("PIDs", "au", [len(pids), *pids]),
             ("CollectMode", "s", ["inactive-or-failed"]),
             ("Description", "s", [f"ramlimit: {proc_name(pids[0])}"])]
    for k, v in props:
        if v is not None:
            plist.append((k, "t", [v]))
    args.append(str(len(plist)))
    for k, sig, vals in plist:
        args += [k, sig, *map(str, vals)]
    args.append("0")
    return run(args, check=False)


def apply_limit(pids, limit, swap, soft, system):
    """Limit a set of PIDs. Returns (unit, was_already_limited)."""
    existing = {unit_of_pid(p) for p in pids} - {None}
    if len(existing) == 1:
        unit = existing.pop()
        set_props(unit, mem_props(limit, swap, soft), system)
        return unit, True
    name = safe_name(proc_name(pids[0]))
    unit = f"{PREFIX}{name}-{pids[0]}.scope"
    r = start_scope_with_pids(unit, pids, mem_props(limit, swap, soft), system)
    if r.returncode != 0:
        err = r.stderr.strip()
        if not system:
            err += (" — the process seems to be outside your user systemd instance "
                    "(system service or TTY session); use sudo and --system")
        die(f"failed to create the limit: {err}")
    return unit, False


def remove_limit(unit, system):
    set_props(unit, [("MemoryMax", None), ("MemoryHigh", None), ("MemorySwapMax", None)], system)


def cmd_limit(a):
    limit = parse_size(a.size)
    if limit is None:
        die("to remove a limit use: ramlimit remove")
    pids = resolve_target(a.target)
    if not a.no_children:
        pids = with_descendants(pids)
    unit, existed = apply_limit(pids, limit, parse_swap(a.swap), a.soft, a.system)
    if existed:
        print("process was already limited, limit updated")
        return show_one(unit, a.system)
    total = sum(proc_rss(p) for p in pids)
    print(f"✔ {proc_name(pids[0])}: {len(pids)} process(es), using {human(total)} now, "
          f"limit {human(limit)}{' (soft)' if a.soft else ''} → {unit}")
    if total > limit and not a.soft:
        print("⚠ the process already uses more than the limit — the kernel will push it to swap, "
              "and kill it (OOM) if that is not enough.")


def set_props(unit, props, system):
    cmd = [*systemctl(system), "set-property", "--runtime", unit]
    for k, v in props:
        cmd.append(f"{k}={'infinity' if v is None else v}")
    run(cmd)


def resolve_unit(target, system):
    if target.isdigit():
        u = unit_of_pid(int(target))
        if not u:
            die(f"process {target} is not limited by ramlimit")
        return u
    if not target.endswith(".scope"):
        # match by part of the name
        units = [u for u, *_ in list_units(system) if target in u]
        if len(units) == 1:
            return units[0]
        if len(units) > 1:
            die("several units match: " + ", ".join(units))
        die(f"no limit matching '{target}' (see ramlimit list)")
    return target


def cmd_set(a):
    unit = resolve_unit(a.target, a.system)
    limit = parse_size(a.size)
    if limit is None:
        set_props(unit, [("MemoryMax", None), ("MemoryHigh", None)], a.system)
    else:
        set_props(unit, mem_props(limit, None, a.soft), a.system)
    sw = parse_swap(a.swap)
    if sw is not None:
        set_props(unit, [("MemorySwapMax", None if sw < 0 else sw)], a.system)
    show_one(unit, a.system)


def cmd_remove(a):
    unit = resolve_unit(a.target, a.system)
    remove_limit(unit, a.system)
    print(f"✔ limit removed: {unit} (processes keep running)")


def unit_props(unit, system):
    r = run([*systemctl(system), "show", unit, "-p",
             "MemoryCurrent,MemoryMax,MemoryHigh,MemorySwapMax,MemorySwapCurrent,ControlGroup,Description"],
            check=False)
    d = {}
    for line in r.stdout.splitlines():
        k, _, v = line.partition("=")
        d[k] = v
    return d


def num(v):
    return int(v) if v and v.isdigit() and int(v) < (1 << 62) else None


def list_units(system):
    r = run([*systemctl(system), "list-units", "--type=scope", "--state=active",
             "--no-legend", "--plain", f"{PREFIX}*"], check=False)
    out = []
    for line in r.stdout.splitlines():
        unit = line.split()[0]
        p = unit_props(unit, system)
        if num(p.get("MemoryMax")) or num(p.get("MemoryHigh")):  # hide removed limits
            out.append((unit, p))
    return out


def cgroup_pids(cg):
    try:
        with open(f"/sys/fs/cgroup{cg}/cgroup.procs") as f:
            return [int(x) for x in f.read().split()]
    except OSError:
        return []


def oom_kills(cg):
    try:
        with open(f"/sys/fs/cgroup{cg}/memory.events") as f:
            for line in f:
                if line.startswith("oom_kill "):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0


def show_one(unit, system):
    p = unit_props(unit, system)
    print(f"{unit}: using {human(num(p.get('MemoryCurrent')))}, "
          f"max {human(num(p.get('MemoryMax')))}, high {human(num(p.get('MemoryHigh')))}, "
          f"swap-max {human(num(p.get('MemorySwapMax')))}")


def cmd_list(a):
    units = list_units(a.system)
    if not units:
        print("no active limits")
        return
    print(f"{'UNIT':<42} {'CGROUP':>9} {'RSS':>9} {'LIMIT':>9} {'SWAP':>8} {'OOM':>4} {'PID':>7}  PROCESSES")
    for unit, p in units:
        cur, mx, hi = num(p.get("MemoryCurrent")), num(p.get("MemoryMax")), num(p.get("MemoryHigh"))
        lim = human(mx) if mx else (human(hi) + "~" if hi else "none")
        cg = p.get("ControlGroup", "")
        pids = cgroup_pids(cg)
        names = sorted({proc_name(x) for x in pids})
        pct = f" {cur * 100 // mx}%" if cur and mx else ""
        rss = sum(proc_rss(x) for x in pids)
        print(f"{unit:<42} {human(cur):>9} {human(rss):>9} {lim:>9} {human(num(p.get('MemorySwapCurrent'))):>8} "
              f"{oom_kills(cg):>4} {main_pid(pids) or '—':>7}  {len(pids)}: {', '.join(names)[:40]}{pct}")


def top_procs(n):
    rows = []
    for pid in all_pids():
        if UID != 0 and proc_uid(pid) != UID:
            continue
        rss = proc_rss(pid)
        if rss:
            rows.append((rss, pid))
    # group by name — browsers spawn dozens of processes
    groups = {}
    for rss, pid in rows:
        name = proc_name(pid)
        g = groups.setdefault(name, [0, []])
        g[0] += rss
        g[1].append(pid)
    return sorted(((v[0], k, v[1]) for k, v in groups.items()), reverse=True)[:n]


def cmd_top(a):
    print(f"{'#':>3} {'MEMORY':>9} {'PROCS':>5} {'PID':>7}  NAME")
    for i, (rss, name, pids) in enumerate(top_procs(a.n), 1):
        lim = unit_of_pid(pids[0])
        print(f"{i:>3} {human(rss):>9} {len(pids):>5} {main_pid(pids):>7}  {name}{'  [' + lim + ']' if lim else ''}")


def cmd_tui(a):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        die("the TUI needs a terminal; use subcommands in scripts (ramlimit --help)")
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    from ramlimit_tui import run_tui
    run_tui(a.system)


# ---------- main ----------

def main():
    try:
        _main()
    except RamlimitError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


def _main():
    if not shutil.which("systemd-run"):
        die("systemd is required")
    if not os.path.exists("/sys/fs/cgroup/cgroup.controllers"):
        die("cgroups v2 (unified hierarchy) is required")

    ap = argparse.ArgumentParser(prog="ramlimit", description="Limit RAM usage of processes (cgroups v2)",
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="Examples:" + __doc__.split("Examples:")[1])
    ap.add_argument("--version", action="version", version=f"ramlimit {__version__}")
    ap.add_argument("--system", action="store_true", default=UID == 0,
                    help="use the system systemd instance (requires root)")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--swap", help="how much swap may be used (0 disables swap, max = unlimited)")
        p.add_argument("--soft", action="store_true",
                       help="soft limit (MemoryHigh): throttle and push to swap, never kill")

    p = sub.add_parser("run", help="run a command with a limit")
    p.add_argument("size")
    p.add_argument("--name", help="name for the unit")
    common(p)
    p.add_argument("command", nargs="*", help="command (after --)")

    p = sub.add_parser("limit", help="limit a running process (name or PID)")
    p.add_argument("target")
    p.add_argument("size")
    p.add_argument("--no-children", action="store_true", help="do not include child processes")
    common(p)

    p = sub.add_parser("set", help="change a limit (unit, part of name, or PID)")
    p.add_argument("target")
    p.add_argument("size")
    common(p)

    p = sub.add_parser("remove", help="remove a limit")
    p.add_argument("target")

    sub.add_parser("tui", help="interactive interface (default)")
    sub.add_parser("list", help="active limits")
    p = sub.add_parser("top", help="top memory consumers")
    p.add_argument("-n", type=int, default=15)

    argv = sys.argv[1:]
    tail = []
    if "--" in argv:
        i = argv.index("--")
        argv, tail = argv[:i], argv[i + 1:]
    a = ap.parse_args(argv)
    if a.cmd == "run":
        a.command = a.command + tail
    {"run": cmd_run, "limit": cmd_limit, "set": cmd_set, "remove": cmd_remove,
     "list": cmd_list, "top": cmd_top, "tui": cmd_tui, None: cmd_tui}[a.cmd](a)


if __name__ == "__main__":
    main()
