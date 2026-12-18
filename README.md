# ramlimit

Limit RAM usage of Linux processes with cgroups v2 (systemd scopes). Command-line interface plus an interactive terminal UI. Depends only on Python 3 and systemd.

```
 ramlimit  limit RAM usage of processes

 RAM ████████░░░░░░░░░░░░ 6.4G / 15.3G      Swap ██████░░░░ 2.5G / 4.0G

  1 Processes (63)   2 Limits (1)

   MEMORY PROC     PID     LIMIT  USED OF LIMIT     NAME
     1.0G    3  698674         —    6.6% RAM         Isolated Web Co
     4.1M    1  737463    200.0M   ░░░░░░░░░░    2%  sleep
```

## Usage

```
ramlimit                         interactive TUI
ramlimit run 2G -- firefox       start a program with a 2 GB limit
ramlimit limit firefox 1.5G      limit a running process (by name or PID, children included)
ramlimit list                    active limits
ramlimit set firefox 3G          change a limit
ramlimit remove firefox          remove a limit (the process keeps running)
ramlimit top                     top memory consumers
```

Sizes: `512M`, `2G`, `1.5G`, `25%` (of total RAM).

Options:

- `--soft` — soft limit (`MemoryHigh`): the process is throttled and pushed to swap, but never killed.
- `--swap 0|1G|max` — how much swap the process may use. With `--swap 0`, exceeding a hard limit kills the process right away.
- `--system` — use the system systemd instance, for other users' processes and system services (run with `sudo`).

A hard limit (the default) sets `MemoryMax` plus `MemoryHigh` at 90% of it: the kernel first reclaims memory and swaps, and the OOM killer only fires if that is not enough.

### TUI keys

| Key | Action |
|---|---|
| ↑ ↓, PgUp/PgDn, mouse | select |
| Enter | set or change a limit |
| r | remove a limit |
| n | run a new program with a limit |
| / | filter by name or PID (Esc clears) |
| Tab, 1, 2 | switch tab |
| q | quit |

## How it works

Each limited process (with its children) is moved into a transient systemd scope `ramlimit-<name>-<id>.scope` via `StartTransientUnit`; limits are cgroup v2 memory properties of that scope. Limits last until the processes exit or the machine reboots. Memory a process allocated *before* being limited stays charged to its old cgroup, so `list` shows both the cgroup usage and the processes' RSS.

## Requirements

- Linux with cgroups v2 (unified hierarchy)
- systemd with the `memory` controller delegated to user managers (the default on current distributions)
- Python 3.8+

## Install

- **AppImage:** download `ramlimit-x86_64.AppImage` from Releases, `chmod +x`, run.
- **Build the AppImage yourself:** `./build-appimage.sh` (downloads a standalone Python and appimagetool; output in `dist/`).
- **From source:** `install -Dm755 ramlimit.py ramlimit_tui.py -t ~/.local/lib/ramlimit && ln -s ~/.local/lib/ramlimit/ramlimit.py ~/.local/bin/ramlimit`

## License

MIT
