"""Дальний LOD: слияние граней (mesh/lod.py, merge=True) даёт ту же поверхность, что и меш по ячейкам (merge=False).

    python3 blender/tests/test_lod.py   (нужны ресурсы run/assets-26.3 и run/pack-26.3; без Blender)

Сравнение растеризацией: каждая верхняя грань раскладывается на ячейки stride×stride (ячейка -> высота, цвет), каждая боковая — на отрезки
ребра длиной stride (плоскость, отрезок, нормаль -> низ, верх, цвет). Словари обязаны совпасть до элемента, а граней со слиянием — меньше.
"""
import unittest

import numpy as np

import _boot
import common
from mcgen_addon.mesh import lod


def _raster(pos, col, s):
    tops, sides = {}, {}
    for q, c in zip(pos, col):
        v = q.astype(np.float64)
        x, y, z = v[:, 0], -v[:, 1], v[:, 2]                  # из осей Blender (x, -z, y) обратно в мир: x, z мира, высота
        n = np.cross(v[1] - v[0], v[2] - v[0])
        key_c = tuple(int(t) for t in c[0, :3])
        assert all((c[k] == c[0]).all() for k in range(4)), 'цвет грани не постоянный'
        if np.ptp(z) == 0:                                    # горизонтальная (верхняя) грань
            for i in range(int(round(x.min() / s)), int(round(x.max() / s))):
                for j in range(int(round(y.min() / s)), int(round(y.max() / s))):
                    k = (i, j)
                    assert k not in tops, 'ячейка покрыта дважды'
                    tops[k] = (float(z[0]), key_c, int(np.sign(n[2])))
        elif np.ptp(x) == 0:                                  # плоскость x = const, отрезки вдоль z мира
            for j in range(int(round(y.min() / s)), int(round(y.max() / s))):
                k = ('x', float(x[0]), j, int(np.sign(n[0])))
                assert k not in sides
                sides[k] = (float(z.min()), float(z.max()), key_c)
        else:                                                 # плоскость z мира = const (y Blender), отрезки вдоль x
            assert np.ptp(y) == 0
            for i in range(int(round(x.min() / s)), int(round(x.max() / s))):
                k = ('z', float(y[0]), i, int(np.sign(n[1])))
                assert k not in sides
                sides[k] = (float(z.min()), float(z.max()), key_c)
    return tops, sides


def _terrain(t, n_side, seed):
    """Синтетический рельеф n_side×n_side чанков: плато (сливаются), склоны, вода ниже 63, песок у воды, разные биомы (оттенки травы)."""
    rng = np.random.default_rng(seed)
    H = 384
    grass, stone, water, sand = (t.state_id(nm) for nm in ('minecraft:grass_block[snowy=false]', 'minecraft:stone', 'minecraft:water[level=0]', 'minecraft:sand'))
    blocks, biomes = {}, {}
    gx = np.arange(n_side * 16)
    X, Z = np.meshgrid(gx, gx, indexing='xy')
    h = 64 + 6 * np.sin(X / 23.0) * np.cos(Z / 31.0) + rng.integers(0, 2, X.shape) * (X > n_side * 8)
    h = np.where((X // 24 + Z // 24) % 3 == 0, 70, np.round(h)).astype(int)      # плато
    nb = len(common.biome_names())
    for cx in range(n_side):
        for cz in range(n_side):
            a = np.zeros((H, 16, 16), np.uint16)
            for lz in range(16):
                for lx in range(16):
                    top = h[cz * 16 + lz, cx * 16 + lx]
                    yy = top + 64
                    a[:yy - 3, lz, lx] = stone
                    a[yy - 3:yy, lz, lx] = sand if top <= 64 else grass
                    if top < 63:
                        a[yy:63 + 64, lz, lx] = water
            blocks[(cx, cz)] = a.reshape(-1)
            biomes[(cx, cz)] = rng.integers(0, nb, (H // 4) * 16).astype(np.uint8) if (cx + cz) % 2 else np.full((H // 4) * 16, 1, np.uint8)
    return blocks, biomes


class TestLodMerge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not _boot.have_resources():
            raise unittest.SkipTest('нет ресурсов клиента')
        cls.t = common.table()
        cls.t.set_biomes(common.biome_names(), _boot.ASSETS_DIR, _boot.PACK_DIR)

    def test_merge_same_surface(self):
        n = 4
        blocks, biomes = _terrain(self.t, n + 2, 7)
        for stride in (1, 2, 4):
            for gk in ((0, 0), (1, 1)):
                keys = [(gk[0] * n + i, gk[1] * n + j) for i in range(n) for j in range(n) if (gk[0] * n + i, gk[1] * n + j) in blocks]
                args = (self.t, self.t.biome_colors, blocks, biomes, keys, gk, n, -64, 384)
                p0, c0 = lod.build_lod_group(*args, stride=stride, merge=False)
                p1, c1 = lod.build_lod_group(*args, stride=stride, merge=True)
                r0, r1 = _raster(p0, c0, stride), _raster(p1, c1, stride)
                self.assertEqual(r0[0], r1[0], 'верхние грани различаются (stride %d, группа %s)' % (stride, gk))
                self.assertEqual(r0[1], r1[1], 'боковые грани различаются (stride %d, группа %s)' % (stride, gk))
                self.assertLess(len(p1), len(p0), 'слияние не уменьшило число граней')
                if stride == 2 and gk == (0, 0):
                    print('stride 2: граней без слияния %d, со слиянием %d' % (len(p0), len(p1)))


if __name__ == '__main__':
    unittest.main()
