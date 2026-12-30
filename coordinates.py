"""Parse explicit coordinate formats first. Bare integral pairs default to X/Z."""

import re
from urllib.parse import unquote

NUM = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"


def numbers(s):
    if ";" in s or re.search(r"\d,\d+\s+[+-]?\d,\d+", s):
        s = re.sub(r"(?<=\d),(?=\d)", ".", s)
    return list(map(float, re.findall(NUM, s)))


def degrees(values, letter=""):
    if not 1 <= len(values) <= 3 or any(not 0 <= v < 60 for v in values[1:]):
        raise ValueError
    v = abs(values[0]) + sum(x / (60**i) for i, x in enumerate(values[1:], 1))
    return -v if letter in ("s", "w") or values[0] < 0 else v


def geographic(s):
    s = (
        s.lower()
        .replace("с.ш.", "n")
        .replace("ю.ш.", "s")
        .replace("в.д.", "e")
        .replace("з.д.", "w")
    )
    s = re.sub(r"([сю])\.?\s*ш\.?", r"\1", s)
    s = re.sub(r"([вз])\.?\s*д\.?", r"\1", s)
    s = re.sub(r"(latitude|lat|широта)\s*[:=]?", "n ", s)
    s = re.sub(r"(longitude|lon|lng|долгота)\s*[:=]?", "e ", s)
    s = s.translate(str.maketrans("сювз", "nsew"))
    s = re.sub(r"(?<=\d),(?=\d+\s*[°′'″nswe])", ".", s)
    s = re.sub(r"([nsew]\s*[+-]?\d+),(\d+)(?=\s|$|;)", r"\1.\2", s)
    letters = re.findall("[nsew]", s)
    if letters:
        if len(letters) != 2:
            raise ValueError
        parts = [numbers(v) for v in re.split("[nsew]", s) if re.search(r"\d", v)]
        if len(parts) != 2:
            raise ValueError
        pair = {
            ("lat" if key in "ns" else "lon"): degrees(vals, key)
            for key, vals in zip(letters, parts)
        }
        if len(pair) != 2:
            raise ValueError
        lat, lon = pair["lat"], pair["lon"]
    else:
        vals = numbers(s)
        if len(vals) not in (2, 4, 6):
            raise ValueError
        n = len(vals) // 2
        lat, lon = degrees(vals[:n]), degrees(vals[n:])
    if abs(lat) > 90 or abs(lon) > 180:
        raise ValueError
    return lat, lon


def parse(text, kind="auto", origin=(0, 0)):
    s = unquote(text).strip().lower().replace("−", "-").replace("–", "-")
    if not s or len(s) > 2048:
        raise ValueError
    match = re.search(
        r"(?:@|[?&](?:q|query|ll|pt)=|#map=\d+(?:\.\d+)?/)\s*("
        + NUM
        + r")\s*[,/]\s*("
        + NUM
        + ")",
        s,
    )
    if match:
        pair = match.groups()
        if "yandex" in s and ("ll=" in s or "pt=" in s):
            pair = pair[::-1]
        return "geo", geographic(" ".join(pair))
    match = re.search(r"(?:^|[/\\])r[.]([+-]?\d+)[.]([+-]?\d+)(?:\.mca)?$", s)
    if match:
        return "region", tuple(map(int, match.groups()))
    match = re.fullmatch(r"(?:r\s*\.\s*)?([+-]?\d+)\s*\.\s*([+-]?\d+)\s*(?:\.mca)?", s)
    if match and kind in ("auto", "region"):
        return "region", tuple(map(int, match.groups()))
    if s.endswith(".mca"):
        s = s[:-4]
        kind = "region"
    for name, prefix in [
        ("region", r"(?:region|регион|reg|r|р)"),
        ("chunk", r"(?:chunk|чанк|c)"),
        ("mc", r"(?:minecraft|mc|block|блок|/tp|/teleport)"),
        ("geo", r"(?:geo|гео|gps)"),
    ]:
        m = re.match(prefix + r"(?=[^a-zа-я]|$)[\s:=#]*", s)
        if m:
            kind = name
            s = s[m.end() :]
            break
    if kind == "auto":
        marker = re.search(
            r'°|[′″\'"]|lat|lon|lng|широта|долгота|(?<![a-zа-я])[nsewсювз](?![a-zа-я])',
            s,
        )
        vals = numbers(s)
        geo = (
            marker
            or (len(vals) in (4, 6) and (":" in s or ";" in s) and "x" not in s)
            or (
                len(vals) == 2
                and abs(vals[0]) <= 90
                and abs(vals[1]) <= 180
                and ("." in s or s.count(",") >= 2)
                and not re.search("[xz]", s)
            )
        )
        kind = "geo" if geo else "mc"
    if kind == "geo":
        return kind, geographic(s)
    if kind in ("chunk", "region"):
        s = re.sub(r"\.mca$", "", s)
        s = re.sub(r"(?<=\d)\.(?=[+-]?\d)", " ", s)
    if kind == "mc" and "x" in s and "z" in s:
        s = re.sub(r"(?<=\d),(?=\d)", ".", s)
    named = dict(re.findall(r"([xz])\s*[:=]?\s*(" + NUM + ")", s))
    if len(named) == 2:
        pair = tuple(float(named[k]) for k in "xz")
    elif "~" in s:
        vals = re.findall("~(?:" + NUM + ")?|" + NUM, s)
        if len(vals) not in (2, 3):
            raise ValueError
        pair = tuple(
            base + float(v[1:] or 0) if v.startswith("~") else float(v)
            for base, v in zip(origin, (vals[0], vals[-1]))
        )
    else:
        vals = numbers(re.sub(r"^(@\w+|\w*[a-z_]\w*)\s+(?=[+-]?\d)", "", s))
        if len(vals) not in ((2, 3) if kind == "mc" else (2,)):
            raise ValueError
        pair = vals[0], vals[-1]
    if kind != "mc" and any(v != int(v) for v in pair):
        raise ValueError
    return kind, pair
