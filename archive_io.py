"""Write verified, cross-reader archives of Anvil files. Names are ASCII relative paths."""

import hashlib
import io
import struct
import tarfile
import zipfile
import zlib
from pathlib import Path


def crc(data):
    return zlib.crc32(data) & 0xFFFFFFFF


def header(kind, flags, body=b""):
    block = struct.pack("<BHH", kind, flags, len(body) + 7) + body
    return struct.pack("<H", crc(block) & 65535) + block


class Archive:
    def __init__(self, path, fmt):
        self.path, self.fmt = path, fmt
        self.entries = {}

    def __enter__(self):
        if self.fmt == "zip":
            self.out = zipfile.ZipFile(
                self.path, "x", zipfile.ZIP_STORED, allowZip64=True
            )
        elif self.fmt == "tar.gz":
            self.out = tarfile.open(self.path, "x:gz", compresslevel=2)
        elif self.fmt == "rar":
            self.out = self.path.open("xb")
            self.out.write(b"Rar!\x1a\x07\x00" + header(0x73, 0, bytes(6)))
        else:
            raise ValueError(self.fmt)
        return self

    def add(self, name, data):
        if isinstance(data, Path):
            data = data.read_bytes()
        n = len(data)
        self.entries[name] = hashlib.sha256(data).hexdigest()
        if self.fmt == "zip":
            self.out.writestr(name, data)
        elif self.fmt == "tar.gz":
            info = tarfile.TarInfo(name)
            info.size = n
            self.out.addfile(info, io.BytesIO(data))
        else:
            name = name.encode("ascii")
            self.out.write(
                header(
                    0x74,
                    0x8000,
                    struct.pack(
                        "<IIBIIBBHI",
                        n,
                        n,
                        3,
                        crc(data),
                        0x50210000,
                        20,
                        0x30,
                        len(name),
                        0o100644,
                    )
                    + name,
                )
            )
            self.out.write(data)

    def __exit__(self, typ, *args):
        try:
            if typ is None and self.fmt == "rar":
                self.out.write(header(0x7B, 0x4000))
        finally:
            self.out.close()
        if typ is None:
            self.verify()

    def verify(self):
        found = {}
        if self.fmt == "zip":
            with zipfile.ZipFile(self.path) as z:
                for name in z.namelist():
                    with z.open(name) as f:
                        found[name] = hashlib.file_digest(f, "sha256").hexdigest()
        elif self.fmt == "tar.gz":
            with tarfile.open(self.path, "r|gz") as z:
                for member in z:
                    with z.extractfile(member) as f:
                        found[member.name] = hashlib.sha256(f.read()).hexdigest()
        else:
            with self.path.open("rb") as f:
                if f.read(7) != b"Rar!\x1a\x07\x00":
                    raise OSError("RAR")
                while True:
                    base = f.read(7)
                    check, kind, _flags, size = struct.unpack("<HBHH", base)
                    extra = f.read(size - 7)
                    if crc(base[2:] + extra) & 65535 != check:
                        raise OSError("RAR CRC")
                    if kind == 0x7B:
                        break
                    if kind == 0x74:
                        data = f.read(int.from_bytes(extra[:4], "little"))
                        found[extra[25:].decode("ascii")] = hashlib.sha256(
                            data
                        ).hexdigest()
        if found != self.entries:
            raise OSError("Archive verification failed")
