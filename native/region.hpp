#pragma once
#include "nbt.hpp"
#include <cstring>
#include <filesystem>
#include <fstream>
#include <libdeflate.h>
#include <lz4.h>
#include <memory>

namespace fs = std::filesystem;
constexpr size_t MAX_CHUNK = 32u << 20;
struct Decoder {
  std::unique_ptr<libdeflate_decompressor,
                  decltype(&libdeflate_free_decompressor)>
      ctx{libdeflate_alloc_decompressor(), libdeflate_free_decompressor};
  std::vector<char> buffer = std::vector<char>(65536);
  View decode(View data, int kind) {
    if (kind == 3)
      return data;
    size_t used = 0;
    if (kind == 4) {
      Cursor in{data};
      while (!in.v.empty()) {
        require(in.take(8) == "LZ4Block");
        int method = in.byte() & 240;
        uint32_t n, len;
        std::memcpy(&n, in.take(4).data(), 4);
        std::memcpy(&len, in.take(4).data(), 4);
        in.take(4);
        if (!len) {
          require(!n);
          break;
        }
        require(used + len <= MAX_CHUNK);
        auto src = in.take(n);
        if (buffer.size() < used + len)
          buffer.resize(used + len);
        if (method == 16) {
          require(n == len);
          std::memcpy(buffer.data() + used, src.data(), n);
        } else {
          require(method == 32 &&
                  LZ4_decompress_safe(src.data(), buffer.data() + used, n,
                                      len) == int(len));
        }
        used += len;
      }
    } else {
      require(ctx && (kind == 1 || kind == 2));
      auto fn =
          kind == 1 ? libdeflate_gzip_decompress : libdeflate_zlib_decompress;
      for (;;) {
        auto rc = fn(ctx.get(), data.data(), data.size(), buffer.data(),
                     buffer.size(), &used);
        if (rc == LIBDEFLATE_SUCCESS)
          break;
        require(rc == LIBDEFLATE_INSUFFICIENT_SPACE &&
                buffer.size() < MAX_CHUNK);
        buffer.resize(std::min(MAX_CHUNK, buffer.size() * 2));
      }
    }
    return {buffer.data(), used};
  }
};

struct Region {
  fs::path path;
  std::ifstream file;
  std::string bytes, extra;
  Decoder decoder;
  Region(const fs::path &p, bool partial)
      : path(p), file(p, std::ios::binary | std::ios::ate) {
    auto n = file.tellg();
    require(n >= 8192);
    // Read ordinary regions sequentially; seek only for close-ups or unusually
    // large files.
    bytes.resize(partial || n > (32 << 20) ? 8192 : size_t(n));
    file.seekg(0);
    require(bool(file.read(bytes.data(), bytes.size())));
  }
  unsigned entry(int index) const {
    return Cursor{View(bytes).substr(index * 4)}.u32();
  }
  View chunk(unsigned record, int64_t x, int64_t z) {
    uint64_t off = uint64_t(record >> 8) * 4096;
    unsigned capacity = (record & 255) * 4096;
    require(off >= 8192 && capacity);
    View raw;
    if (bytes.size() == 8192) {
      extra.resize(capacity);
      file.clear();
      file.seekg(off);
      file.read(extra.data(), capacity);
      raw = View(extra).substr(0, size_t(file.gcount()));
    } else {
      require(off < bytes.size());
      raw = View(bytes).substr(off, capacity);
    }
    Cursor c{raw};
    auto n = c.u32();
    int kind = c.byte();
    require(n >= 1);
    auto data = c.take(n - 1);
    if (kind & 128) {
      auto name = "c." + std::to_string(x) + "." + std::to_string(z) + ".mcc";
      std::ifstream ext(path.parent_path() / name,
                        std::ios::binary | std::ios::ate);
      auto len = ext.tellg();
      require(len > 0 && len <= int(MAX_CHUNK));
      extra.resize(size_t(len));
      ext.seekg(0);
      require(bool(ext.read(extra.data(), extra.size())));
      data = extra;
    }
    return decoder.decode(data, kind & 127);
  }
};
