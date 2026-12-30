"""Anvil transactions. Preserve compressed records, timestamps and external chunks."""

import hashlib
import io
import json
import os
import re
import shutil
import struct
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

import nbtlib

import columns
from archive_io import Archive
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


class MergeSide:
    """An entire dimension, a region within it, or an isolated terrain file."""

    def __init__(self, path):
        self.path = path.resolve()
        self.key = None
        self.base = self.path
        self.terrain = self.base / "region"
        self.flat = False
        if not self.path.is_dir():
            match = MCA.fullmatch(self.path.name)
            if (
                not match
                or not self.path.is_file()
                or self.path.parent.name.lower() in ("entities", "poi")
            ):
                raise ValueError(str(self.path))
            self.key = tuple(map(int, match.groups()))
            if self.path.name != filename(self.key):
                raise ValueError(str(self.path))
            self.terrain = self.path.parent
            self.flat = self.terrain.name.lower() != "region"
            self.base = self.terrain if self.flat else self.terrain.parent

    def file(self, k):
        if self.key is not None and self.key != k:
            raise ValueError(f"{self.path} ≠ {filename(k)}")
        return self.terrain / filename(k)

    def read(self, k, kinds):
        terrain = self.file(k)
        return {
            kind: records(
                terrain if kind == "region" else self.base / kind / filename(k)
            )
            for kind in kinds
        }


def merge_pair(a, b):
    left, right = MergeSide(a), MergeSide(b)
    if left.terrain.resolve() == right.terrain.resolve() or (
        left.key is not None and right.key is not None and left.key != right.key
    ):
        raise ValueError(f"{a} / {b}")
    kinds = ("region",) if left.flat or right.flat else KINDS
    return left, right, kinds


def compare(a, b, k):
    return compare_region(*merge_pair(a, b), k)


def compare_region(src, dest, kinds, k):
    left, right = src.read(k, kinds), dest.read(k, kinds)
    slots = set().union(*(set(x) for x in (*left.values(), *right.values())))
    changes = {}
    for i in slots:
        if i not in right["region"] and i in left["region"]:
            changes[i] = "add"
        elif i not in left["region"] and i in right["region"]:
            changes[i] = "remove"
        else:
            for name in kinds:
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


def export_files(d, k, slots):
    if slots is None:
        for path in paths(d, k):
            yield path.relative_to(d).as_posix(), path
        return
    entries = group(d, k)
    slots = set(slots) & entries["region"].keys()
    for name in KINDS:
        subset = {i: r for i, r in entries[name].items() if i in slots}
        if not subset:
            continue
        yield f"{name}/{filename(k)}", bytes(encode(subset))
        for i, (_, _, ext) in subset.items():
            if ext is not None:
                yield f"{name}/{side(k, i)}", ext


def busy(d):
    try:
        with locked(d):
            return False
    except (RuntimeError, OSError):
        return True


def stable_region(d, k, tmp):
    """Copy one live region, including its sidecars. Verify after all reads."""
    for attempt in range(3):
        work = tmp / str(attempt)
        try:
            expected = {}
            for kind in KINDS:
                source = d / kind / filename(k)
                if not source.exists():
                    expected[source] = None
                    continue
                target = work / kind / source.name
                target.parent.mkdir(parents=True)
                shutil.copyfile(source, target)
                expected[source] = digest(target)
                with target.open("rb") as f:
                    locations = f.read(4096)
                    for i, (entry,) in enumerate(struct.iter_unpack(">I", locations)):
                        if not entry:
                            continue
                        f.seek((entry >> 8) * 4096 + 4)
                        codec = f.read(1)
                        if codec and codec[0] & 128:
                            ext = source.with_name(side(k, i))
                            copied = target.with_name(ext.name)
                            shutil.copyfile(ext, copied)
                            expected[ext] = digest(copied)
                for i, rec in records(target).items():
                    validate(rec, k, i, kind == "region", None)
            if expected[d / "region" / filename(k)] and all(
                digest(path) == checksum for path, checksum in expected.items()
            ):
                return work
        except (OSError, ValueError, RuntimeError, struct.error):
            if attempt == 2:
                raise
        time.sleep(0.1)
    raise OSError(
        "Регион меняется во время копирования / Region changed during copy: "
        + filename(k)
    )


def export(d, keys, dest, archive=False, progress=lambda *_: None, *, live=False):
    d = d.resolve()
    dest = dest.resolve()
    if dest.exists() or dest.is_relative_to(root(d)) or not keys:
        raise ValueError(str(dest))
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".terra-") as work:
        tmp = Path(work) / "export"
        manifest = _write_export(d, keys, dest, tmp, archive, progress, live)
        if dest.exists():
            raise FileExistsError(dest)
        tmp.rename(dest)
        return manifest


def _write_export(d, keys, dest, tmp, archive, progress, live):
    plan = keys if isinstance(keys, dict) else dict.fromkeys(keys)
    manifest = {
        "dimension": str(d),
        "regions": sorted(keys),
        "files": {},
        "bounds": datarange(d / "region"),
        "DataVersion": version(d),
    }
    if live:
        manifest["live"] = True
    with nullcontext() if live else locked(d), ExitStack() as stack:
        minimum = sum(
            (d / "region" / filename(k)).stat().st_size
            for k, v in plan.items()
            if v is None
        )
        if shutil.disk_usage(dest.parent).free < minimum:
            raise OSError("Недостаточно места / Not enough disk space")
        if archive:
            z = stack.enter_context(Archive(tmp, "zip" if archive is True else archive))
        else:
            tmp.mkdir()
        for j, k in enumerate(sorted(keys)):
            progress(j, len(keys))
            if not (d / "region" / filename(k)).is_file():
                raise FileNotFoundError(filename(k))
            with (
                tempfile.TemporaryDirectory(dir=tmp.parent) if live else nullcontext()
            ) as temp:
                snapshot = stable_region(d, k, Path(temp)) if live else d
                for rel, source in export_files(snapshot, k, plan[k]):
                    checksum = (
                        digest(source)
                        if isinstance(source, Path)
                        else hashlib.sha256(source).hexdigest()
                    )
                    if archive:
                        z.add(rel, source)
                        if z.entries[rel] != checksum:
                            raise OSError(rel)
                    else:
                        target = tmp / rel
                        target.parent.mkdir(exist_ok=True)
                        if isinstance(source, Path):
                            shutil.copy2(source, target)
                        else:
                            target.write_bytes(source)
                        if digest(target) != checksum:
                            raise OSError(rel)
                    manifest["files"][rel] = checksum
        if not manifest["files"]:
            raise ValueError("Нет записанных чанков / No saved chunks")
        if archive:
            z.add("manifest.json", json.dumps(manifest, ensure_ascii=False).encode())
        else:
            write_json(tmp / "manifest.json", manifest)
    return manifest


def erase(d, keys, progress=lambda *_: None):
    """Irreversible finalization only after the entire transaction succeeded."""
    log = remove(d, keys, None, progress)
    meta = load(log)
    old = Path(meta["world"]) / ".terra-history" / log.stem / "old"
    for rel, (before, after) in meta["files"].items():
        if after is not None or digest(safe(old, rel)) != before:
            raise OSError(rel)
    meta.update(state="erasing", action="delete")
    write_json(log, meta)
    for rel in meta["files"]:
        safe(old, rel).unlink()
    meta["state"] = "deleted"
    write_json(log, meta)
    return log


def load(path):
    return json.loads(path.read_text(encoding="utf8"))


def safe(d, rel, flat=None):
    if flat is not None:
        match = MCA.fullmatch(flat)
        if not match or not rel.startswith("region/"):
            raise ValueError(rel)
        name = rel[len("region/") :]
        ext = re.fullmatch(r"c\.(-?\d+)\.(-?\d+)\.mcc", name)
        if name != flat and (
            not ext
            or tuple(int(x) // 32 for x in ext.groups())
            != tuple(map(int, match.groups()))
        ):
            raise ValueError(rel)
        path = d / name
        if path.resolve() != path:
            raise ValueError(rel)
        return path
    path = d / rel
    if (
        path.resolve() != path
        or path.parent not in [d / k for k in KINDS]
        or path.suffix not in (".mca", ".mcc")
    ):
        raise ValueError(str(path))
    return path


class Transaction:
    def __init__(self, d, action, flat=None):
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
            "flat": flat,
            "action": action,
            "state": "preparing",
            "files": {},
        }
        write_json(self.log, self.meta)

    def stage(self, rel, data):
        path = safe(self.d, rel, self.meta.get("flat"))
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
                p = safe(self.d, rel, self.meta.get("flat"))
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
            p = safe(d, rel, meta.get("flat"))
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


def restore(a, b, selection, mode="exact", progress=lambda *_: None, masks=None):
    """selection maps region positions to None (whole) or a set of local slots."""
    src_side, dst_side, kinds = merge_pair(a, b)
    for k in selection:
        src_side.file(k)
        dst_side.file(k)
    a, b = src_side.base, dst_side.base
    if mode not in ("exact", "merge", "missing"):
        raise ValueError(mode)
    dims = [datarange(side.terrain) for side in (src_side, dst_side)]
    manifest = (
        load(a / "manifest.json")
        if not src_side.flat and (a / "manifest.json").exists()
        else {}
    )
    if manifest.get("bounds"):
        dims[0] = tuple(manifest["bounds"])
    if all(dims) and dims[0] != dims[1]:
        raise ValueError(f"Y {dims[0]} ≠ {dims[1]}")
    va, vb = [
        version(endpoint.base)
        if not endpoint.flat or (root(endpoint.base) / "level.dat").exists()
        else None
        for endpoint in (src_side, dst_side)
    ]
    if va and vb and va > vb:
        raise ValueError(f"DataVersion {va} > {vb}")
    with ExitStack() as locks:
        locks.enter_context(locked(b))
        if root(a) != root(b):
            locks.enter_context(locked(a))
        tx = Transaction(b, "restore", dst_side.path.name if dst_side.flat else None)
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
            left, right = src_side.read(k, kinds), dst_side.read(k, kinds)
            if not src_side.file(k).is_file():
                raise FileNotFoundError(filename(k))
            selected = set(range(1024)) if slots is None else set(slots)
            if mode != "exact":
                selected.intersection_update(left["region"])
            if mode == "missing":
                selected.difference_update(right["region"])
            for folder in kinds:
                for i in selected.intersection(left[folder]):
                    validate(left[folder][i], k, i, folder == "region", vb)
            for name in kinds:
                old = right[name]
                result = old.copy()
                for i in selected:
                    src = left[name].get(i)
                    bits = (masks or {}).get(k, {}).get(i)
                    if bits is not None:
                        if not 0 < bits < 1 << 256:
                            raise ValueError("Block mask")
                        src = columns.merge(src, old.get(i), bits, name)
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
                tx.stage(
                    rel,
                    encode(result)
                    if result or (name == "region" and dst_side.key is not None)
                    else None,
                )
                if (
                    result
                    and records(
                        tx.store / "new" / rel,
                        dst_side.terrain if name == "region" else b / name,
                    )
                    != result
                ):
                    raise OSError(rel)
        return tx.commit()
