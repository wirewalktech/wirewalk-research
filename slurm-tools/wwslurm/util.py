"""Small shared helpers: hostlists, time parsing, TRES strings."""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone

INFINITE = 10 * 365 * 86400  # how the planner treats "no limit"


def expand_hostlist(expr: str | None) -> list[str]:
    """Expand a Slurm hostlist such as ``gpu[01-03,07],login1``."""
    if not expr:
        return []
    out: list[str] = []
    for part in _split_top(expr):
        m = re.match(r"^(.*?)\[([^\]]+)\](.*)$", part)
        if not m:
            out.append(part)
            continue
        head, body, tail = m.groups()
        for piece in body.split(","):
            if "-" in piece:
                lo, hi = piece.split("-", 1)
                width = len(lo)
                for i in range(int(lo), int(hi) + 1):
                    out.extend(expand_hostlist(f"{head}{i:0{width}d}{tail}"))
            else:
                out.extend(expand_hostlist(f"{head}{piece}{tail}"))
    return out


def _split_top(expr: str) -> list[str]:
    parts, depth, cur = [], 0, ""
    for ch in expr:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        if ch == "," and depth == 0:
            if cur:
                parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        parts.append(cur)
    return parts


def compress_hostlist(names: list[str]) -> str:
    """Fold host names back into ``prefix[01-03,07]`` form."""
    groups: dict[tuple[str, int], list[int]] = {}
    plain: list[str] = []
    for n in sorted(set(names)):
        m = re.match(r"^(.*?)(\d+)$", n)
        if m:
            groups.setdefault((m.group(1), len(m.group(2))), []).append(int(m.group(2)))
        else:
            plain.append(n)
    out = list(plain)
    for (prefix, width), nums in sorted(groups.items()):
        nums.sort()
        if len(nums) == 1:
            out.append(f"{prefix}{nums[0]:0{width}d}")
            continue
        ranges, start, prev = [], nums[0], nums[0]
        for x in nums[1:] + [None]:
            if x is not None and x == prev + 1:
                prev = x
                continue
            ranges.append(f"{start:0{width}d}" if start == prev else f"{start:0{width}d}-{prev:0{width}d}")
            if x is not None:
                start = prev = x
        out.append(f"{prefix}[{','.join(ranges)}]")
    return ",".join(out)


def parse_tres(s: str | None) -> dict[str, float]:
    """``cpu=4,mem=8G,gres/gpu=2,gres/gpu:a100=2`` -> dict of numbers (mem in MB)."""
    out: dict[str, float] = {}
    for item in (s or "").split(","):
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        out[k.strip()] = _num(v.strip(), mem=(k.strip() == "mem"))
    return out


def _num(v: str, mem: bool = False) -> float:
    m = re.match(r"^([\d.]+)([KMGTP]?)", v)
    if not m:
        return 0.0
    n = float(m.group(1))
    unit = m.group(2)
    if unit:
        n *= {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 ** 2, "P": 1024 ** 3}[unit]
    elif mem:
        n = n  # bare number is already MB
    return n


def gpus_from_tres(s: str | None) -> int:
    t = parse_tres(s)
    return int(t.get("gres/gpu", 0))


def parse_gres_gpus(s: str | None) -> int:
    """``gpu:a100:4(S:0-1),gpu:2`` -> 6. Also accepts ``gres/gpu:4`` and ``gres/gpu=4``."""
    total = 0
    for item in re.split(r",(?![^(]*\))", s or ""):
        item = re.sub(r"\(.*?\)", "", item.strip())
        m = re.match(r"^(?:gres[/:])?gpu(?:[:=]([^:=]+))?(?:[:=](\d+))?$", item)
        if not m:
            continue
        a, b = m.group(1), m.group(2)
        if b is not None:
            total += int(b)
        elif a is not None and a.isdigit():
            total += int(a)
        else:
            total += 1
    return total


def parse_when(s: str | int | float | None, now: float | None = None) -> float:
    """Accept epoch seconds, ISO timestamps, ``now``, or offsets like ``+2h`` / ``-30m``."""
    now = time.time() if now is None else now
    if s is None or s == "now":
        return now
    if isinstance(s, (int, float)):
        return float(s)
    s = s.strip()
    m = re.match(r"^([+-])(\d+(?:\.\d+)?)([smhd])$", s)
    if m:
        delta = float(m.group(2)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(3)]
        return now + delta if m.group(1) == "+" else now - delta
    if re.match(r"^\d+(\.\d+)?$", s):
        return float(s)
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.timestamp()


def parse_duration(s: str | int | float) -> int:
    """Seconds from ``90`` (minutes, like sbatch), ``2h``, ``1-12:00:00``, ``HH:MM:SS``."""
    if isinstance(s, (int, float)):
        return int(s)
    s = s.strip()
    m = re.match(r"^(\d+(?:\.\d+)?)([smhd])$", s)
    if m:
        return int(float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)])
    days = 0
    if "-" in s:
        d, s = s.split("-", 1)
        days = int(d)
        parts = [int(x) for x in s.split(":")] + [0, 0]
        h, mi, sec = parts[0], parts[1], parts[2]
        return days * 86400 + h * 3600 + mi * 60 + sec
    parts = [int(x) for x in s.split(":")]
    if len(parts) == 1:
        return parts[0] * 60
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def fmt_time(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def fmt_dur(sec: float | None) -> str:
    if sec is None:
        return "-"
    sec = int(round(sec))
    sign = "-" if sec < 0 else ""
    sec = abs(sec)
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{sign}{d}d{h:02d}h{m:02d}m"
    if h:
        return f"{sign}{h}h{m:02d}m"
    if m:
        return f"{sign}{m}m{s:02d}s"
    return f"{sign}{s}s"


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
