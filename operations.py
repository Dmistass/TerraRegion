"""Anvil transactions. Preserve compressed records, timestamps and external chunks."""

import hashlib
import io
import json
import os
import shutil
import struct
import time
import uuid
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

import nbtlib

from dimensions import datarange
from render import terra_native
from world import MCA, inflate

KINDS = ("region", "entities", "poi")
ROOT = (
    Path(os.getenv("LOCALAPPDATA", Path.home() / ".cache")) / "TerraRegion" / "history"
)


def digest(path):
    if not path.exists():
        return None
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def root(d):
    return next(
        (
            p
            for p in (d, *d.parents)
            if (p / "level.dat").is_file() or (p / "session.lock").exists()
        ),
        d,
    )


@contextmanager
def locked(d):
    lock = root(d) / "session.lock"
    if not lock.exists():
        yield
        return
    with lock.open("r+b") as f:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise RuntimeError(f"Minecraft • session.lock • {lock}") from e
        yield


def filename(k):
    return f"r.{k[0]}.{k[1]}.mca"


def side(k, i):
    return f"c.{32 * k[0] + i % 32}.{32 * k[1] + i // 32}.mcc"


def records(path, external_dir=None):
    """slot -> (timestamp, record including length and codec, external bytes)"""
    if not path.exists():
        return {}
    k = tuple(map(int, MCA.fullmatch(path.name).groups()))
    result = {}
    with path.open("rb") as f:
        h = f.read(8192)
        if len(h) != 8192:
            raise ValueError(str(path))
        used = {0, 1}
        for i, (v,) in enumerate(struct.iter_unpack(">I", h[:4096])):
            if not v:
                continue
            off, n = v >> 8, v & 255
            if not n or any(j in used for j in range(off, off + n)):
                raise ValueError(f"{path} #{i}")
            used.update(range(off, off + n))
            f.seek(off * 4096)
            raw = f.read(n * 4096)
            length = int.from_bytes(raw[:4], "big")
            if not 1 <= length <= len(raw) - 4:
                raise ValueError(f"{path} #{i}")
            rec = raw[: 4 + length]
            external = None
            if rec[4] & 128:
                p = path.with_name(side(k, i))
                if external_dir and not p.exists():
                    p = external_dir / p.name
                if p.stat().st_size > 32 << 20:
                    raise ValueError(str(p))
                external = p.read_bytes()
            result[i] = (h[4096 + i * 4 : 4100 + i * 4], rec, external)
    return result


def decoded(record):
    _, r, ext = record
    return inflate(ext if ext is not None else r[5:], r[4] & 127)


def encode(entries):
    data = bytearray(8192)
    for i, (stamp, r, _) in sorted(entries.items()):
        size = (len(r) + 4095) // 4096
        if not (0 <= i < 1024 and 0 < size <= 255):
            raise ValueError(i)
        struct.pack_into(">I", data, i * 4, (len(data) // 4096 << 8) | size)
        data[4096 + i * 4 : 4100 + i * 4] = stamp
        data.extend(r)
        data.extend(bytes(-len(data) % 4096))
    return data


def group(d, k):
    return {name: records(d / name / filename(k)) for name in KINDS}


def compare(a, b, k):
    left, right = group(a, k), group(b, k)
    slots = set().union(*(set(x) for x in (*left.values(), *right.values())))
    changes = {}
    for i in slots:
        if i not in right["region"] and i in left["region"]:
            changes[i] = "add"
        elif i not in left["region"] and i in right["region"]:
            changes[i] = "remove"
        else:
            for name in KINDS:
                l, r = left[name].get(i), right[name].get(i)
                if (l is None) != (r is None) or (
                    l and l[1:] != r[1:] and decoded(l) != decoded(r)
                ):
                    changes[i] = "change"
                    break
    return changes


def paths(d, k):
    for kind in KINDS:
        p = d / kind / filename(k)
        if p.exists():
            yield p
            for i, (_, _, ext) in records(p).items():
                if ext is not None:
                    yield p.with_name(side(k, i))


def write_json(path, obj):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf8") as f:
        json.dump(obj, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def export(d, keys, dest, archive=False, progress=lambda *_: None):
    d = d.resolve()
    dest = dest.resolve()
    if dest.exists() or dest.is_relative_to(root(d)) or not keys:
        raise ValueError(str(dest))
    tmp = dest.with_name(".terra-" + uuid.uuid4().hex)
    manifest = {
        "dimension": str(d),
        "regions": sorted(keys),
        "files": {},
        "bounds": datarange(d / "region"),
        "DataVersion": version(d),
    }
    with locked(d), ExitStack() as stack:
        minimum = sum((d / "region" / filename(k)).stat().st_size for k in keys)
        if shutil.disk_usage(dest.parent).free < minimum:
            raise OSError("Недостаточно места / Not enough disk space")
        if archive:
            z = stack.enter_context(
                zipfile.ZipFile(tmp, "x", zipfile.ZIP_STORED, allowZip64=True)
            )
        else:
            tmp.mkdir()
        for j, k in enumerate(sorted(keys)):
            progress(j, len(keys))
            if not (d / "region" / filename(k)).is_file():
                raise FileNotFoundError(filename(k))
            for p in paths(d, k):
                rel = p.relative_to(d).as_posix()
                checksum = digest(p)
                if archive:
                    z.write(p, rel)
                else:
                    target = tmp / rel
                    target.parent.mkdir(exist_ok=True)
                    shutil.copy2(p, target)
                    if digest(target) != checksum:
                        raise OSError(rel)
                manifest["files"][rel] = checksum
        if archive:
            z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        else:
            write_json(tmp / "manifest.json", manifest)
    if archive:
        with zipfile.ZipFile(tmp) as z:
            for rel, checksum in manifest["files"].items():
                with z.open(rel) as f:
                    if hashlib.file_digest(f, "sha256").hexdigest() != checksum:
                        raise OSError(rel)
    if dest.exists():
        raise FileExistsError(dest)
    tmp.rename(dest)
    return manifest


def load(path):
    return json.loads(path.read_text(encoding="utf8"))


def safe(d, rel):
    path = d / rel
    if (
        path.resolve() != path
        or path.parent not in [d / k for k in KINDS]
        or path.suffix not in (".mca", ".mcc")
    ):
        raise ValueError(str(path))
    return path


class Transaction:
    def __init__(self, d, action):
        self.d = d.resolve()
        if any(unresolved(self.d)):
            raise RuntimeError(
                "Незавершённая операция • История / Unfinished transaction • History"
            )
        self.id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:12]
        self.store = self.d / ".terra-history" / self.id
        if not self.store.resolve().is_relative_to(self.d):
            raise ValueError(str(self.store))
        self.store.mkdir(parents=True)
        ROOT.mkdir(parents=True, exist_ok=True)
        self.log = ROOT / (self.id + ".json")
        self.meta = {
            "world": str(self.d),
            "action": action,
            "state": "preparing",
            "files": {},
        }
        write_json(self.log, self.meta)

    def stage(self, rel, data):
        path = safe(self.d, rel)
        before = digest(path)
        after = None
        if data is not None:
            tmp = self.store / "new" / rel
            tmp.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("xb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            after = hashlib.sha256(data).hexdigest()
            if digest(tmp) != after:
                raise OSError(rel)
        if before != after:
            self.meta["files"][rel] = [before, after]

    def commit(self):
        if not self.meta["files"]:
            raise ValueError("Нет изменений / No changes")
        self.meta["state"] = "applying"
        write_json(self.log, self.meta)
        try:
            for rel, (before, after) in self.meta["files"].items():
                p = safe(self.d, rel)
                if digest(p) != before:
                    raise OSError(str(p))
                old = self.store / "old" / rel
                if before:
                    old.parent.mkdir(parents=True, exist_ok=True)
                    p.rename(old)
                if after:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    (self.store / "new" / rel).rename(p)
            self.meta["state"] = "done"
            write_json(self.log, self.meta)
        except Exception:
            rollback(self.log, already_locked=True)
            raise
        return self.log


def rollback(log, already_locked=False):
    meta = load(log)
    if meta["state"] not in ("done", "applying", "undoing"):
        raise ValueError(meta["state"])
    d = Path(meta["world"]).resolve()
    store = d / ".terra-history" / log.stem
    if store.resolve() != store:
        raise ValueError(str(store))
    with ExitStack() as stack:
        if not already_locked:
            stack.enter_context(locked(d))
        todo = []
        for rel, (before, after) in meta["files"].items():
            p = safe(d, rel)
            old = store / "old" / rel
            now = digest(p)
            if meta["state"] == "applying" and before and not old.exists():
                continue
            if now == before:
                continue
            if (
                meta["state"] == "applying"
                and not before
                and (store / "new" / rel).exists()
            ):
                continue
            if now != after and not (now is None and meta["state"] != "done"):
                raise OSError(f"Changed: {p}")
            if before and digest(old) != before:
                raise OSError(str(old))
            todo.append((p, old, now, before))
        meta["state"] = "undoing"
        write_json(log, meta)
        for p, old, now, before in reversed(todo):
            if now:
                moved = store / "undone" / p.relative_to(d)
                moved.parent.mkdir(exist_ok=True, parents=True)
                p.rename(moved)
            if before:
                old.rename(p)
        meta["state"] = "undone"
        write_json(log, meta)


def remove(d, keys, move_to=None, progress=lambda *_: None):
    d = d.resolve()
    manifest = export(d, keys, move_to, False, progress) if move_to else None
    with locked(d):
        tx = Transaction(d, "move" if move_to else "trash")
        for j, k in enumerate(sorted(keys)):
            progress(j, len(keys))
            for p in paths(d, k):
                rel = p.relative_to(d).as_posix()
                tx.stage(rel, None)
        if manifest and manifest["files"] != {
            k: v[0] for k, v in tx.meta["files"].items()
        }:
            raise OSError("Source changed")
        return tx.commit()


def version(d):
    p = root(d) / "level.dat"
    if p.exists():
        return int(nbtlib.load(p)["Data"]["DataVersion"])
    if (d / "manifest.json").exists():
        return load(d / "manifest.json").get("DataVersion")
    return None


def validate(record, k, i, terrain, vb):
    x, z = 32 * k[0] + i % 32, 32 * k[1] + i // 32
    if hasattr(terra_native, "validate"):
        _, r, ext = record
        data_version = terra_native.validate(
            ext if ext is not None else r[5:], r[4] & 127, x, z, terrain
        )
    else:
        c = nbtlib.File.parse(io.BytesIO(decoded(record)))
        data_version = int(c.get("DataVersion", 0))
        if terrain and (
            "sections" not in c
            or int(c.get("xPos", x)) != x
            or int(c.get("zPos", z)) != z
        ):
            raise ValueError(f"{k} #{i}")
    if vb and data_version > vb:
        raise ValueError(f"DataVersion {data_version} > {vb} • {k} #{i}")


def unresolved(d=None):
    for log in ROOT.glob("*.json"):
        item = load(log)
        if item["state"] in ("applying", "undoing") and (
            d is None or Path(item["world"]) == d
        ):
            yield log


def restore(a, b, selection, mode="exact", progress=lambda *_: None):
    """selection maps region positions to None (whole) or a set of local slots."""
    a, b = a.resolve(), b.resolve()
    if a == b or mode not in ("exact", "merge", "missing"):
        raise ValueError(str(b))
    dims = [datarange(p / "region") for p in (a, b)]
    manifest = load(a / "manifest.json") if (a / "manifest.json").exists() else {}
    if manifest.get("bounds"):
        dims[0] = tuple(manifest["bounds"])
    if all(dims) and dims[0] != dims[1]:
        raise ValueError(f"Y {dims[0]} ≠ {dims[1]}")
    va, vb = version(a), version(b)
    if va and vb and va > vb:
        raise ValueError(f"DataVersion {va} > {vb}")
    with ExitStack() as locks:
        locks.enter_context(locked(b))
        if root(a) != root(b):
            locks.enter_context(locked(a))
        tx = Transaction(b, "restore")
        for j, (k, slots) in enumerate(selection.items()):
            progress(j, len(selection))
            if manifest.get("files"):
                expected = manifest["files"]
                for kind in KINDS:
                    rel = f"{kind}/{filename(k)}"
                    if expected.get(rel) != digest(a / rel):
                        raise OSError(f"Checksum • {rel}")
                for path in paths(a, k):
                    if expected.get(path.relative_to(a).as_posix()) != digest(path):
                        raise OSError(f"Checksum • {path}")
            left, right = group(a, k), group(b, k)
            if not (a / "region" / filename(k)).exists():
                raise FileNotFoundError(filename(k))
            selected = set(range(1024)) if slots is None else set(slots)
            if mode != "exact":
                selected.intersection_update(left["region"])
            if mode == "missing":
                selected.difference_update(right["region"])
            for folder in KINDS:
                for i in selected.intersection(left[folder]):
                    validate(left[folder][i], k, i, folder == "region", vb)
            for name in KINDS:
                old = right[name]
                result = old.copy()
                for i in selected:
                    src = left[name].get(i)
                    if src:
                        result[i] = src
                    else:
                        result.pop(i, None)
                    ext = src[2] if src else None
                    if ext is not None or (i in old and old[i][2] is not None):
                        tx.stage(f"{name}/{side(k, i)}", ext)
                if result == old:
                    continue
                rel = f"{name}/{filename(k)}"
                tx.stage(rel, encode(result) if result else None)
                if result and records(tx.store / "new" / rel, b / name) != result:
                    raise OSError(rel)
        return tx.commit()
