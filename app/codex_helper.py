#!/usr/bin/env python3

import argparse
import curses
import os
import pwd
import re
import shutil
import subprocess
import time
from collections import Counter
from collections import deque
from pathlib import Path


APP_NAME = "Codex-Helper"
APP_VERSION = "v1.0"
APP_AUTHOR = "Codex/TCG"
TODO_PRIORITIES = ("low", "normal", "high", "urgent")
ACTIVITY_LEVELS = {
    "UNSEEN": 0,
    "IDLE": 20,
    "DIRTY": 35,
    "I/O": 50,
    "THINK": 70,
    "BURST": 100,
}


def human_bytes(value):
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    value = float(max(0, value))
    idx = 0
    while value >= 1024 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    if idx == 0 or value >= 100:
        return f"{value:.0f} {units[idx]}"
    return f"{value:.1f} {units[idx]}"


def human_rate(value):
    return f"{human_bytes(value)}/s"


def human_duration(seconds):
    seconds = max(0, int(seconds))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, _ = divmod(seconds, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts[:3])


def clamp(value, low, high):
    return max(low, min(high, value))


def bar(percent, width):
    width = max(1, width)
    percent = clamp(percent, 0.0, 100.0)
    filled = int(round((percent / 100.0) * width))
    filled = clamp(filled, 0, width)
    return "#" * filled + "." * (width - filled)


def sparkline(values):
    palette = " .:-=+*#%@"
    if not values:
        return ""
    chars = []
    for value in values:
        idx = int(round((clamp(value, 0.0, 100.0) / 100.0) * (len(palette) - 1)))
        chars.append(palette[idx])
    return "".join(chars)


def history_sparkline(values, width, scale_max):
    if width <= 0:
        return ""
    recent = list(values)[-width:]
    if not recent:
        return " " * width
    scale = max(1.0, float(scale_max))
    normalized = [(value / scale) * 100.0 for value in recent]
    return sparkline(normalized).rjust(width)


def trim(text, width):
    text = str(text)
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[: width - 3] + "..."


def default_state_dir(app_root):
    xdg_state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg_state_home) if xdg_state_home else Path.home() / ".local" / "state"
    return base / "codex-helper" / app_root.name


def resolve_state_dir(app_root, requested=None):
    repo_state = app_root / "state"
    if requested:
        return Path(requested)
    preferred = default_state_dir(app_root)
    for candidate in (preferred, repo_state):
        try:
            candidate.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if candidate == preferred and repo_state.exists():
            for name in ("jotpad.txt", "todo.txt", "git_scratch.txt"):
                source = repo_state / name
                target = candidate / name
                if source.exists() and not target.exists():
                    try:
                        shutil.copy2(source, target)
                    except OSError:
                        pass
        return candidate
    return repo_state


class DashboardModel:
    def __init__(self, app_root, state_dir, refresh_interval, match_expr, user_scope):
        self.app_root = Path(app_root)
        self.state_dir = Path(state_dir)
        self.refresh_interval = refresh_interval
        self.match_expr = match_expr
        self.user_scope = user_scope
        self.current_uid = os.getuid()
        self.current_user = pwd.getpwuid(self.current_uid).pw_name
        self.jotpad_file = self.state_dir / "jotpad.txt"
        self.todo_file = self.state_dir / "todo.txt"
        self.git_scratch_file = self.state_dir / "git_scratch.txt"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.jotpad_file.touch(exist_ok=True)
        self.todo_file.touch(exist_ok=True)
        self.git_scratch_file.touch(exist_ok=True)
        self.cpu_prev_total = None
        self.cpu_prev_idle = None
        self.net_prev = None
        self.default_iface_cache = None
        self.cpu_history = deque(maxlen=20)
        self.mem_history = deque(maxlen=20)
        self.swap_history = deque(maxlen=20)
        self.disk_history = deque(maxlen=20)
        self.codex_history = deque(maxlen=20)
        self.net_rx_history = deque(maxlen=20)
        self.net_tx_history = deque(maxlen=20)
        self.activity_history = deque(maxlen=20)
        self.context_cache = {"agents": [], "skills": []}
        self.last_context_refresh = 0.0
        self.status_message = ""
        self.status_until = 0.0
        self.default_footer = (
            "Tab pane 1-4 focus [ ] session Enter dive v view f filter u scope "
            "g git m scratch j/t/x/d/p/y/c q start/quit"
        )
        self.event_history = deque(maxlen=12)
        self.latest_event = ""
        self.last_signals = None
        self.tick = 0

    def set_status(self, message, duration=5.0):
        self.status_message = message
        self.status_until = time.time() + duration

    def current_footer(self):
        if self.status_message and time.time() < self.status_until:
            return self.status_message
        if self.latest_event:
            return f"{self.default_footer} | Last change: {self.latest_event}"
        return self.default_footer

    def note_event(self, message):
        if not message:
            return
        if self.event_history and self.event_history[-1] == message:
            return
        self.event_history.append(message)
        self.latest_event = message

    def command_output(self, command):
        try:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError:
            return ""
        return result.stdout.strip()

    def read_cpu(self):
        try:
            with open("/proc/stat", "r", encoding="utf-8") as handle:
                parts = handle.readline().split()
        except OSError:
            return 0.0
        if len(parts) < 8:
            return 0.0
        user, nice, system, idle, iowait, irq, softirq, steal = map(int, parts[1:9])
        idle_all = idle + iowait
        total = user + nice + system + idle + iowait + irq + softirq + steal
        if self.cpu_prev_total is None:
            self.cpu_prev_total = total
            self.cpu_prev_idle = idle_all
            return 0.0
        diff_total = total - self.cpu_prev_total
        diff_idle = idle_all - self.cpu_prev_idle
        self.cpu_prev_total = total
        self.cpu_prev_idle = idle_all
        if diff_total <= 0:
            return 0.0
        return ((diff_total - diff_idle) / diff_total) * 100.0

    def read_memory(self):
        total = 0
        available = 0
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("MemTotal:"):
                        total = int(line.split()[1]) * 1024
                    elif line.startswith("MemAvailable:"):
                        available = int(line.split()[1]) * 1024
        except OSError:
            return {"percent": 0.0, "used": 0, "total": 0}
        used = max(0, total - available)
        percent = (used / total * 100.0) if total else 0.0
        return {"percent": percent, "used": used, "total": total}

    def read_swap(self):
        total = 0
        free = 0
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("SwapTotal:"):
                        total = int(line.split()[1]) * 1024
                    elif line.startswith("SwapFree:"):
                        free = int(line.split()[1]) * 1024
        except OSError:
            return {"percent": 0.0, "used": 0, "total": 0}
        used = max(0, total - free)
        percent = (used / total * 100.0) if total else 0.0
        return {"percent": percent, "used": used, "total": total}

    def read_load(self):
        try:
            load1, load5, load15 = os.getloadavg()
        except OSError:
            return (0.0, 0.0, 0.0)
        return (load1, load5, load15)

    def read_uptime(self):
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as handle:
                return float(handle.read().split()[0])
        except (OSError, ValueError, IndexError):
            return 0.0

    def read_disk(self):
        usage = shutil.disk_usage(self.app_root)
        percent = (usage.used / usage.total * 100.0) if usage.total else 0.0
        return {"percent": percent, "used": usage.used, "total": usage.total}

    def default_iface(self):
        if self.default_iface_cache:
            return self.default_iface_cache
        route_iface = self.command_output(["ip", "route", "show", "default"])
        if route_iface:
            parts = route_iface.split()
            if "dev" in parts:
                idx = parts.index("dev")
                if idx + 1 < len(parts):
                    self.default_iface_cache = parts[idx + 1]
                    return self.default_iface_cache
        try:
            with open("/proc/net/dev", "r", encoding="utf-8") as handle:
                for line in handle.readlines()[2:]:
                    name = line.split(":")[0].strip()
                    if name and name != "lo":
                        self.default_iface_cache = name
                        return self.default_iface_cache
        except OSError:
            return None
        return None

    def read_net(self):
        iface = self.default_iface()
        if not iface:
            return {"iface": "n/a", "rx_rate": 0, "tx_rate": 0}
        rx = 0
        tx = 0
        try:
            with open("/proc/net/dev", "r", encoding="utf-8") as handle:
                for line in handle.readlines()[2:]:
                    name, rest = line.split(":", 1)
                    if name.strip() == iface:
                        fields = rest.split()
                        rx = int(fields[0])
                        tx = int(fields[8])
                        break
        except (OSError, ValueError, IndexError):
            return {"iface": iface, "rx_rate": 0, "tx_rate": 0}
        now = time.monotonic()
        if not self.net_prev or self.net_prev["iface"] != iface:
            self.net_prev = {"iface": iface, "rx": rx, "tx": tx, "time": now}
            return {"iface": iface, "rx_rate": 0, "tx_rate": 0}
        elapsed = max(0.001, now - self.net_prev["time"])
        rx_rate = max(0, int((rx - self.net_prev["rx"]) / elapsed))
        tx_rate = max(0, int((tx - self.net_prev["tx"]) / elapsed))
        self.net_prev = {"iface": iface, "rx": rx, "tx": tx, "time": now}
        return {"iface": iface, "rx_rate": rx_rate, "tx_rate": tx_rate}

    def read_gpu(self):
        if not shutil.which("nvidia-smi"):
            return None
        output = self.command_output(
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ]
        )
        if not output:
            return None
        first = output.splitlines()[0]
        parts = [piece.strip() for piece in first.split(",")]
        if len(parts) < 3:
            return None
        try:
            util = float(parts[0])
            used = int(parts[1]) * 1024 * 1024
            total = int(parts[2]) * 1024 * 1024
        except ValueError:
            return None
        return {"percent": util, "used": used, "total": total}

    def read_processes(self):
        output = self.command_output(
            [
                "ps",
                "-eo",
                "user:16=,group:16=,uid=,pid=,ppid=,pcpu=,pmem=,etime=,etimes=,comm=,args=",
                "--sort=-pcpu",
            ]
        )
        records = []
        if not output:
            return records
        for line in output.splitlines():
            parts = line.split(None, 10)
            if len(parts) < 10:
                continue
            user = parts[0]
            group = parts[1]
            uid = int(parts[2])
            pid = int(parts[3])
            ppid = int(parts[4])
            pcpu = float(parts[5])
            pmem = float(parts[6])
            etime = parts[7]
            etimes = int(parts[8])
            comm = parts[9]
            args = parts[10] if len(parts) > 10 else comm
            if self.user_scope == "current" and uid != self.current_uid:
                continue
            records.append(
                {
                    "user": user,
                    "group": group,
                    "uid": uid,
                    "pid": pid,
                    "ppid": ppid,
                    "pcpu": pcpu,
                    "pmem": pmem,
                    "etime": etime,
                    "etimes": etimes,
                    "comm": comm,
                    "args": args,
                }
            )
        return records

    def codex_activity(self):
        records = self.read_processes()
        matcher = re.compile(self.match_expr, re.IGNORECASE)
        children = {}
        records_by_pid = {}
        matched = set()
        for record in records:
            records_by_pid[record["pid"]] = record
            children.setdefault(record["ppid"], []).append(record["pid"])
            if matcher.search(f'{record["comm"]} {record["args"]}'):
                matched.add(record["pid"])
        excluded = {os.getpid()}
        frontier = [os.getpid()]
        while frontier:
            pid = frontier.pop()
            for child in children.get(pid, []):
                if child not in excluded:
                    excluded.add(child)
                    frontier.append(child)

        def has_matched_ancestor(pid):
            seen = set()
            current = records_by_pid.get(pid, {}).get("ppid")
            while current and current not in seen:
                if current in matched and current not in excluded:
                    return True
                seen.add(current)
                parent = records_by_pid.get(current)
                if not parent:
                    break
                current = parent["ppid"]
            return False

        visible_roots = [
            pid
            for pid in matched
            if pid not in excluded and not has_matched_ancestor(pid)
        ]
        families = []
        for root_pid in visible_roots:
            seen = set()
            frontier = [(root_pid, 0)]
            members = []
            while frontier:
                pid, depth = frontier.pop()
                if pid in seen or pid in excluded:
                    continue
                seen.add(pid)
                record = records_by_pid.get(pid)
                if not record:
                    continue
                member = dict(record)
                member["is_root"] = pid == root_pid
                member["root_pid"] = root_pid
                member["depth"] = depth
                members.append(member)
                for child in children.get(pid, []):
                    frontier.append((child, depth + 1))
            if not members:
                continue
            members.sort(
                key=lambda record: (
                    0 if record["is_root"] else 1,
                    -record["pcpu"],
                    -record["pmem"],
                    record["pid"],
                )
            )
            root_record = records_by_pid[root_pid]
            families.append(
                {
                    "root_pid": root_pid,
                    "session_id": root_pid,
                    "user": root_record["user"],
                    "etime": root_record["etime"],
                    "etimes": root_record["etimes"],
                    "cpu": sum(record["pcpu"] for record in members),
                    "mem": sum(record["pmem"] for record in members),
                    "count": len(members),
                    "command": root_record["args"],
                    "members": members,
                }
            )
        families.sort(
            key=lambda family: (-family["cpu"], -family["mem"], -family["count"], family["root_pid"])
        )
        visible = []
        for family in families:
            visible.extend(family["members"])
        cpu = sum(record["pcpu"] for record in visible)
        mem = sum(record["pmem"] for record in visible)
        return {
            "roots": len(families),
            "helpers": max(0, len(visible) - len(families)),
            "tracked": len(visible),
            "cpu": cpu,
            "mem": mem,
            "families": families,
            "processes": visible,
        }

    def top_processes(self):
        records = self.read_processes()
        return records[:5]

    def parse_todo_line(self, raw, index):
        parts = raw.split("|", 5)
        if len(parts) >= 6:
            state, stamp, priority, pinned, today, text = parts[:6]
        elif len(parts) >= 3:
            state, stamp, text = parts[:3]
            priority, pinned, today = "normal", "0", "0"
        else:
            return None
        if priority not in TODO_PRIORITIES:
            priority = "normal"
        return {
            "index": index,
            "done": state == "done",
            "created_at": stamp,
            "priority": priority,
            "pinned": pinned == "1",
            "today": today == "1",
            "text": text,
        }

    def format_todo_line(self, todo):
        state = "done" if todo["done"] else "open"
        pinned = "1" if todo.get("pinned") else "0"
        today = "1" if todo.get("today") else "0"
        priority = todo.get("priority", "normal")
        return "|".join(
            [
                state,
                todo.get("created_at", ""),
                priority,
                pinned,
                today,
                todo.get("text", ""),
            ]
        )

    def read_todo_records(self):
        try:
            lines = self.todo_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        items = []
        for idx, raw in enumerate(lines, start=1):
            parsed = self.parse_todo_line(raw, idx)
            if parsed:
                items.append(parsed)
        return items

    def write_todo_records(self, todos):
        lines = [self.format_todo_line(todo) for todo in todos]
        self.todo_file.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    def read_jotpad(self, limit=4):
        try:
            lines = self.jotpad_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        return lines[-limit:]

    def read_todos(self, limit=None):
        items = self.read_todo_records()
        if limit is None:
            return items
        return items[-limit:]

    def add_jotpad(self, note):
        note = note.replace("\r", " ").replace("|", "/").strip()
        if not note:
            self.set_status("Jotpad unchanged.")
            return
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with self.jotpad_file.open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp} | {note}\n")
        self.set_status("Saved jotpad line.")

    def parse_todo_input(self, note):
        note = note.replace("\r", " ").replace("|", "/").strip()
        if not note:
            return None
        priority = "normal"
        today = False
        while True:
            lowered = note.lower()
            if note.startswith("!! "):
                priority = "urgent"
                note = note[3:].strip()
                continue
            if note.startswith("! "):
                priority = "high"
                note = note[2:].strip()
                continue
            if lowered.startswith("later "):
                priority = "low"
                note = note[6:].strip()
                continue
            if lowered.startswith("today "):
                today = True
                note = note[6:].strip()
                continue
            if lowered.startswith("today:"):
                today = True
                note = note[6:].strip()
                continue
            break
        if not note:
            return None
        return {"priority": priority, "today": today, "text": note}

    def add_todo(self, note):
        parsed = self.parse_todo_input(note)
        if not parsed:
            self.set_status("Todo unchanged.")
            return
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with self.todo_file.open("a", encoding="utf-8") as handle:
            handle.write(
                self.format_todo_line(
                    {
                        "done": False,
                        "created_at": stamp,
                        "priority": parsed["priority"],
                        "pinned": False,
                        "today": parsed["today"],
                        "text": parsed["text"],
                    }
                )
                + "\n"
            )
        summary = parsed["text"]
        if parsed["priority"] != "normal":
            summary = f"{parsed['priority']} {summary}"
        if parsed["today"]:
            summary = f"today {summary}"
        self.set_status(f"Added todo: {trim(summary, 40)}")

    def toggle_todo(self, index):
        todos = self.read_todo_records()
        if not todos:
            self.set_status("No todo file available.")
            return
        if index < 1 or index > len(todos):
            self.set_status(f"Todo {index} does not exist.")
            return
        todos[index - 1]["done"] = not todos[index - 1]["done"]
        self.write_todo_records(todos)
        self.set_status(f"Toggled todo {index}.")

    def delete_todo(self, index):
        todos = self.read_todo_records()
        if not todos:
            self.set_status("No todo file available.")
            return
        if index < 1 or index > len(todos):
            self.set_status(f"Todo {index} does not exist.")
            return
        deleted_text = todos[index - 1]["text"]
        del todos[index - 1]
        self.write_todo_records(todos)
        self.set_status(f"Deleted todo {index}: {trim(deleted_text, 40)}")

    def toggle_todo_pin(self, index):
        todos = self.read_todo_records()
        if not todos or index < 1 or index > len(todos):
            self.set_status(f"Todo {index} does not exist.")
            return
        todos[index - 1]["pinned"] = not todos[index - 1]["pinned"]
        self.write_todo_records(todos)
        state = "Pinned" if todos[index - 1]["pinned"] else "Unpinned"
        self.set_status(f"{state} todo {index}.")

    def toggle_todo_today(self, index):
        todos = self.read_todo_records()
        if not todos or index < 1 or index > len(todos):
            self.set_status(f"Todo {index} does not exist.")
            return
        todos[index - 1]["today"] = not todos[index - 1]["today"]
        self.write_todo_records(todos)
        state = "Marked today" if todos[index - 1]["today"] else "Cleared today"
        self.set_status(f"{state} for todo {index}.")

    def cycle_todo_priority(self, index):
        todos = self.read_todo_records()
        if not todos or index < 1 or index > len(todos):
            self.set_status(f"Todo {index} does not exist.")
            return
        current = todos[index - 1].get("priority", "normal")
        next_idx = (TODO_PRIORITIES.index(current) + 1) % len(TODO_PRIORITIES)
        todos[index - 1]["priority"] = TODO_PRIORITIES[next_idx]
        self.write_todo_records(todos)
        self.set_status(f"Todo {index} priority: {todos[index - 1]['priority']}.")

    def read_git_scratch(self, limit=3):
        try:
            lines = self.git_scratch_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        return lines[-limit:]

    def add_git_scratch(self, note):
        note = note.replace("\r", " ").replace("|", "/").strip()
        if not note:
            self.set_status("Git scratch unchanged.")
            return
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with self.git_scratch_file.open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp} | {note}\n")
        self.set_status("Saved Git scratch line.")

    def context(self):
        now = time.time()
        if now - self.last_context_refresh < 15 and self.context_cache["agents"]:
            return self.context_cache
        agents = []
        for pattern in ("AGENTS.md", "Agents.md", "agents.md"):
            for base in (self.app_root, self.app_root.parent):
                if not base.exists():
                    continue
                for path in base.rglob(pattern):
                    if len(agents) >= 4:
                        break
                    if path.is_file():
                        agents.append(str(path))
                if len(agents) >= 4:
                    break
            if len(agents) >= 4:
                break
        skills = []
        skill_roots = [self.app_root / ".codex", Path.home() / ".codex" / "skills"]
        for root in skill_roots:
            if not root.exists():
                continue
            for path in root.rglob("SKILL.md"):
                if len(skills) >= 6:
                    break
                skills.append(path.parent.name)
            if len(skills) >= 6:
                break
        self.context_cache = {"agents": agents[:4], "skills": skills[:6]}
        self.last_context_refresh = now
        return self.context_cache

    def git_status(self):
        inside = self.command_output(
            ["git", "-C", str(self.app_root), "rev-parse", "--is-inside-work-tree"]
        )
        if inside != "true":
            return {
                "available": False,
                "branch": "not a git repo",
                "headline": "Git unavailable here.",
                "latest_commit": "",
                "upstream": "",
                "ahead": 0,
                "behind": 0,
                "counts": {"staged": 0, "changed": 0, "untracked": 0, "conflicts": 0},
                "types": [],
                "files": [],
            }

        output = self.command_output(
            ["git", "-C", str(self.app_root), "status", "--short", "--branch"]
        )
        lines = output.splitlines() if output else []
        branch = "unknown"
        headline = ""
        upstream = ""
        ahead = 0
        behind = 0
        files = []
        counts = {"staged": 0, "changed": 0, "untracked": 0, "conflicts": 0}
        by_type = Counter()

        if lines and lines[0].startswith("## "):
            branch_line = lines[0][3:]
            headline = branch_line
            if branch_line.startswith("No commits yet on "):
                branch = branch_line.split("No commits yet on ", 1)[1]
            else:
                branch = branch_line
            if "..." in branch_line:
                branch = branch_line.split("...", 1)[0]
                upstream = branch_line.split("...", 1)[1].split(" [", 1)[0]
            if "[" in branch_line and "]" in branch_line:
                status_bits = branch_line.split("[", 1)[1].rstrip("]")
                for piece in status_bits.split(","):
                    piece = piece.strip()
                    if piece.startswith("ahead "):
                        try:
                            ahead = int(piece.split()[1])
                        except (IndexError, ValueError):
                            ahead = 0
                    elif piece.startswith("behind "):
                        try:
                            behind = int(piece.split()[1])
                        except (IndexError, ValueError):
                            behind = 0
            lines = lines[1:]

        for raw in lines:
            if len(raw) < 3:
                continue
            status = raw[:2]
            path = raw[3:]
            if status == "??":
                counts["untracked"] += 1
            else:
                x = status[0]
                y = status[1]
                if "U" in status:
                    counts["conflicts"] += 1
                if x not in (" ", "?"):
                    counts["staged"] += 1
                if y not in (" ", "?"):
                    counts["changed"] += 1
            files.append({"status": status, "path": path})
            ext = Path(path).suffix.lower() or "[noext]"
            if path.endswith("/"):
                ext = "[dir]"
            by_type[ext] += 1

        latest_commit = self.command_output(
            ["git", "-C", str(self.app_root), "log", "-1", "--pretty=%h %s"]
        )
        if not latest_commit:
            latest_commit = "No commits yet."

        return {
            "available": True,
            "branch": branch,
            "headline": headline or branch,
            "upstream": upstream,
            "ahead": ahead,
            "behind": behind,
            "latest_commit": latest_commit,
            "counts": counts,
            "types": by_type.most_common(4),
            "files": files,
        }

    def activity_score(self, codex, git, net):
        dirty = sum(git["counts"].values())
        net_total = net["rx_rate"] + net["tx_rate"]
        if codex["roots"] == 0:
            return "UNSEEN"
        if codex["cpu"] >= 35.0 or codex["helpers"] >= 4:
            return "BURST"
        if codex["cpu"] >= 8.0 or codex["helpers"] >= 1:
            return "THINK"
        if net_total >= 1_000_000:
            return "I/O"
        if dirty:
            return "DIRTY"
        return "IDLE"

    def alert_badges(self, cpu, mem, swap, disk, git):
        badges = []
        if cpu >= 90.0:
            badges.append("CPU")
        if mem["percent"] >= 90.0:
            badges.append("RAM")
        if swap["used"] and swap["percent"] >= 10.0:
            badges.append("SWAP")
        if disk["percent"] >= 90.0:
            badges.append("DSK")
        if git["counts"]["conflicts"]:
            badges.append("CONFLICT")
        elif git["counts"]["changed"] or git["counts"]["staged"] or git["counts"]["untracked"]:
            badges.append("DIRTY")
        return badges[:4]

    def emit_snapshot_events(self, codex, git, todos, activity, alerts):
        state = self.codex_state(codex)
        dirty = sum(git["counts"].values())
        open_todos = sum(1 for todo in todos if not todo["done"])
        signals = {
            "roots": codex["roots"],
            "helpers": codex["helpers"],
            "state": state,
            "dirty": dirty,
            "open_todos": open_todos,
            "alerts": tuple(alerts),
            "activity": activity,
        }
        if self.last_signals is None:
            self.last_signals = signals
            return
        previous = self.last_signals
        if signals["roots"] != previous["roots"]:
            self.note_event(f"Codex roots {previous['roots']} -> {signals['roots']}")
        if signals["helpers"] != previous["helpers"]:
            self.note_event(f"Helpers {previous['helpers']} -> {signals['helpers']}")
        if signals["state"] != previous["state"]:
            self.note_event(f"State {previous['state']} -> {signals['state']}")
        if signals["dirty"] != previous["dirty"]:
            self.note_event(f"Git items {previous['dirty']} -> {signals['dirty']}")
        if signals["open_todos"] != previous["open_todos"]:
            self.note_event(f"Open todos {previous['open_todos']} -> {signals['open_todos']}")
        if signals["alerts"] != previous["alerts"] and signals["alerts"]:
            self.note_event("Alerts: " + ", ".join(signals["alerts"]))
        if signals["activity"] != previous["activity"]:
            self.note_event(f"Activity {previous['activity']} -> {signals['activity']}")
        self.last_signals = signals

    def codex_state(self, codex):
        if codex["roots"] == 0:
            return "UNSEEN"
        if codex["cpu"] >= 5.0:
            return "THINKING"
        if codex["tracked"] > codex["roots"]:
            return "WORKING"
        return "LISTENING"

    def snapshot(self):
        cpu = self.read_cpu()
        mem = self.read_memory()
        swap = self.read_swap()
        load = self.read_load()
        uptime = self.read_uptime()
        disk = self.read_disk()
        net = self.read_net()
        gpu = self.read_gpu()
        codex = self.codex_activity()
        top = self.top_processes()
        git = self.git_status()
        notes = self.read_jotpad(limit=4)
        todos = self.read_todos(limit=None)
        git_scratch = self.read_git_scratch(limit=3)
        context = self.context()
        activity = self.activity_score(codex, git, net)
        alerts = self.alert_badges(cpu, mem, swap, disk, git)
        self.cpu_history.append(cpu)
        self.mem_history.append(mem["percent"])
        self.swap_history.append(swap["percent"])
        self.disk_history.append(disk["percent"])
        self.codex_history.append(codex["cpu"])
        self.net_rx_history.append(net["rx_rate"])
        self.net_tx_history.append(net["tx_rate"])
        self.activity_history.append(ACTIVITY_LEVELS.get(activity, 0))
        self.emit_snapshot_events(codex, git, todos, activity, alerts)
        self.tick += 1
        return {
            "cpu": cpu,
            "mem": mem,
            "swap": swap,
            "load": load,
            "uptime": uptime,
            "disk": disk,
            "net": net,
            "gpu": gpu,
            "codex": codex,
            "top": top,
            "git": git,
            "git_scratch": git_scratch,
            "notes": notes,
            "todos": todos,
            "context": context,
            "activity": activity,
            "alerts": alerts,
            "event": self.latest_event,
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    def snapshot_text(self):
        snap = self.snapshot()
        codex = snap["codex"]
        git = snap["git"]
        git_counts = git["counts"]
        lines = [
            f"{APP_NAME} {APP_VERSION} | {APP_AUTHOR} | {snap['time']}",
            f"CPU {snap['cpu']:.1f}% | MEM {snap['mem']['percent']:.1f}% | DISK {snap['disk']['percent']:.1f}%",
            (
                f"LOAD {snap['load'][0]:.2f} {snap['load'][1]:.2f} {snap['load'][2]:.2f} | "
                f"NET {snap['net']['iface']} down {human_rate(snap['net']['rx_rate'])} up {human_rate(snap['net']['tx_rate'])}"
            ),
            (
                f"GIT {self.app_root.name}@{git['headline']} | +{git_counts['staged']} ~{git_counts['changed']} "
                f"?{git_counts['untracked']} !{git_counts['conflicts']} a{git['ahead']} b{git['behind']}"
            ),
            f"ACTIVITY {snap['activity']} | ALERTS {','.join(snap['alerts']) or 'OK'}",
            (
                f"CODEX {self.codex_state(codex)} | roots {codex['roots']} helpers {codex['helpers']} tracked {codex['tracked']} "
                f"cpu {codex['cpu']:.1f}% mem {codex['mem']:.1f}%"
            ),
        ]
        for process in codex["processes"][:4]:
            lines.append(
                f"  {process['pid']:>5} {process['user']:<10} {process['pcpu']:>5.1f}% "
                f"{process['pmem']:>5.1f}% {trim(process['args'], 50)}"
            )
        return "\n".join(lines)


class CursesDashboard:
    def __init__(self, model):
        self.model = model
        self.colors = {}
        self.pad_mode = "work"
        self.focus_mode = "overview"
        self.active_panel = "pad"
        self.todo_scroll = 0
        self.todo_view_mode = "open"
        self.git_scroll = 0
        self.codex_scroll = 0
        self.codex_view_mode = "sessions"
        self.codex_filter_mode = "all"
        self.codex_selected_root = None
        self.codex_focus_root = None

    def is_start_state(self):
        return (
            self.pad_mode == "work"
            and self.focus_mode == "overview"
            and self.active_panel == "pad"
            and self.todo_scroll == 0
            and self.todo_view_mode == "open"
            and self.git_scroll == 0
            and self.codex_scroll == 0
            and self.codex_view_mode == "sessions"
            and self.codex_filter_mode == "all"
            and self.codex_focus_root is None
        )

    def reset_to_start(self):
        self.pad_mode = "work"
        self.focus_mode = "overview"
        self.active_panel = "pad"
        self.todo_scroll = 0
        self.todo_view_mode = "open"
        self.git_scroll = 0
        self.codex_scroll = 0
        self.codex_view_mode = "sessions"
        self.codex_filter_mode = "all"
        self.codex_focus_root = None
        self.model.set_status("Back at start.", duration=2.5)

    def try_curs_set(self, value):
        try:
            curses.curs_set(value)
        except curses.error:
            pass

    def filtered_todos(self, todos):
        if self.todo_view_mode == "open":
            return [todo for todo in todos if not todo["done"]]
        if self.todo_view_mode == "done":
            return [todo for todo in todos if todo["done"]]
        if self.todo_view_mode == "today":
            return [todo for todo in todos if todo.get("today")]
        if self.todo_view_mode == "pinned":
            return [todo for todo in todos if todo.get("pinned")]
        return list(todos)

    def cycle_todo_view_mode(self):
        modes = ("open", "all", "done", "today", "pinned")
        current_idx = modes.index(self.todo_view_mode)
        self.todo_view_mode = modes[(current_idx + 1) % len(modes)]
        self.todo_scroll = 0
        if self.todo_view_mode == "open":
            self.model.set_status("Todo view: open only.")
        elif self.todo_view_mode == "all":
            self.model.set_status("Todo view: all todos.")
        elif self.todo_view_mode == "today":
            self.model.set_status("Todo view: today.")
        elif self.todo_view_mode == "pinned":
            self.model.set_status("Todo view: pinned.")
        else:
            self.model.set_status("Todo view: completed only.")

    def clamp_todo_scroll(self, todo_count, visible_rows):
        max_scroll = max(0, todo_count - max(1, visible_rows))
        self.todo_scroll = clamp(self.todo_scroll, 0, max_scroll)

    def clamp_git_scroll(self, file_count, visible_rows):
        max_scroll = max(0, file_count - max(1, visible_rows))
        self.git_scroll = clamp(self.git_scroll, 0, max_scroll)

    def clamp_codex_scroll(self, item_count, visible_rows):
        max_scroll = max(0, item_count - max(1, visible_rows))
        self.codex_scroll = clamp(self.codex_scroll, 0, max_scroll)

    def toggle_pad_mode(self):
        if self.pad_mode == "work":
            self.pad_mode = "git"
            self.model.set_status("Gitpad expanded.")
        else:
            self.pad_mode = "work"
            self.model.set_status("Workpad expanded.")
        self.active_panel = "pad"

    def toggle_active_panel(self):
        self.active_panel = "codex" if self.active_panel == "pad" else "pad"
        self.model.set_status(f"Active panel: {self.active_panel}.", duration=2.5)

    def set_focus_mode(self, mode):
        self.focus_mode = mode
        if mode == "git":
            self.pad_mode = "git"
        elif mode == "work":
            self.pad_mode = "work"
        self.active_panel = "codex" if mode == "codex" else "pad"
        self.model.set_status(f"Focus: {mode}.", duration=2.5)

    def toggle_user_scope(self):
        self.model.user_scope = "all" if self.model.user_scope == "current" else "current"
        self.codex_selected_root = None
        self.codex_focus_root = None
        self.codex_scroll = 0
        self.model.set_status(f"User scope: {self.model.user_scope}.")

    def cycle_codex_view_mode(self):
        modes = ("sessions", "processes")
        idx = modes.index(self.codex_view_mode)
        self.codex_view_mode = modes[(idx + 1) % len(modes)]
        self.codex_scroll = 0
        if self.codex_view_mode != "sessions":
            self.codex_focus_root = None
        self.model.set_status(f"Codex view: {self.codex_view_mode}.", duration=2.5)

    def cycle_codex_filter_mode(self):
        modes = ("all", "active", "roots", "helpers")
        idx = modes.index(self.codex_filter_mode)
        self.codex_filter_mode = modes[(idx + 1) % len(modes)]
        self.codex_scroll = 0
        self.model.set_status(f"Codex filter: {self.codex_filter_mode}.", duration=2.5)

    def sync_selected_session(self, codex):
        sessions = codex.get("families", [])
        if not sessions:
            self.codex_selected_root = None
            self.codex_focus_root = None
            return
        session_ids = [session["root_pid"] for session in sessions]
        if self.codex_selected_root not in session_ids:
            self.codex_selected_root = session_ids[0]
        if self.codex_focus_root not in session_ids:
            self.codex_focus_root = None

    def move_codex_selection(self, codex, delta):
        sessions = codex.get("families", [])
        if not sessions:
            self.codex_selected_root = None
            return
        self.sync_selected_session(codex)
        session_ids = [session["root_pid"] for session in sessions]
        current_idx = session_ids.index(self.codex_selected_root)
        next_idx = clamp(current_idx + delta, 0, len(session_ids) - 1)
        self.codex_selected_root = session_ids[next_idx]
        self.model.set_status(f"Selected session {self.codex_selected_root}.", duration=2.0)

    def toggle_codex_focus(self, codex):
        self.sync_selected_session(codex)
        if not self.codex_selected_root:
            self.model.set_status("No Codex session to focus.")
            return
        if self.codex_focus_root == self.codex_selected_root:
            self.codex_focus_root = None
            self.model.set_status("Codex session focus cleared.", duration=2.5)
        else:
            self.codex_focus_root = self.codex_selected_root
            self.codex_view_mode = "sessions"
            self.codex_scroll = 0
            self.model.set_status(f"Focused session {self.codex_focus_root}.", duration=2.5)

    def codex_items(self, codex):
        self.sync_selected_session(codex)
        if self.codex_view_mode == "sessions" and self.codex_focus_root:
            for session in codex.get("families", []):
                if session["root_pid"] == self.codex_focus_root:
                    return ("members", session["members"])
            self.codex_focus_root = None
        if self.codex_view_mode == "sessions":
            sessions = codex.get("families", [])
            if self.codex_filter_mode == "active":
                sessions = [session for session in sessions if session["cpu"] >= 0.1 or session["count"] > 1]
            return ("sessions", sessions)
        processes = list(codex.get("processes", []))
        if self.codex_filter_mode == "roots":
            processes = [process for process in processes if process.get("is_root")]
        elif self.codex_filter_mode == "helpers":
            processes = [process for process in processes if not process.get("is_root")]
        elif self.codex_filter_mode == "active":
            processes = [process for process in processes if process["pcpu"] >= 0.1]
        return ("processes", processes)

    def priority_marker(self, todo):
        priority = todo.get("priority", "normal")
        if priority == "urgent":
            return "!!"
        if priority == "high":
            return "!"
        if priority == "low":
            return "~"
        return "-"

    def todo_line(self, todo):
        marker = "[x]" if todo["done"] else "[ ]"
        flags = []
        if todo.get("pinned"):
            flags.append("^")
        if todo.get("today"):
            flags.append("T")
        priority = self.priority_marker(todo)
        if priority != "-":
            flags.append(priority)
        flag_text = ""
        if flags:
            flag_text = "[" + ",".join(flags) + "] "
        return f"{todo['index']}. {marker} {flag_text}{todo['text']}"

    def init_colors(self):
        if not curses.has_colors():
            return
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_GREEN, -1)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)
        curses.init_pair(4, curses.COLOR_RED, -1)
        curses.init_pair(5, curses.COLOR_WHITE, -1)
        self.colors = {
            "title": curses.color_pair(1) | curses.A_BOLD,
            "good": curses.color_pair(2) | curses.A_BOLD,
            "warn": curses.color_pair(3) | curses.A_BOLD,
            "bad": curses.color_pair(4) | curses.A_BOLD,
            "muted": curses.color_pair(5),
        }

    def attr_for_percent(self, percent):
        if percent >= 85:
            return self.colors.get("bad", curses.A_BOLD)
        if percent >= 60:
            return self.colors.get("warn", curses.A_BOLD)
        return self.colors.get("good", curses.A_BOLD)

    def safe_add(self, window, y, x, text, attr=0):
        height, width = window.getmaxyx()
        if y < 0 or y >= height or x >= width:
            return
        try:
            window.addnstr(y, x, text, max(0, width - x - 1), attr)
        except curses.error:
            pass

    def box(self, parent, y, x, h, w, title):
        win = parent.derwin(h, w, y, x)
        win.erase()
        win.box()
        self.safe_add(win, 0, 2, f" {title} ", self.colors.get("title", curses.A_BOLD))
        return win

    def draw_metric_line(self, window, line, label_a, value_a, pct_a, label_b=None, value_b=None, pct_b=None):
        _, width = window.getmaxyx()
        bar_width = max(6, min(14, (width - 28) // 2))
        left = f"{label_a} [{bar(pct_a, bar_width)}] {value_a}"
        attr = self.attr_for_percent(pct_a)
        self.safe_add(window, line, 2, trim(left, width - 4), attr)
        if label_b is not None:
            right = f"{label_b} [{bar(pct_b, bar_width)}] {value_b}"
            x = min(width - len(right) - 2, 4 + len(left))
            x = max(x, width // 2)
            self.safe_add(window, line, x, trim(right, width - x - 2), self.attr_for_percent(pct_b))

    def draw_bandwidth_lines(self, window, rx_rate, tx_rate):
        height, width = window.getmaxyx()
        scale_max = max(
            1,
            max(self.model.net_rx_history, default=0),
            max(self.model.net_tx_history, default=0),
        )
        chart_width = max(8, width - 16)
        in_chart = history_sparkline(self.model.net_rx_history, chart_width, scale_max)
        out_chart = history_sparkline(self.model.net_tx_history, chart_width, scale_max)
        self.safe_add(window, 0, 0, trim(f"IN  {in_chart} {human_rate(rx_rate)}", width), self.colors.get("good", curses.A_BOLD))
        if height > 1:
            self.safe_add(window, 1, 0, trim(f"OUT {out_chart} {human_rate(tx_rate)}", width), self.colors.get("warn", curses.A_BOLD))

    def codex_visible_rows(self, box_height):
        return max(1, box_height - 3)

    def top_process_text(self, snap):
        codex_pids = {process["pid"] for process in snap["codex"]["processes"]}
        for process in snap["top"]:
            if process["pid"] not in codex_pids:
                return f"TOP {process['comm']} {process['pcpu']:.1f}%"
        if snap["top"]:
            process = snap["top"][0]
            return f"TOP {process['comm']} {process['pcpu']:.1f}%"
        return "TOP n/a"

    def alert_text(self, snap):
        return "OK" if not snap["alerts"] else "! " + " ".join(snap["alerts"])

    def machine_detail_text(self, snap, hidden_count):
        codex = snap["codex"]
        context = snap["context"]
        parts = [
            self.top_process_text(snap),
            f"ACT {snap['activity']}",
            f"CX R{codex['roots']} H{codex['helpers']}",
            f"CTX A{len(context['agents'])} S{len(context['skills'])}",
        ]
        if snap["gpu"]:
            parts.insert(0, f"SWAP {human_bytes(snap['swap']['used'])}/{human_bytes(snap['swap']['total'])}")
        if hidden_count:
            parts.append(f"+{hidden_count} hidden")
        return " | ".join(parts)

    def draw_system_box(self, window, snap, machine_detail):
        height, width = window.getmaxyx()
        mem = snap["mem"]
        disk = snap["disk"]
        gpu = snap["gpu"]
        net = snap["net"]
        load = snap["load"]
        inner_h = max(1, height - 2)
        inner_w = max(1, width - 2)
        chart_enabled = inner_w >= 84 and inner_h >= 4
        cpu_hist = sparkline(list(self.model.cpu_history)[-8:])
        mem_hist = sparkline(list(self.model.mem_history)[-8:])

        if chart_enabled:
            chart_w = min(30, max(22, inner_w // 3))
            left_w = max(24, inner_w - chart_w - 1)
            left_win = window.derwin(inner_h, left_w, 1, 1)
            chart_win = window.derwin(2, chart_w, 2, width - chart_w - 1)
            self.draw_metric_line(
                left_win,
                0,
                "CPU",
                f"{snap['cpu']:.1f}% {cpu_hist}",
                snap["cpu"],
                "MEM",
                f"{mem['percent']:.1f}% {mem_hist}",
                mem["percent"],
            )
            self.draw_metric_line(left_win, 1, "DSK", f"{disk['percent']:.1f}%", disk["percent"])
            self.safe_add(
                left_win,
                2,
                2,
                trim(
                    f"LOAD {load[0]:.2f} {load[1]:.2f} {load[2]:.2f}  IFACE {net['iface']}",
                    left_w - 3,
                ),
                self.colors.get("muted", 0),
            )
            if gpu:
                gpu_text = (
                    f"GPU {gpu['percent']:.1f}% {human_bytes(gpu['used'])}/{human_bytes(gpu['total'])}  "
                    f"UP {human_duration(snap['uptime'])}"
                )
            else:
                gpu_text = (
                    f"GPU n/a  UPTIME {human_duration(snap['uptime'])}  "
                    f"SWAP {human_bytes(snap['swap']['used'])}/{human_bytes(snap['swap']['total'])}"
                )
            self.safe_add(left_win, 3, 2, trim(gpu_text, left_w - 3), self.colors.get("muted", 0))
            if inner_h >= 5:
                detail = f"{self.alert_text(snap)} | {machine_detail}"
                self.safe_add(left_win, 4, 2, trim(detail, left_w - 3), self.colors.get("muted", 0))
            self.draw_bandwidth_lines(chart_win, net["rx_rate"], net["tx_rate"])
            return

        self.draw_metric_line(
            window,
            1,
            "CPU",
            f"{snap['cpu']:.1f}% {cpu_hist}",
            snap["cpu"],
            "MEM",
            f"{mem['percent']:.1f}% {mem_hist}",
            mem["percent"],
        )
        self.draw_metric_line(window, 2, "DSK", f"{disk['percent']:.1f}%", disk["percent"])
        self.safe_add(
            window,
            3,
            2,
            trim(
                f"LOAD {load[0]:.2f} {load[1]:.2f} {load[2]:.2f}  NET {net['iface']} down {human_rate(net['rx_rate'])} up {human_rate(net['tx_rate'])}",
                width - 4,
            ),
            self.colors.get("muted", 0),
        )
        if gpu:
            gpu_text = (
                f"GPU {gpu['percent']:.1f}% {human_bytes(gpu['used'])}/{human_bytes(gpu['total'])}  "
                f"UP {human_duration(snap['uptime'])}"
            )
        else:
            gpu_text = (
                f"GPU n/a  UPTIME {human_duration(snap['uptime'])}  "
                f"SWAP {human_bytes(snap['swap']['used'])}/{human_bytes(snap['swap']['total'])}"
            )
        self.safe_add(window, 4, 2, trim(gpu_text, width - 4), self.colors.get("muted", 0))
        if height >= 7:
            detail = f"{self.alert_text(snap)} | {machine_detail}"
            self.safe_add(window, 5, 2, trim(detail, width - 4), self.colors.get("muted", 0))
        else:
            detail = f"{self.alert_text(snap)} | {machine_detail}"
            self.safe_add(window, 4, max(2, width // 2), trim(detail, width // 2 - 2), self.colors.get("muted", 0))

    def draw_codex_box(self, window, snap):
        codex = snap["codex"]
        height, width = window.getmaxyx()
        state = self.model.codex_state(codex)
        pulse = (
            f"ACT {snap['activity']}  CPU [{bar(codex['cpu'], max(6, min(12, width // 8)))}] "
            f"{codex['cpu']:.1f}% {sparkline(self.model.activity_history)}"
        )
        summary = (
            f"STATE {state}  roots {codex['roots']}  helpers {codex['helpers']}  "
            f"tracked {codex['tracked']}  scope {self.model.user_scope}  |  {pulse}"
        )
        self.safe_add(
            window,
            1,
            2,
            trim(summary, width - 4),
            self.attr_for_percent(codex["cpu"]),
        )
        kind, items = self.codex_items(codex)
        content_rows = self.codex_visible_rows(height)
        self.clamp_codex_scroll(len(items), content_rows)
        if not items:
            self.safe_add(window, 2, 2, "No Codex-like processes matched.", self.colors.get("muted", 0))
            return
        start = self.codex_scroll
        end = min(len(items), start + content_rows)
        if len(items) > content_rows:
            range_text = f"{kind} {start + 1}-{end}/{len(items)}"
            self.safe_add(window, 1, max(2, width - len(range_text) - 2), trim(range_text, width - 4), self.colors.get("muted", 0))
        for idx, item in enumerate(items[start:end]):
            attr = 0
            if kind == "sessions":
                selected = item["root_pid"] == self.codex_selected_root
                marker = ">" if selected else " "
                focus = "*" if item["root_pid"] == self.codex_focus_root else " "
                line = (
                    f"{marker}{focus} {item['root_pid']:<5} {item['user']:<8.8} {item['cpu']:>4.1f} "
                    f"{item['count']:>2}p {item['etime']:<8} {item['command']}"
                )
                attr = self.colors.get("warn", curses.A_BOLD) if selected else 0
            elif kind == "members":
                marker = "R" if item.get("is_root") else "."
                line = (
                    f"{marker} {item['pid']:<5} {item['user']:<8.8} {item['pcpu']:>4.1f} "
                    f"{item['pmem']:>4.1f} {item['etime']:<8} {item['args']}"
                )
            else:
                marker = "R" if item.get("is_root") else "."
                line = (
                    f"{marker} {item['pid']:<5} {item['user']:<8.8} {item['pcpu']:>4.1f} "
                    f"{item['pmem']:>4.1f} {item['etime']:<8} {item['args']}"
                )
            self.safe_add(window, 2 + idx, 2, trim(line, width - 4), attr)

    def draw_git_strip(self, window, snap, line):
        git = snap["git"]
        width = window.getmaxyx()[1] - 4
        counts = git["counts"]
        summary = (
            f"Git {self.model.app_root.name}@{git['headline']} | +{counts['staged']} ~{counts['changed']} "
            f"?{counts['untracked']} !{counts['conflicts']} a{git['ahead']} b{git['behind']} | g expand"
        )
        self.safe_add(window, line, 2, trim(summary, width), self.colors.get("muted", 0))
        if line + 1 < window.getmaxyx()[0] - 1:
            latest = f"Latest: {git['latest_commit']}"
            self.safe_add(window, line + 1, 2, trim(latest, width), self.colors.get("muted", 0))

    def draw_work_box(self, window, snap):
        notes = snap["notes"]
        all_todos = snap["todos"]
        todos = self.filtered_todos(all_todos)
        width = window.getmaxyx()[1] - 4
        height = window.getmaxyx()[0]
        line = 1
        self.safe_add(
            window,
            line,
            2,
            trim("j note t todo x done d del p pin y today r prio c view g git", width),
            self.colors.get("muted", 0),
        )
        line += 1
        reserve_lines = 2 if height >= 8 else 1
        content_bottom = height - 1 - reserve_lines
        note_slots = 2 if height >= 8 else 1
        display_notes = notes[-note_slots:] if notes else ["No note yet."]
        for idx, note in enumerate(display_notes):
            prefix = "Note:" if idx == 0 else "     "
            self.safe_add(window, line, 2, trim(f"{prefix} {note}", width), 0)
            line += 1
            if line >= content_bottom:
                return
        if self.todo_view_mode == "open":
            view_label = f"Todos: open {len(todos)}/{len(all_todos)}"
        elif self.todo_view_mode == "done":
            view_label = f"Todos: done {len(todos)}/{len(all_todos)}"
        elif self.todo_view_mode == "today":
            view_label = f"Todos: today {len(todos)}/{len(all_todos)}"
        elif self.todo_view_mode == "pinned":
            view_label = f"Todos: pinned {len(todos)}/{len(all_todos)}"
        else:
            view_label = f"Todos: all {len(all_todos)}"
        self.safe_add(window, line, 2, trim(view_label, width), curses.A_BOLD)
        line += 1
        remaining = content_bottom - line
        if remaining <= 0:
            self.draw_git_strip(window, snap, max(1, content_bottom))
            return
        self.clamp_todo_scroll(len(todos), remaining)
        if not todos:
            if self.todo_view_mode == "done":
                empty_text = "No completed todos yet."
            elif self.todo_view_mode == "open":
                empty_text = "No open todos."
            elif self.todo_view_mode == "today":
                empty_text = "No today todos."
            elif self.todo_view_mode == "pinned":
                empty_text = "No pinned todos."
            else:
                empty_text = "No todos yet."
            self.safe_add(window, line, 2, empty_text, 0)
            self.draw_git_strip(window, snap, max(1, content_bottom))
            return
        start = self.todo_scroll
        end = min(len(todos), start + remaining)
        if len(todos) > remaining:
            range_text = f"showing {start + 1}-{end} of {len(todos)}"
            self.safe_add(window, line - 1, max(2, width - len(range_text)), trim(range_text, width), self.colors.get("muted", 0))
        for todo in todos[start:end]:
            text = self.todo_line(todo)
            self.safe_add(window, line, 2, trim(text, width), 0)
            line += 1
            if line >= content_bottom:
                break
        self.draw_git_strip(window, snap, max(1, content_bottom))

    def draw_git_box(self, window, snap):
        git = snap["git"]
        width = window.getmaxyx()[1] - 4
        height = window.getmaxyx()[0]
        line = 1
        self.safe_add(
            window,
            line,
            2,
            trim("g work  m scratch  arrows scroll  j/t/x/d/p/y/r still work", width),
            self.colors.get("muted", 0),
        )
        line += 1
        self.safe_add(
            window,
            line,
            2,
            trim(f"Repo: {self.model.app_root.name} | Branch: {git['headline']}", width),
            self.colors.get("title", curses.A_BOLD),
        )
        line += 1
        track_line = f"Upstream: {git['upstream'] or '-'}  Ahead {git['ahead']}  Behind {git['behind']}"
        self.safe_add(window, line, 2, trim(track_line, width), self.colors.get("muted", 0))
        line += 1
        counts = git["counts"]
        count_line = (
            f"Staged {counts['staged']}  Changed {counts['changed']}  "
            f"Untracked {counts['untracked']}  Conflicts {counts['conflicts']}"
        )
        self.safe_add(window, line, 2, trim(count_line, width), self.colors.get("muted", 0))
        line += 1
        if git["types"]:
            type_line = "Types: " + " ".join(f"{name}:{count}" for name, count in git["types"])
            self.safe_add(window, line, 2, trim(type_line, width), self.colors.get("muted", 0))
            line += 1
        self.safe_add(window, line, 2, trim(f"Latest: {git['latest_commit']}", width), 0)
        line += 1
        scratch = snap["git_scratch"]
        if scratch and line < height - 3:
            self.safe_add(window, line, 2, "Scratch:", curses.A_BOLD)
            line += 1
            for entry in scratch[-2:]:
                self.safe_add(window, line, 2, trim(entry, width), 0)
                line += 1
                if line >= height - 3:
                    break
        self.safe_add(window, line, 2, "Files:", curses.A_BOLD)
        line += 1
        remaining = height - line - 1
        if remaining <= 0:
            return
        if not git["available"]:
            self.safe_add(window, line, 2, "Git data unavailable.", 0)
            return
        files = git["files"]
        self.clamp_git_scroll(len(files), remaining)
        if not files:
            self.safe_add(window, line, 2, "Working tree clean.", 0)
            return
        start = self.git_scroll
        end = min(len(files), start + remaining)
        if len(files) > remaining:
            range_text = f"showing {start + 1}-{end} of {len(files)}"
            self.safe_add(window, line - 1, max(2, width - len(range_text)), trim(range_text, width), self.colors.get("muted", 0))
        for item in files[start:end]:
            row = f"{item['status']} {item['path']}"
            self.safe_add(window, line, 2, trim(row, width), 0)
            line += 1
            if line >= window.getmaxyx()[0] - 1:
                break

    def prompt(self, stdscr, label):
        rows, cols = stdscr.getmaxyx()
        prompt = trim(label, cols - 2)
        self.try_curs_set(1)
        stdscr.nodelay(False)
        stdscr.timeout(-1)
        stdscr.move(rows - 1, 0)
        stdscr.clrtoeol()
        self.safe_add(stdscr, rows - 1, 0, prompt, self.colors.get("title", curses.A_BOLD))
        curses.echo()
        try:
            raw = stdscr.getstr(rows - 1, min(cols - 1, len(prompt)), max(1, cols - len(prompt) - 1))
        except curses.error:
            raw = b""
        curses.noecho()
        self.try_curs_set(0)
        stdscr.nodelay(True)
        stdscr.timeout(int(self.model.refresh_interval * 1000))
        return raw.decode("utf-8", errors="ignore").strip()

    def layout_for_focus(self, rows):
        body_height = rows - 2
        if self.focus_mode == "machine":
            system_h, codex_h = 9, 5
        elif self.focus_mode == "codex":
            system_h, codex_h = 6, 10
        elif self.focus_mode in ("work", "git"):
            system_h, codex_h = 6, 5
        else:
            system_h = 7 if rows >= 24 else 6
            codex_h = 8 if rows >= 26 else 7 if rows >= 22 else 6
        pads_h = body_height - system_h - codex_h
        if pads_h < 5:
            codex_h = max(5, codex_h - (5 - pads_h))
            pads_h = body_height - system_h - codex_h
        if pads_h < 5:
            system_h = max(6, system_h - (5 - pads_h))
            pads_h = body_height - system_h - codex_h
        if pads_h < 5:
            pads_h = 5
            codex_h = max(5, body_height - system_h - pads_h)
        return system_h, codex_h, pads_h

    def draw(self, stdscr, snap):
        stdscr.erase()
        rows, cols = stdscr.getmaxyx()
        if rows < 18 or cols < 60:
            self.safe_add(stdscr, 0, 0, trim(f"{APP_NAME} needs at least 60x18. Current size: {cols}x{rows}", cols - 1), self.colors.get("bad", curses.A_BOLD))
            self.safe_add(stdscr, 2, 0, trim("Enlarge the terminal pane in VS Code and run it again.", cols - 1), 0)
            self.safe_add(stdscr, rows - 1, 0, trim("q quit", cols - 1), self.colors.get("muted", 0))
            stdscr.refresh()
            return

        spinner = "|/-\\"[self.model.tick % 4]
        alerts = self.alert_text(snap)
        header = (
            f"{APP_NAME} {APP_VERSION} | {APP_AUTHOR} | {snap['time']} | "
            f"{snap['activity']} | {alerts} | {spinner}"
        )
        self.safe_add(stdscr, 0, 0, trim(header, cols - 1), self.colors.get("title", curses.A_BOLD))

        body_top = 1
        system_h, codex_h, pads_h = self.layout_for_focus(rows)
        codex_kind, codex_items = self.codex_items(snap["codex"])
        hidden_count = max(0, len(codex_items) - self.codex_visible_rows(codex_h))
        machine_detail = self.machine_detail_text(snap, hidden_count)

        system_title = "1 Machine"
        codex_title = f"2 Codex{'*' if self.active_panel == 'codex' else ''} {self.codex_view_mode[:4]}/{self.codex_filter_mode[:3]}"
        if self.codex_focus_root:
            codex_title += f" {self.codex_focus_root}"
        system_win = self.box(stdscr, body_top, 0, system_h, cols, system_title)
        codex_win = self.box(stdscr, body_top + system_h, 0, codex_h, cols, codex_title)
        pads_top = body_top + system_h + codex_h
        if self.pad_mode == "work":
            pad_title = f"3 Workpad{'*' if self.active_panel == 'pad' else ''}"
        else:
            pad_title = f"4 Gitpad{'*' if self.active_panel == 'pad' else ''}"
        pad_win = self.box(stdscr, pads_top, 0, pads_h, cols, pad_title)

        self.draw_system_box(system_win, snap, machine_detail)
        self.draw_codex_box(codex_win, snap)
        if self.pad_mode == "work":
            self.draw_work_box(pad_win, snap)
        else:
            self.draw_git_box(pad_win, snap)

        footer = trim(self.model.current_footer(), cols - 1)
        self.safe_add(stdscr, rows - 1, 0, footer, self.colors.get("muted", 0))
        stdscr.refresh()

    def run(self, stdscr):
        self.try_curs_set(0)
        stdscr.keypad(True)
        stdscr.nodelay(True)
        stdscr.timeout(int(self.model.refresh_interval * 1000))
        self.init_colors()
        while True:
            snap = self.model.snapshot()
            self.draw(stdscr, snap)
            try:
                key = stdscr.getch()
            except KeyboardInterrupt:
                break
            if key in (-1,):
                continue
            if key in (ord("q"), ord("Q"), 27, curses.KEY_EXIT):
                if self.is_start_state():
                    break
                self.reset_to_start()
                continue
            if key == 9:
                self.toggle_active_panel()
                continue
            if key in (ord("1"),):
                self.set_focus_mode("machine")
                continue
            if key in (ord("2"),):
                self.set_focus_mode("codex")
                continue
            if key in (ord("3"),):
                self.set_focus_mode("work")
                continue
            if key in (ord("4"),):
                self.set_focus_mode("git")
                continue
            if key in (ord("["),):
                self.move_codex_selection(snap["codex"], -1)
                continue
            if key in (ord("]"),):
                self.move_codex_selection(snap["codex"], 1)
                continue
            if key in (10, 13, curses.KEY_ENTER):
                self.toggle_codex_focus(snap["codex"])
                continue
            if key == curses.KEY_UP:
                if self.active_panel == "codex":
                    self.codex_scroll -= 1
                elif self.pad_mode == "work":
                    self.todo_scroll -= 1
                else:
                    self.git_scroll -= 1
                continue
            if key == curses.KEY_DOWN:
                if self.active_panel == "codex":
                    self.codex_scroll += 1
                elif self.pad_mode == "work":
                    self.todo_scroll += 1
                else:
                    self.git_scroll += 1
                continue
            if key == curses.KEY_PPAGE:
                if self.active_panel == "codex":
                    self.codex_scroll -= 5
                elif self.pad_mode == "work":
                    self.todo_scroll -= 5
                else:
                    self.git_scroll -= 5
                continue
            if key == curses.KEY_NPAGE:
                if self.active_panel == "codex":
                    self.codex_scroll += 5
                elif self.pad_mode == "work":
                    self.todo_scroll += 5
                else:
                    self.git_scroll += 5
                continue
            if key in (ord("v"), ord("V")):
                self.cycle_codex_view_mode()
                continue
            if key in (ord("f"), ord("F")):
                self.cycle_codex_filter_mode()
                continue
            if key in (ord("u"), ord("U")):
                self.toggle_user_scope()
                continue
            if key in (ord("j"), ord("J")):
                note = self.prompt(stdscr, "Jotpad> ")
                self.model.add_jotpad(note)
            elif key in (ord("t"), ord("T")):
                todo = self.prompt(stdscr, "Todo> ")
                self.model.add_todo(todo)
                self.todo_view_mode = "open"
                self.todo_scroll = 10**9
            elif key in (ord("x"), ord("X")):
                target = self.prompt(stdscr, "Toggle todo number> ")
                if target.isdigit():
                    self.model.toggle_todo(int(target))
                else:
                    self.model.set_status("Toggle cancelled.")
            elif key in (ord("d"), ord("D")):
                target = self.prompt(stdscr, "Delete todo number> ")
                if not target.isdigit():
                    self.model.set_status("Delete cancelled.")
                    continue
                todo_number = int(target)
                confirm = self.prompt(stdscr, f"Delete todo {todo_number}? (y/N)> ")
                if confirm.strip().lower() not in ("y", "yes"):
                    self.model.set_status("Delete cancelled.")
                    continue
                self.model.delete_todo(todo_number)
            elif key in (ord("p"), ord("P")):
                target = self.prompt(stdscr, "Pin todo number> ")
                if target.isdigit():
                    self.model.toggle_todo_pin(int(target))
                else:
                    self.model.set_status("Pin cancelled.")
            elif key in (ord("y"), ord("Y")):
                target = self.prompt(stdscr, "Today todo number> ")
                if target.isdigit():
                    self.model.toggle_todo_today(int(target))
                else:
                    self.model.set_status("Today toggle cancelled.")
            elif key in (ord("r"), ord("R")):
                target = self.prompt(stdscr, "Priority todo number> ")
                if target.isdigit():
                    self.model.cycle_todo_priority(int(target))
                else:
                    self.model.set_status("Priority change cancelled.")
            elif key in (ord("c"), ord("C")):
                self.cycle_todo_view_mode()
            elif key in (ord("g"), ord("G")):
                self.toggle_pad_mode()
            elif key in (ord("m"), ord("M")):
                note = self.prompt(stdscr, "Git scratch> ")
                self.model.add_git_scratch(note)


def parse_args():
    parser = argparse.ArgumentParser(description="Visual Codex dashboard for Linux.")
    parser.add_argument("--once", action="store_true", help="Render one text snapshot and exit.")
    parser.add_argument("--refresh", type=float, default=float(os.environ.get("CODEX_HELPER_REFRESH", "1")))
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("CODEX_HELPER_STATE_DIR"),
        help="Directory for jotpad and todo state files.",
    )
    parser.add_argument(
        "--match",
        default=os.environ.get("CODEX_HELPER_MATCH", r"codex|openai|chatgpt"),
        help="Regex for Codex process matching.",
    )
    parser.add_argument(
        "--user-scope",
        choices=("current", "all"),
        default=os.environ.get("CODEX_HELPER_USER_SCOPE", "current"),
        help="Track only current user processes or all users.",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    app_root = Path(__file__).resolve().parent.parent
    state_dir = resolve_state_dir(app_root, args.state_dir)
    model = DashboardModel(
        app_root=app_root,
        state_dir=state_dir,
        refresh_interval=max(0.2, float(args.refresh)),
        match_expr=args.match,
        user_scope=args.user_scope,
    )
    if args.once:
        print(model.snapshot_text())
        return
    curses.wrapper(CursesDashboard(model).run)


if __name__ == "__main__":
    main()
