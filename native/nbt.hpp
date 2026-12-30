#pragma once
#include <algorithm>
#include <cstdint>
#include <map>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

using View = std::string_view;
using Props = std::map<std::string, std::string>;
using State = std::pair<std::string, Props>;
inline void require(bool ok) {
  if (!ok)
    throw std::runtime_error("Malformed Anvil data");
}

// A cursor never outlives the decompressed chunk that owns its bytes.
struct Cursor {
  View v;
  View take(size_t n) {
    require(n <= v.size());
    auto r = v.substr(0, n);
    v.remove_prefix(n);
    return r;
  }
  uint8_t byte() { return uint8_t(take(1)[0]); }
  uint32_t u32() {
    auto p = (const uint8_t *)take(4).data();
    return uint32_t(p[0]) << 24 | uint32_t(p[1]) << 16 | uint32_t(p[2]) << 8 |
           p[3];
  }
  View str() {
    unsigned n = byte();
    n = n * 256 + byte();
    return take(n);
  }
  int integer(int t) {
    if (t == 1)
      return int8_t(byte());
    if (t == 2) {
      unsigned n = byte();
      return int16_t(n * 256 + byte());
    }
    require(t == 3);
    return int32_t(u32());
  }
  void skip(int t, int depth = 0) {
    require(depth < 96);
    constexpr int widths[] = {0, 1, 2, 4, 8, 4, 8};
    if (t >= 1 && t <= 6) {
      take(widths[t]);
      return;
    }
    switch (t) {
    case 7:
    case 11:
    case 12:
      take(size_t(u32()) * (t == 7 ? 1 : t == 11 ? 4 : 8));
      break;
    case 8:
      str();
      break;
    case 9: {
      int type = byte();
      auto n = u32();
      require(n <= v.size());
      if (type >= 1 && type <= 6)
        take(size_t(n) * widths[type]);
      else
        while (n--)
          skip(type, depth + 1);
      break;
    }
    case 10:
      while (int type = byte()) {
        str();
        skip(type, depth + 1);
      }
      break;
    default:
      require(false);
    }
  }
  template <class F> void fields(F fn) {
    while (int t = byte()) {
      auto name = str();
      if (!fn(name, t))
        skip(t);
    }
  }
};

inline State read_state(Cursor &c, int type) {
  State state;
  if (type == 8) {
    View s = c.str();
    auto i = s.find('[');
    state.first = s.substr(0, i);
    if (i != View::npos && s.back() == ']') {
      s = s.substr(i + 1, s.size() - i - 2);
      while (!s.empty()) {
        auto part = s.substr(0, s.find(','));
        auto eq = part.find('=');
        if (eq != View::npos)
          state.second.emplace(part.substr(0, eq), part.substr(eq + 1));
        s.remove_prefix(std::min(s.size(), part.size() + 1));
      }
    }
  } else {
    require(type == 10);
    c.fields([&](View k, int t) {
      if (k.empty() && t == 8) {
        state = read_state(c, t);
        return true;
      }
      if ((k == "Name" || k == "name" || k == "id") && t == 8) {
        state.first = c.str();
        return true;
      }
      if ((k == "Properties" || k == "properties") && t == 10) {
        c.fields([&](View name, int prop) {
          if (prop != 8)
            return false;
          state.second.emplace(name, c.str());
          return true;
        });
        return true;
      }
      return false;
    });
  }
  require(!state.first.empty());
  return state;
}

struct Palette {
  std::vector<State> values;
  View words;
  unsigned bits, per;
  Palette(Cursor c, bool biome = false) {
    c.fields([&](View k, int t) {
      if (k == "palette" && t == 9) {
        int type = c.byte();
        auto n = c.u32();
        require(n && n <= (biome ? 64 : 4096) && values.empty());
        values.reserve(n);
        while (n--)
          values.push_back(read_state(c, type));
      } else if (k == "data" && t == 12)
        words = c.take(size_t(c.u32()) * 8);
      else
        return false;
      return true;
    });
    require(!values.empty());
    bits = biome ? 1 : 4;
    while ((1u << bits) < values.size())
      ++bits;
    per = 64 / bits;
    if (values.size() > 1)
      require(words.size() / 8 * per >= (biome ? 64 : 4096));
  }
  unsigned get(unsigned i) const {
    if (values.size() == 1)
      return 0;
    auto p = (const uint8_t *)words.data() + 8 * (i / per);
    uint64_t word = 0;
    for (int j = 0; j < 8; ++j)
      word = (word << 8) | p[j];
    unsigned value = (word >> ((i % per) * bits)) & ((1u << bits) - 1);
    require(value < values.size());
    return value;
  }
};

struct Section {
  int y = 0;
  View blocks, biomes;
};
inline std::vector<Section> sections(View bytes, int limit) {
  Cursor c{bytes};
  require(c.byte() == 10);
  c.str();
  std::vector<Section> out;
  while (int t = c.byte()) {
    auto key = c.str();
    if (key != "sections" || t != 9) {
      c.skip(t);
      continue;
    }
    int type = c.byte();
    auto n = c.u32();
    require(n <= 65536 && (!n || type == 10));
    while (n--) {
      Section s;
      c.fields([&](View k, int kind) {
        if (k == "Y") {
          int y = c.integer(kind);
          require(y >= -1000000 && y <= 1000000);
          s.y = y * 16;
          return true;
        }
        if (kind == 10 && k == "block_states")
          s.blocks = c.v;
        if (kind == 10 && k == "biomes")
          s.biomes = c.v;
        return false;
      });
      if (!s.blocks.empty() && s.y <= limit)
        out.push_back(s);
    }
    std::sort(out.begin(), out.end(),
              [](auto &a, auto &b) { return a.y > b.y; });
    return out;
  }
  throw std::runtime_error("Missing sections");
}
