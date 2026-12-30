#include "region.hpp"
#include <optional>
#include <pybind11/numpy.h>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>
#include <pybind11/stl/filesystem.h>

namespace py = pybind11;
using Material = std::pair<State, std::string>;
struct Pixel {
  int id = -1, y = -100000, depth = 0;
};

struct Raster {
  int w, step;
  std::vector<Pixel> grid;
  std::map<Material, int> ids;
  Raster(int width, int stride) : w(width), step(stride), grid(w * w) {}
  void draw(View data, int x0, int z0, int mode, int limit) {
    int remaining = (16 / step) * (16 / step);
    for (auto s : sections(data, limit)) {
      Palette states{Cursor{s.blocks}};
      std::vector<uint8_t> visible;
      std::vector<uint8_t> water;
      bool any = false;
      for (auto &state : states.values) {
        const auto &n = state.first;
        water.push_back(n == "minecraft:water");
        bool show = n != "minecraft:air" && n != "minecraft:cave_air" &&
                    n != "minecraft:void_air" && n != "minecraft:barrier" &&
                    n != "minecraft:light" && n != "minecraft:structure_void" &&
                    !(mode == 1 && n.size() >= 7 &&
                      n.compare(n.size() - 7, 7, "_leaves") == 0) &&
                    !(mode == 2 && n == "minecraft:water");
        any |= show;
        visible.push_back(show);
      }
      if (!any)
        continue;
      std::optional<Palette> biomes;
      if (!s.biomes.empty())
        biomes.emplace(Cursor{s.biomes}, true);
      size_t nb = biomes ? biomes->values.size() : 1;
      std::vector<int> lookup(states.values.size() * nb, -1);
      int top = std::min(15, limit - s.y);
      for (int z = step / 2; z < 16; z += step)
        for (int x = step / 2; x < 16; x += step) {
          auto &px = grid[(z0 + z / step) * w + x0 + x / step];
          if (px.id >= 0)
            continue;
          int col = z * 16 + x;
          int y = top, id = 0;
          for (; y >= 0; --y) {
            id = states.get(y * 256 + col);
            if (visible[id])
              break;
          }
          if (y < 0)
            continue;
          int b = biomes ? biomes->get(y / 4 * 16 + z / 4 * 4 + x / 4) : 0;
          auto &result = lookup[id * nb + b];
          if (result < 0) {
            Material key{states.values[id],
                         biomes ? biomes->values[b].first : ""};
            result = ids.emplace(std::move(key), int(ids.size())).first->second;
          }
          px.id = result;
          px.y = s.y + y;
          if (water[id])
            for (int j = y; j >= 0 && water[states.get(j * 256 + col)]; --j)
              ++px.depth;
          if (!--remaining)
            return;
        }
    }
  }

  void paint(uint8_t *out, const uint8_t *colors, int scale, bool shade) {
    for (int z = 0; z < w; ++z)
      for (int x = 0; x < w; ++x) {
        auto &px = grid[z * w + x];
        int delta = z ? px.y - grid[(z - 1) * w + x].y : 0;
        if (std::abs(delta) > 500)
          delta = 0;
        double light = shade ? 1 + std::clamp(delta, -3, 3) * .07 -
                                   std::min(px.depth, 12) * .024
                             : 1;
        for (int j = 0; j < scale; ++j)
          for (int i = 0; i < scale; ++i) {
            auto p = out + ((z * scale + j) * w * scale + x * scale + i) * 4;
            if (px.id == -1) {
              std::memset(p, 0, 4);
              continue;
            }
            if (px.id == -2) {
              p[0] = 180;
              p[1] = 56;
              p[2] = 69;
              p[3] = 180;
              continue;
            }
            auto color = colors + ((size_t(px.id) * scale + j) * scale + i) * 3;
            for (int k = 0; k < 3; ++k)
              p[k] = uint8_t(std::clamp(color[k] * light, 0., 255.));
            p[3] = 255;
          }
      }
  }
};

py::tuple render(const fs::path &path, int rx, int rz, int sx, int sz, int mode,
                 int limit, bool shade, int lod, py::function materials) {
  bool detail = lod == 1024;
  require(lod >= 32 && lod <= 1024 && !(lod & (lod - 1)));
  require(sx >= 0 && sz >= 0 && sx <= (detail ? 28 : 0) &&
          sz <= (detail ? 28 : 0));
  int n = detail ? 4 : 32, step = detail ? 1 : 512 / lod,
      scale = detail ? 16 : 1, size = 16 / step;
  Raster raster(n * size, step);
  int errors = 0;
  {
    py::gil_scoped_release release;
    Region r(path, detail);
    for (int z = 0; z < n; ++z)
      for (int x = 0; x < n; ++x) {
        auto e = r.entry((sz + z) * 32 + sx + x);
        if (!e)
          continue;
        try {
          View bytes =
              r.chunk(e, int64_t(rx) * 32 + sx + x, int64_t(rz) * 32 + sz + z);
          raster.draw(bytes, x * size, z * size, mode, limit);
        } catch (const std::runtime_error &) {
          ++errors;
          for (int j = 0; j < size; ++j)
            for (int i = 0; i < size; ++i)
              raster.grid[(z * size + j) * raster.w + x * size + i] = {
                  -2, -100000, 0};
        }
      }
  }
  // Resolve only the unique visible materials, once per tile.
  std::vector<Material> keys(raster.ids.size());
  for (auto &item : raster.ids)
    keys[item.second] = item.first;
  py::array_t<uint8_t, py::array::c_style | py::array::forcecast> colors(
      materials(keys));
  require(size_t(colors.size()) == keys.size() * scale * scale * 3);
  py::array_t<uint8_t> output({lod, lod, 4});
  auto dest = output.mutable_data();
  auto src = colors.data();
  {
    py::gil_scoped_release release;
    raster.paint(dest, src, scale, shade);
  }
  return py::make_tuple(output, errors);
}

// Verify an already loaded compressed record before it can enter a transaction.
// Cursor::skip validates all NBT lengths without materializing block entities.
int validate(const py::bytes &payload, int codec, int x, int z, bool terrain) {
  View raw = payload;
  py::gil_scoped_release release;
  thread_local Decoder decoder;
  Cursor c{decoder.decode(raw, codec)};
  require(c.byte() == 10);
  c.str();
  bool hasSections = false;
  int version = 0;
  c.fields([&](View name, int type) {
    if (name == "DataVersion") {
      version = c.integer(type);
      return true;
    }
    if (terrain && (name == "xPos" || name == "zPos")) {
      if (c.integer(type) != (name == "xPos" ? x : z))
        throw std::runtime_error("Chunk coordinates");
      return true;
    }
    if (name == "sections" && type == 9)
      hasSections = true;
    return false;
  });
  require(!terrain || hasSections);
  return version;
}

PYBIND11_MODULE(terra_native, m) {
  m.def("render", &render);
  m.def("validate", &validate);
}
