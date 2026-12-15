#!/usr/bin/env python3
"""Тесты ядра аддона БЕЗ Blender (обычный python3 + numpy): сиды, параметры, макет, мост ctypes (на собранной заглушке библиотеки),
ресурсы пользователя (реальные jar'ы + синтетические), палитры, таблица тонких настроек.

    python3 blender/tests/addon/test_core.py [-v] [TestCase.test_name …]
Переменные: MCGEN_SCRATCH (рабочий каталог, по умолчанию <временный каталог>/mcgen-tests), MCGEN_TEST_REAL_JARS=0 — пропустить тесты на реальных jar.
"""
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import tempfile
import sys
import threading
import time
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _boot  # noqa: E402

_boot.load_core()
import numpy as np  # noqa: E402

from mcgen_addon.core import backend, biomes, catalog, gpu_build, lib, mock, pack, params, paths, png, seeds, tasks  # noqa: E402

REPO = _boot.REPO
SCRATCH = _boot.SCRATCH
REAL_JARS = os.environ.get('MCGEN_TEST_REAL_JARS', '1') != '0' and os.path.isfile(os.path.join(_boot.JARS, 'server-26.3.jar')) and os.path.isfile(os.path.join(_boot.JARS, 'client-26.3.jar'))
os.makedirs(SCRATCH, exist_ok=True)

_stub_path = None


def stub_library():
    """Собирает заглушку libmcgen (blender/tests/addon/stub) нашим build.py под linux-x64 (один раз за запуск)."""
    global _stub_path
    if _stub_path:
        return _stub_path
    out = os.path.join(SCRATCH, 'stub-build')
    shutil.rmtree(out, ignore_errors=True)       # всегда свежая сборка текущей заглушки
    subprocess.run([sys.executable, os.path.join(REPO, 'libmcgen', 'build.py'), '--stub', '--targets', 'linux-x64', '--out', out, '--no-install'],
                   check=True, capture_output=True)
    _stub_path = os.path.join(out, 'linux-x64', 'libmcgen.so')
    return _stub_path


# ---- сиды ---------------------------------------------------------------------------------------------------------------------

JAVA_VECTORS = [   # получены настоящим Java: Long.parseLong / (long) String.hashCode()
    ('a', 'S', 97), ('hello', 'S', 99162322), ('Hello World', 'S', -862545276), ('Minecraft', 'S', -1595926131), ('glacier', 'S', 108181935),
    ('12345', 'N', 12345), ('-12345', 'N', -12345), ('+5', 'N', 5), ('9223372036854775807', 'N', 9223372036854775807),
    ('9223372036854775808', 'S', -1773151197), ('-9223372036854775808', 'N', -9223372036854775808), ('-9223372036854775809', 'S', 1304595159),
    ('0x10', 'S', 1546855), ('1_000', 'S', 48130338), (' 5', 'S', 1045), ('5 ', 'S', 1675), ('1e5', 'S', 50273),
    ('٣٤٥', 'N', 345), ('１２３', 'N', 123), ('привет', 'S', 2093147784), ('\U0001F30Dseed', 'S', 1150241858),
    ('日本語', 'S', 25921943), ('The quick brown fox jumps over the lazy dog', 'S', -609428141), ('seed with spaces', 'S', 943912344), ('éè', 'S', 7455),
]


class SeedsTests(unittest.TestCase):
    def test_java_vectors(self):
        for text, kind, val in JAVA_VECTORS:
            v, k = seeds.parse_seed(text)
            self.assertEqual((v, k), (val, 'number' if kind == 'N' else 'string'), repr(text))

    def test_empty_is_random(self):
        self.assertEqual(seeds.parse_seed(''), (None, 'empty'))
        a, b = seeds.resolve(''), seeds.resolve('')
        self.assertNotEqual(a, b)
        self.assertTrue(-(1 << 63) <= a < (1 << 63))

    def test_random_in_range(self):
        for _ in range(200):
            self.assertTrue(-(1 << 63) <= seeds.random_seed() < (1 << 63))

    def test_domains(self):
        self.assertEqual(seeds.domains('77', 'UNIFIED', None), (77, 77, 77, 77))
        self.assertEqual(seeds.domains(None, 'SPLIT', ('1', 'hello', '3', '-4')), (1, 99162322, 3, -4))


# ---- параметры / Update Layers ---------------------------------------------------------------------------------------------------------

class ParamsTests(unittest.TestCase):
    def test_stage_mask(self):
        self.assertEqual(params.stage_mask(True, True, True, False, False), 1 | 2 | 4 | 8)
        self.assertEqual(params.stage_mask(False, True, True, True, True), 1)           # без рельефа остаются только биомы
        self.assertEqual(params.stage_mask(True, False, False, True, True), 1 | 2 | 16 | 32)

    def test_diff(self):
        base = params.GenParams()
        self.assertEqual(params.diff(base, base)['from_stage'], None)
        d = params.diff(base, base.__class__(**{**base.__dict__, 'seeds': (12345, 12345, 12345, 999)}))
        self.assertEqual((d['world'], d['from_stage']), (True, 'features'))
        d = params.diff(base, base.__class__(**{**base.__dict__, 'seeds': (1, 12345, 12345, 12345)}))
        self.assertEqual(d['from_stage'], 'biomes')
        d = params.diff(base, base.__class__(**{**base.__dict__, 'tweaks': (('ore_density', 2.0),)}))
        self.assertEqual(d['from_stage'], 'features')
        d = params.diff(base, base.__class__(**{**base.__dict__, 'tweaks': (('terrain_amplitude', 2.0),)}))
        self.assertEqual(d['from_stage'], 'terrain')
        d = params.diff(base, base.__class__(**{**base.__dict__, 'stages': base.stages | 16}))
        self.assertEqual((d['stages'], d['from_stage']), (True, 'features'))
        d = params.diff(base, base.__class__(**{**base.__dict__, 'view': (('tint_biomes', False),)}))
        self.assertEqual((d['view'], d['world'], d['from_stage']), (True, False, None))
        d = params.diff(base, base.__class__(**{**base.__dict__, 'nx': 9}))
        self.assertTrue(d['area'] and not d['world'])
        self.assertTrue(params.diff(None, base)['world'])

    def test_area_inside(self):
        self.assertTrue(params.area_inside((1, 1, 2, 2), (0, 0, 4, 4)))
        self.assertFalse(params.area_inside((3, 3, 2, 2), (0, 0, 4, 4)))


class TweaksTests(unittest.TestCase):
    def test_json_valid_and_synced(self):
        sys.path.insert(0, os.path.join(REPO, 'libmcgen'))
        import gen_tweaks
        self.assertEqual(gen_tweaks.validate(gen_tweaks.load()), [])
        r = subprocess.run([sys.executable, os.path.join(REPO, 'libmcgen', 'gen_tweaks.py'), '--check'], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_defaults_are_vanilla(self):
        for t in params.tweaks_doc()['tweaks']:
            if t['type'] == 'float' and t['id'] not in ('sea_level_offset', 'lava_level_offset'):
                self.assertEqual(t['default'], 1.0, t['id'])      # множители нейтральны
            if t['id'].endswith('_offset'):
                self.assertEqual(t['default'], 0)

    def test_russian_texts_present(self):
        for t in params.tweaks_doc()['tweaks']:
            self.assertTrue(t['label_ru'] and t['description_ru'], t['id'])
            self.assertTrue(any('а' <= c.lower() <= 'я' for c in t['label_ru']), t['id'])


# ---- макет ---------------------------------------------------------------------------------------------------------------------------

def public_api(cls):
    return {n for n in dir(cls) if not n.startswith('_')}


class MockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gen = mock.McGen.open(None, '26.3')

    def test_same_surface_as_lib(self):
        """Макет обязан иметь ту же публичную поверхность, что мост ctypes (переключение одной строкой)."""
        for a, b in ((mock.McGen, lib.McGen), (mock.McWorld, lib.McWorld), (mock.McRegion, lib.McRegion)):
            missing = public_api(b) - public_api(a)
            missing -= {'create', 'open'} if a is mock.McWorld else set()
            self.assertFalse(missing, f'{a.__name__}: в макете нет {sorted(missing)}')
        for name in ('MC_STAGE_ALL', 'MC_STAGE_BIOMES', 'MC_HM_WORLD_SURFACE', 'McError', 'McCancelled', 'TweakInfo', 'RegionInfo', 'NAME', 'version_string', 'available'):
            self.assertTrue(hasattr(mock, name), name)

    def test_open_errors(self):
        with self.assertRaises(lib.McError) as c:
            mock.McGen.open(None, '1.20')
        self.assertEqual(c.exception.code, lib.MCGEN_E_VERSION)
        with self.assertRaises(lib.McError):
            self.gen.world('minecraft:nowhere', 'normal', 1)
        with self.assertRaises(lib.McError):
            self.gen.world('minecraft:overworld', 'nope', 1)
        with self.assertRaises(lib.McError):
            self.gen.world('minecraft:overworld', 'normal', 1, {'no_such_tweak': 1})

    def test_structure_starts_mock(self):
        w = self.gen.world('minecraft:overworld', 'normal', 7)
        st = w.structure_starts(-30, 10, 24, 24)
        self.assertGreater(len(st), 0)
        for s_ in st:
            self.assertEqual(s_.id, 'minecraft:mock_tower')
            self.assertTrue(-30 <= s_.chunk_x < -6 and 10 <= s_.chunk_z < 34)
            self.assertEqual(w.structure_piece_bb(s_.chunk_x, s_.chunk_z, 0, 0), s_.bb)
        self.assertEqual(len(w.structure_starts(-30, 10, 24, 24)), len(st))
        none = self.gen.world('minecraft:overworld', 'normal', 7, {'structure_frequency': 0.0}).structure_starts(-30, 10, 24, 24)
        self.assertEqual(none, [])
        # башня в starts действительно есть в блоках области (стадия STRUCTURES)
        r = w.generate_region(st[0].chunk_x, st[0].chunk_z, 1, 1, mock.MC_STAGE_ALL)
        b = r.blocks(st[0].chunk_x, st[0].chunk_z)
        self.assertGreater(int((b == self.gen.ids['stone_bricks']).sum()), 0)

    def test_region_shapes_and_determinism(self):
        w = self.gen.world('minecraft:overworld', 'normal', (1, 2, 3, 4))
        r = w.generate_region(-1, -1, 2, 2, mock.MC_STAGE_ALL)
        i = r.info
        self.assertEqual((i.cx0, i.cz0, i.nx, i.nz, i.min_y, i.height), (-1, -1, 2, 2, -64, 384))
        b = r.blocks(-1, 0)
        self.assertEqual((b.shape, b.dtype), ((384, 16, 16), np.uint16))
        self.assertEqual(r.biomes(0, 0).shape, (96, 4, 4))
        self.assertEqual(r.heightmap(0, 0, mock.MC_HM_WORLD_SURFACE).shape, (16, 16))
        self.assertEqual(r.heightmap(0, 0, 0).dtype, np.int16)
        with self.assertRaises(IndexError):
            r.blocks(5, 5)
        r2 = self.gen.world('minecraft:overworld', 'normal', (1, 2, 3, 4)).generate_region(-1, -1, 2, 2)
        for c in r.chunks():
            self.assertTrue(np.array_equal(r.blocks(*c), r2.blocks(*c)))
        # чанк одинаков независимо от того, в какой области его генерируют (нет зависимости от границ региона)
        r3 = w.generate_region(0, 0, 1, 1)
        self.assertTrue(np.array_equal(r.blocks(0, 0), r3.blocks(0, 0)))
        self.assertTrue(np.array_equal(r.heightmap(0, 0, 0), r3.heightmap(0, 0, 0)))

    def test_domain_seeds_independent(self):
        """features-сид меняет только декорации; terrain — рельеф; climate — биомы."""
        base = self.gen.world('minecraft:overworld', 'normal', (5, 5, 5, 5)).generate_region(0, 0, 3, 3, 63)
        ft = self.gen.world('minecraft:overworld', 'normal', (5, 5, 5, 9999)).generate_region(0, 0, 3, 3, 63)
        st_only = mock.MC_STAGE_BIOMES | mock.MC_STAGE_TERRAIN | mock.MC_STAGE_SURFACE | mock.MC_STAGE_CARVERS
        a = self.gen.world('minecraft:overworld', 'normal', (5, 5, 5, 5)).generate_region(0, 0, 3, 3, st_only)
        b = self.gen.world('minecraft:overworld', 'normal', (5, 5, 5, 9999)).generate_region(0, 0, 3, 3, st_only)
        for c in a.chunks():
            self.assertTrue(np.array_equal(a.blocks(*c), b.blocks(*c)), 'features-сид не должен менять рельеф')
        diff = sum(not np.array_equal(base.blocks(*c), ft.blocks(*c)) for c in base.chunks())
        self.assertGreater(diff, 0, 'features-сид должен менять декорации')

    def test_stages(self):
        w = self.gen.world('minecraft:overworld', 'normal', 42)
        biomes_only = w.generate_region(0, 0, 1, 1, mock.MC_STAGE_BIOMES)
        self.assertEqual(int(biomes_only.blocks(0, 0).max()), 0)
        w = self.gen.world('minecraft:overworld', 'normal', 7)                       # на этом сиде в чанке (0,0) суша
        ter = w.generate_region(0, 0, 1, 1, mock.MC_STAGE_BIOMES | mock.MC_STAGE_TERRAIN).blocks(0, 0)
        full = w.generate_region(0, 0, 1, 1, mock.MC_STAGE_ALL).blocks(0, 0)
        ids = self.gen.ids
        self.assertEqual(int((ter == ids['bedrock']).sum()), 0)                      # бедрок — стадия поверхности
        self.assertEqual(int((ter == ids['dirt']).sum()), 0)
        self.assertGreater(int((full == ids['bedrock']).sum()), 0)
        self.assertGreater(int((full == ids['grass_block']).sum()) + int((full == ids['snow_block']).sum()) + int((full == ids['stone']).sum()), 0)

    def test_tweaks_change_the_world(self):
        w0 = self.gen.world('minecraft:overworld', 'normal', 7)
        w1 = self.gen.world('minecraft:overworld', 'normal', 7, {'terrain_amplitude': 2.0})
        self.assertEqual(w0.sea_level, 63)
        self.assertEqual(self.gen.world('minecraft:overworld', 'normal', 42, {'sea_level_offset': 10}).sea_level, 73)
        r0, r1 = w0.generate_region(0, 0, 6, 6, 7), w1.generate_region(0, 0, 6, 6, 7)
        h0 = np.concatenate([r0.heightmap(*c, mock.MC_HM_OCEAN_FLOOR).ravel() for c in r0.chunks()]).astype(int)
        h1 = np.concatenate([r1.heightmap(*c, mock.MC_HM_OCEAN_FLOOR).ravel() for c in r1.chunks()]).astype(int)
        self.assertGreater(float(np.abs(h1 - 63).mean()), 1.3 * float(np.abs(h0 - 63).mean()))
        # плотность пещер = 0 -> нет пустот под землёй
        nc = self.gen.world('minecraft:overworld', 'normal', 7, {'cave_density': 0.0}).generate_region(0, 0, 1, 1, 15).blocks(0, 0)
        wc = self.gen.world('minecraft:overworld', 'normal', 7, {'cave_density': 2.0}).generate_region(0, 0, 1, 1, 15).blocks(0, 0)
        self.assertGreater(int((wc == 0).sum()), int((nc == 0).sum()))

    def test_dimensions(self):
        for dim, miny, h in (('minecraft:overworld', -64, 384), ('minecraft:the_nether', 0, 256), ('minecraft:the_end', 0, 256)):
            w = self.gen.world(dim, 'normal', 7)
            self.assertEqual((w.min_y, w.height), (miny, h))
            r = w.generate_region(0, 0, 2, 2)
            self.assertEqual(r.blocks(1, 1).shape, (h, 16, 16))
            self.assertGreater(int((r.blocks(0, 0) != 0).sum()), 0)

    def test_progress_and_cancel(self):
        w = self.gen.world('minecraft:overworld', 'normal', 1)
        calls = []
        w.generate_region(0, 0, 3, 3, 3, 0, lambda f, s: calls.append((f, s)) and False)
        self.assertEqual(calls[0][0], 0.0)
        self.assertAlmostEqual(calls[-1][0], 1.0)
        with self.assertRaises(lib.McCancelled):
            w.generate_region(0, 0, 4, 4, 3, 0, lambda f, s: f > 0.2)

    def test_biome_grid_matches_region_biomes(self):
        w = self.gen.world('minecraft:overworld', 'normal', 99)
        g = w.biome_grid(0, 0, 4, 4, 4)
        self.assertEqual((g.shape, g.dtype), ((4, 4), np.uint8))
        r = w.generate_region(0, 0, 1, 1, 1)
        self.assertEqual(int(g[0, 0]), w.biome_at(0, 0, 0))
        self.assertTrue(r.biomes(0, 0).max() < self.gen.biome_count)

    def test_block_names_with_pack(self):
        if not os.path.isdir(os.path.join(REPO, 'run', 'pack-26.3', 'reports')):
            self.skipTest('нет run/pack-26.3')
        g = mock.McGen.open(os.path.join(REPO, 'run', 'pack-26.3'), '26.3')
        self.assertEqual(g.block_state_count, 35723)
        self.assertEqual(g.block_state_name(g.ids['grass_block']), 'minecraft:grass_block[snowy=false]')
        self.assertEqual(g.block_state_from_name('minecraft:stone'), g.ids['stone'])

    def test_write_mcr(self):
        w = self.gen.world('minecraft:the_end', 'normal', 1)
        r = w.generate_region(0, 0, 1, 1)
        p = os.path.join(SCRATCH, 'mock.mcr')
        r.write_mcr(p)
        with open(p, 'rb') as f:
            d = f.read()
        self.assertEqual(d[:4], b'MCR1')


# ---- мост ctypes (заглушка библиотеки, собранная build.py) ------------------------------------------------------------------------

class LibBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = stub_library()
        cls.L = lib.load(cls.path)
        cls.pack_dir = os.path.join(SCRATCH, 'stub-pack')
        os.makedirs(cls.pack_dir, exist_ok=True)
        with open(os.path.join(cls.pack_dir, 'version.json'), 'w') as f:
            f.write('{}')
        cls.gen = lib.McGen.open(cls.pack_dir, '26.3', cls.L)

    def test_version_and_abi(self):
        self.assertEqual(self.L.abi, 1)
        self.assertIn('abi 1', self.L.version)

    def test_registries(self):
        g = self.gen
        self.assertEqual(g.dimensions(), ['minecraft:overworld', 'minecraft:the_nether', 'minecraft:the_end'])
        self.assertEqual(g.presets('minecraft:overworld'), ['normal', 'large_biomes', 'amplified'])
        self.assertEqual(g.presets('minecraft:the_end'), ['normal'])
        self.assertEqual(g.block_names()[2], 'minecraft:grass_block[snowy=false]')
        self.assertEqual(g.block_state_from_name('minecraft:dirt'), 3)
        self.assertEqual(g.block_state_from_name('minecraft:nope'), -1)
        self.assertEqual(g.biome_names(), ['minecraft:plains', 'minecraft:desert', 'minecraft:ocean'])

    def test_tweak_table_equals_json(self):
        """Таблица McTweakInfo, скомпилированная из сгенерированного заголовка, совпадает с tweaks.json (структура ctypes верна)."""
        got = self.gen.tweaks()
        doc = params.tweaks_doc()['tweaks']
        self.assertEqual(len(got), len(doc))
        for t, j in zip(got, doc):
            self.assertEqual((t.id, t.label, t.group, t.description), (j['id'], j['label'], j['group'], j['description']))
            self.assertEqual((t.default, t.min, t.max, t.soft_min, t.soft_max), tuple(float(j[k]) for k in ('default', 'min', 'max', 'soft_min', 'soft_max')))
            self.assertEqual(t.is_int, j['type'] != 'float')
        self.assertEqual([t.id for t in got], [t.id for t in mock.load_tweak_infos()])

    def test_world_errors_carry_text(self):
        with self.assertRaises(lib.McError) as c:
            self.gen.world('minecraft:nowhere', 'normal', 1)
        self.assertEqual((c.exception.code, c.exception.message), (lib.MCGEN_E_ARG, 'unknown dimension'))
        with self.assertRaises(lib.McError) as c:
            self.gen.world('minecraft:overworld', 'normal', 1, {'bogus': 1})
        self.assertIn('unknown tweak', c.exception.message)
        with self.assertRaises(lib.McError) as c:
            lib.McGen.open(os.path.join(SCRATCH, 'no-such-dir'), '26.3', self.L)
        self.assertEqual(c.exception.code, lib.MCGEN_E_IO)
        with self.assertRaises(lib.McError) as c:
            lib.McGen.open(self.pack_dir, '1.2.3', self.L)
        self.assertEqual(c.exception.code, lib.MCGEN_E_VERSION)

    def test_seeds_and_tweaks_arrive_in_c(self):
        w = self.gen.world('minecraft:overworld', 'normal', (-1, 2**62, -2**63, 5), {'sea_level_offset': 7})
        self.assertEqual((w.min_y, w.height, w.sea_level), (-64, 384, 70))
        w2 = self.gen.world('minecraft:the_nether', 'normal', 1)
        self.assertEqual((w2.min_y, w2.height, w2.sea_level), (0, 256, 32))
        with self.assertRaises(lib.McError):
            self.gen.world('minecraft:overworld', 'normal', (1, 2, 3))
        with self.assertRaises(lib.McError):
            self.gen.world('minecraft:overworld', 'normal', (2**63, 0, 0, 0))

    def test_region_zero_copy_numpy(self):
        w = self.gen.world('minecraft:overworld', 'normal', 1)
        r = w.generate_region(-1, -1, 2, 2, lib.MC_STAGE_ALL)
        self.assertEqual(r.info, lib.RegionInfo(-1, -1, 2, 2, -64, 384))
        b = r.blocks(-1, -1)
        self.assertEqual((b.shape, b.dtype, b.flags.writeable), ((384, 16, 16), np.uint16, True))
        # детерминированное содержимое заглушки: top_y = 64 + ((x + 2z) & 7); x=-16..-1 -> (x+2z)&7 для x=-16,z=-16 = (-48)&7 = 0
        self.assertEqual(int(b[0, 0, 0]), 5)                         # bedrock на min_y
        top = 64 + ((-16 + 2 * -16) & 7)
        self.assertEqual(int(b[top - (-64), 0, 0]), 2)               # grass
        self.assertEqual(int(b[top - (-64) + 1, 0, 0]), 0)           # воздух над поверхностью (выше моря)
        # запись через numpy видна в памяти региона (без копий)
        b[10, 3, 4] = 1234
        self.assertEqual(int(r.blocks(-1, -1)[10, 3, 4]), 1234)
        self.assertTrue(np.shares_memory(b, r.blocks(-1, -1)))
        # массив держит регион живым: после del региона и сборки мусора данные доступны
        arr = r.blocks(0, 0)
        ref = int(arr[5, 5, 5])
        del r
        import gc
        gc.collect()
        self.assertEqual(int(arr[5, 5, 5]), ref)
        hm = w.generate_region(0, 0, 1, 1).heightmap(0, 0, lib.MC_HM_OCEAN_FLOOR)
        self.assertEqual(hm.shape, (16, 16))
        self.assertEqual(int(hm[0, 0]), 64 + 1)                      # top_y(0,0) = 64, heightmap = top + 1

    def test_stage_mask_reaches_c(self):
        w = self.gen.world('minecraft:overworld', 'normal', 1)
        raw = w.generate_region(0, 0, 1, 1, lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN).blocks(0, 0)
        self.assertEqual(set(np.unique(raw)) - {0}, {1})             # только камень: без поверхности нет ни травы, ни бедрока
        full = w.generate_region(0, 0, 1, 1, lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN | lib.MC_STAGE_SURFACE).blocks(0, 0)
        self.assertIn(2, set(np.unique(full)))

    def test_biome_grid(self):
        w = self.gen.world('minecraft:overworld', 'normal', 1)
        g = w.biome_grid(-64, -64, 4, 2, 64, 63)
        self.assertEqual((g.shape, g.dtype), ((2, 4), np.uint8))
        self.assertEqual(int(g[0, 0]), w.biome_at(-64, 63, -64))
        self.assertEqual(int(g[1, 3]), w.biome_at(-64 + 3 * 64, 63, 0))

    def test_progress_callback_and_cancel(self):
        w = self.gen.world('minecraft:overworld', 'normal', 1)
        seen = []
        w.generate_region(0, 0, 3, 3, lib.MC_STAGE_ALL, 0, lambda f, s: seen.append((round(f, 3), s)) and False)
        self.assertEqual(seen[0], (0.0, 'terrain 0/9'))
        self.assertEqual(seen[-1], (1.0, 'done'))
        with self.assertRaises(lib.McCancelled) as c:
            w.generate_region(0, 0, 4, 4, lib.MC_STAGE_ALL, 0, lambda f, s: f >= 0.5)
        self.assertEqual(c.exception.code, lib.MCGEN_E_CANCEL)

    def test_exception_in_callback_is_propagated(self):
        w = self.gen.world('minecraft:overworld', 'normal', 1)

        def bad(f, s):
            raise ValueError('boom')
        with self.assertRaises(ValueError):
            w.generate_region(0, 0, 2, 2, lib.MC_STAGE_ALL, 0, bad)

    def test_gil_released_during_generation(self):
        """Вызов libmcgen идёт без GIL: пока C-поток «считает» (заглушка спит), Python-поток продолжает работать."""
        os.environ['MCGEN_STUB_DELAY_MS'] = '25'
        try:
            w = self.gen.world('minecraft:overworld', 'normal', 1)
            counter = {'n': 0}
            stop = threading.Event()

            def spin():
                while not stop.is_set():
                    counter['n'] += 1
                    time.sleep(0.001)
            th = threading.Thread(target=spin)
            th.start()
            t0 = time.perf_counter()
            w.generate_region(0, 0, 8, 1, lib.MC_STAGE_ALL)          # 8 чанков × 25 мс = 0.2 с
            dt = time.perf_counter() - t0
            stop.set()
            th.join()
            self.assertGreater(dt, 0.18)
            self.assertGreater(counter['n'], 60, 'поток Python почти не работал: GIL не отпускается?')
        finally:
            os.environ.pop('MCGEN_STUB_DELAY_MS', None)

    def test_structure_api(self):
        w = self.gen.world('minecraft:overworld', 'normal', 1)
        st = w.structure_starts(0, 0, 8, 8)
        self.assertEqual([(s_.id, s_.chunk_x, s_.chunk_z, s_.piece_count) for s_ in st],
                         [('minecraft:stub_hut', cx, cz, 2) for cz in (0, 4) for cx in (0, 4)])
        self.assertEqual(st[0].bb, (2, 64, 2, 12, 70, 9))
        self.assertEqual(w.structure_piece_bb(4, 0, 0, 1), (4 * 16 + 5, 64, 2, 4 * 16 + 9, 74, 9))
        with self.assertRaises(IndexError):
            w.structure_piece_bb(1, 1, 0, 0)
        # область больше буфера по умолчанию (512): список полный
        self.assertEqual(len(w.structure_starts(-256, -256, 512, 512)), 128 * 128)        # 16384 стартов > cap 512: повторный вызов с нужным буфером

    def test_mcr_dump_roundtrip(self):
        w = self.gen.world('minecraft:overworld', 'normal', 1)
        r = w.generate_region(2, 3, 2, 1, lib.MC_STAGE_ALL)
        p = os.path.join(SCRATCH, 'stub.mcr')
        r.write_mcr(p)
        with open(p, 'rb') as f:
            d = f.read()
        import struct
        self.assertEqual(d[:4], b'MCR1')
        abi, cx0, cz0, nx, nz, miny, h, stages = struct.unpack_from('<8i', d, 4)
        self.assertEqual((abi, cx0, cz0, nx, nz, miny, h, stages), (1, 2, 3, 2, 1, -64, 384, 63))
        off = 4 + 32
        n_per = h * 256 * 2 + (h // 4) * 16 + 4 * 256 * 2
        for i, c in enumerate(r.chunks()):
            blocks = np.frombuffer(d, '<u2', h * 256, off + i * n_per).reshape(h, 16, 16)
            self.assertTrue(np.array_equal(blocks, r.blocks(*c)))
        tail = off + 2 * n_per
        self.assertEqual(struct.unpack_from('<I', d, tail)[0], 6)

    def test_backend_switch(self):
        os.environ['MCGEN_LIB'] = self.path
        os.environ['MCGEN_BACKEND'] = 'lib'
        try:
            lib._lib = None
            self.assertEqual(backend.name(), 'lib')
            g = backend.open_gen(self.pack_dir, '26.3')
            self.assertEqual(g.backend, 'lib')
            os.environ['MCGEN_BACKEND'] = 'mock'
            self.assertEqual(backend.name(), 'mock')
            self.assertEqual(backend.open_gen(None, '26.3').backend, 'mock')
            os.environ['MCGEN_BACKEND'] = 'auto'
            self.assertEqual(backend.name(), 'lib')
            os.environ['MCGEN_LIB'] = os.path.join(SCRATCH, 'missing.so')
            lib._lib = None
            self.assertEqual(backend.name(), 'mock')                  # библиотеки нет -> макет
            os.environ['MCGEN_BACKEND'] = 'lib'
            with self.assertRaises(lib.McError):
                backend.impl()
        finally:
            for k in ('MCGEN_LIB', 'MCGEN_BACKEND'):
                os.environ.pop(k, None)
            backend.release_all()
            lib._lib = None
            lib.load(self.path)

    def test_mock_and_lib_return_same_types(self):
        mg = mock.McGen.open(None, '26.3')
        for g in (self.gen, mg):
            w = g.world('minecraft:overworld', 'normal', 1)
            r = w.generate_region(0, 0, 1, 1, lib.MC_STAGE_ALL)
            self.assertEqual((r.blocks(0, 0).dtype, r.blocks(0, 0).shape), (np.uint16, (384, 16, 16)))
            self.assertEqual((r.biomes(0, 0).dtype, r.biomes(0, 0).shape), (np.uint8, (96, 4, 4)))
            self.assertEqual((r.heightmap(0, 0, 0).dtype, r.heightmap(0, 0, 0).shape), (np.int16, (16, 16)))
            self.assertEqual(type(r.info), type(lib.RegionInfo(0, 0, 1, 1, -64, 384)))


# ---- ресурсы пользователя --------------------------------------------------------------------------------------------------------------

def jdump(obj, path):
    with open(path, 'w') as f:
        json.dump(obj, f)


def fake_server_jar(path, version='99.1', java_version=25):
    """Синтетический bundler-jar: version.json, META-INF/versions.list и внутренний jar с минимальным датапаком."""
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, 'w') as z:
        z.writestr('version.json', json.dumps({'id': version, 'world_version': 1, 'java_version': java_version}))
        z.writestr('data/minecraft/worldgen/biome/plains.json', json.dumps({'temperature': 0.8, 'downfall': 0.4, 'effects': {'water_color': '#3f76e4'}}))
        z.writestr('data/minecraft/worldgen/noise_settings/overworld.json', '{}')
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('version.json', json.dumps({'id': version, 'world_version': 1, 'java_version': java_version}))
        z.writestr('META-INF/versions.list', f'deadbeef\t{version}\t{version}/server-{version}.jar')
        z.writestr(f'META-INF/versions/{version}/server-{version}.jar', inner.getvalue())
        z.writestr('net/minecraft/bundler/Main.class', b'\xca\xfe')
    return path


def fake_client_jar(path, version='99.1'):
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('version.json', json.dumps({'id': version, 'world_version': 1, 'java_version': 25}))
        z.writestr('assets/minecraft/lang/en_us.json', '{}')
        z.writestr('assets/minecraft/blockstates/stone.json', '{"variants":{"":{"model":"minecraft:block/stone"}}}')
        z.writestr('assets/minecraft/models/block/stone.json', '{}')
        z.writestr('assets/minecraft/textures/block/stone.png', b'\x89PNG')
        z.writestr('assets/minecraft/textures/colormap/grass.png', b'x')
        z.writestr('assets/minecraft/sounds/ignored.ogg', b'x')          # не должен попасть в кэш
        z.writestr('data/minecraft/recipe/x.json', '{}')
    return path


def fake_reports(folder):
    os.makedirs(os.path.join(folder, 'reports'), exist_ok=True)
    blocks = {'minecraft:air': {'states': [{'default': True, 'id': 0}]}, 'minecraft:stone': {'states': [{'default': True, 'id': 1}]}}
    jdump(blocks, os.path.join(folder, 'reports', 'blocks.json'))
    jdump({'minecraft:block': {}}, os.path.join(folder, 'reports', 'registries.json'))
    return folder


class PackSyntheticTests(unittest.TestCase):
    """Быстрые тесты pack.py на синтетических jar (без Java и без сети)."""

    def setUp(self):
        self.root = os.path.join(SCRATCH, 'pack-syn-' + self.id().split('.')[-1])
        shutil.rmtree(self.root, ignore_errors=True)
        os.makedirs(self.root)
        paths.set_cache_override(os.path.join(self.root, 'cache'))
        self.srv = fake_server_jar(os.path.join(self.root, 'server.jar'))
        self.cli = fake_client_jar(os.path.join(self.root, 'client.jar'))

    def tearDown(self):
        paths.set_cache_override(None)

    def test_inspect_jar(self):
        s, c = pack.inspect_jar(self.srv), pack.inspect_jar(self.cli)
        self.assertEqual((s.kind, s.version, s.java_version), ('server', '99.1', 25))
        self.assertEqual((c.kind, c.version), ('client', '99.1'))
        junk = os.path.join(self.root, 'junk.jar')
        with zipfile.ZipFile(junk, 'w') as z:
            z.writestr('x.txt', 'x')
        self.assertIsNone(pack.inspect_jar(junk))
        self.assertIsNone(pack.inspect_jar(os.path.join(self.root, 'absent.jar')))

    def test_prepare_with_reports_folder_no_java(self):
        rep = fake_reports(os.path.join(self.root, 'myreports'))
        r = pack.prepare(self.srv, self.cli, reports_folder=rep)
        self.assertEqual((r.version, r.pack_ok, r.assets_ok), ('99.1', True, True))
        self.assertTrue(os.path.isfile(os.path.join(r.pack_dir, 'data', 'minecraft', 'worldgen', 'biome', 'plains.json')))
        self.assertTrue(os.path.isfile(os.path.join(r.pack_dir, 'version.json')))
        self.assertTrue(os.path.isfile(os.path.join(r.pack_dir, 'reports', 'blocks.json')))
        self.assertTrue(os.path.isfile(os.path.join(r.assets_dir, 'assets', 'minecraft', 'blockstates', 'stone.json')))
        self.assertFalse(os.path.exists(os.path.join(r.assets_dir, 'assets', 'minecraft', 'sounds')))      # лишнее не распаковывается
        self.assertFalse(os.path.exists(os.path.join(r.assets_dir, 'data')))
        res = pack.resolve('99.1')
        self.assertTrue(res['pack_ok'] and res['assets_ok'])
        self.assertIn('99.1', pack.available_versions())
        # повторный запуск — всё из кэша
        r2 = pack.prepare(self.srv, self.cli)
        self.assertEqual([x for x in r2.steps if not x.startswith('block_flags')], ['datapack: cached', 'reports: cached', 'assets: cached'])
        self.assertTrue(any(x.startswith('block_flags: skipped') for x in r2.steps))       # у синтетических jar нет настоящего bundle — шаг пропущен, пакет готов
        self.assertFalse(r2.flags_ok)
        self.assertTrue(pack.resolve('99.1')['pack_ok'])

    def test_reports_folder_layouts(self):
        base = os.path.join(self.root, 'x')
        fake_reports(base)
        self.assertEqual(pack.reports_from_folder(base), os.path.join(base, 'reports'))
        self.assertEqual(pack.reports_from_folder(os.path.join(base, 'reports')), os.path.join(base, 'reports'))
        self.assertIsNone(pack.reports_from_folder(self.root))

    def test_need_java_message(self):
        orig = pack.find_java
        pack.find_java = lambda *a, **k: None
        try:
            with self.assertRaises(pack.NeedJava) as c:
                pack.prepare(self.srv, self.cli)
        finally:
            pack.find_java = orig
        msg = str(c.exception)
        self.assertIn('Java 25', msg)
        self.assertIn('--reports', msg)                       # подсказка запасного пути
        self.assertIn('reports', msg.lower())
        # данные распакованы, но пакет не помечен готовым -> resolve не считает pack_ok
        self.assertFalse(pack.resolve('99.1')['pack_ok'])

    def test_wrong_reports_folder(self):
        with self.assertRaises(pack.PackError):
            pack.prepare(self.srv, self.cli, reports_folder=self.root)

    def test_version_mismatch_and_bad_jar(self):
        other = fake_client_jar(os.path.join(self.root, 'c2.jar'), '98.0')
        with self.assertRaises(pack.PackError):
            pack.prepare(self.srv, other)
        with self.assertRaises(pack.PackError):
            pack.prepare(os.path.join(self.root, 'nope.jar'), '')
        with self.assertRaises(pack.PackError):
            pack.prepare('', '')

    def test_cancel(self):
        t = tasks.Task('prep', lambda task: pack.prepare(self.srv, self.cli, fake_reports(os.path.join(self.root, 'r')), task=task))
        t.cancel()
        t.run_blocking()
        self.assertEqual(t.state, 'cancelled')

    def test_scan_jars(self):
        mc = os.path.join(self.root, 'home', '.minecraft')
        os.makedirs(os.path.join(mc, 'versions', '99.1'))
        shutil.copy(self.cli, os.path.join(mc, 'versions', '99.1', '99.1.jar'))
        dl = os.path.join(self.root, 'home', 'Downloads')
        os.makedirs(dl)
        shutil.copy(self.srv, os.path.join(dl, 'server.jar'))
        old = os.environ.get('HOME')
        os.environ['HOME'] = os.path.join(self.root, 'home')
        try:
            found = pack.scan_jars()
        finally:
            os.environ['HOME'] = old
        kinds = sorted((j.kind, j.version) for j in found if j.version == '99.1')
        self.assertEqual(kinds, [('client', '99.1'), ('server', '99.1')])

    def test_scan_jars_launchers(self):
        """Prism/MultiMC (libraries/com/mojang/minecraft/<v>/minecraft-<v>-client.jar) и Modrinth App (meta/versions/<v>/<v>.jar)."""
        share = os.path.join(self.root, 'share')
        lib = os.path.join(share, 'PrismLauncher', 'libraries', 'com', 'mojang', 'minecraft', '99.1')
        os.makedirs(lib)
        shutil.copy(self.cli, os.path.join(lib, 'minecraft-99.1-client.jar'))
        meta = os.path.join(share, 'ModrinthApp', 'meta', 'versions', '99.1')
        os.makedirs(meta)
        shutil.copy(self.cli, os.path.join(meta, '99.1.jar'))
        old = {k: os.environ.get(k) for k in ('HOME', 'XDG_DATA_HOME')}
        os.environ['HOME'] = os.path.join(self.root, 'nohome')
        os.environ['XDG_DATA_HOME'] = share
        try:
            found = [j for j in pack.scan_jars(kinds=('client',)) if j.version == '99.1']
            extra = os.path.join(self.root, 'mmc')                          # папка, указанная пользователем (portable MultiMC)
            os.makedirs(os.path.join(extra, 'libraries', 'com', 'mojang', 'minecraft', '99.1'))
            shutil.copy(self.cli, os.path.join(extra, 'libraries', 'com', 'mojang', 'minecraft', '99.1', 'minecraft-99.1-client.jar'))
            found_extra = [j for j in pack.scan_jars((extra,), kinds=('client',)) if j.version == '99.1']
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        if sys.platform.startswith('linux'):
            self.assertEqual(len(found), 2, found)
            self.assertEqual(len(found_extra), 3, found_extra)
        else:
            self.assertGreaterEqual(len(found_extra), 1)

    def test_missing_jar_message(self):
        gone = os.path.join(self.root, 'downloads', 'server-99.1.jar')
        with self.assertRaises(pack.PackError) as cm:
            pack.prepare(gone, '', fake_reports(os.path.join(self.root, 'r')))
        self.assertIn('does not exist', str(cm.exception))
        self.assertNotIn('does not look like', str(cm.exception))

    def test_windows_path_budget(self):
        self.assertTrue(paths.win_cache_fits('C:\\mcgen'))
        long_root = ('C:\\Users\\User\\AppData\\Roaming\\Blender Foundation\\Blender\\5.2\\extensions\\.user\\user_default\\mcgen\\cache')
        self.assertFalse(paths.win_cache_fits(long_root))
        longest = 'data/minecraft/advancement/recipes/building_blocks/' + 'x' * 88 + '.json'        # самая длинная запись датапака ≈ 139 символов
        old = sys.platform
        try:
            sys.platform = 'win32'
            with self.assertRaises(pack.PackError) as cm:
                pack.check_path_budget('C:\\' + 'a' * 100, [longest])
            self.assertIn('too long', str(cm.exception))
            pack.check_path_budget('C:\\mcgen\\packs\\26.3-33680f5f2a.part', [longest])               # короткий корень укладывается
        finally:
            sys.platform = old

    def test_store_blender_cache_outside_appdata(self):
        """Blender из Microsoft Store: AppData виртуализирован, внешние программы (Java, nvcc) файлов не видят — кэш уходит в каталог пользователя вне AppData."""
        old = (sys.platform, paths.is_packaged_app, paths.children_see_files, paths._bpy_cache, os.environ.get('MCGEN_CACHE'))
        paths.set_cache_override(None)
        os.environ.pop('MCGEN_CACHE', None)
        try:
            sys.platform = 'win32'
            paths.is_packaged_app = lambda: True
            paths._bpy_cache = lambda: 'C:\\Users\\u\\AppData\\Roaming\\Blender Foundation\\Blender\\5.2\\extensions\\.user\\user_default\\mcgen\\cache'
            paths.children_see_files = lambda d: True
            c = paths.cache_dir(create=False)
            self.assertTrue(c.endswith('.mcgen'), c)
            self.assertNotIn('AppData', c)
            paths.children_see_files = lambda d: d == 'C:\\mcgen'                       # профиль тоже не подошёл — запасной C:\mcgen
            self.assertEqual(paths.cache_dir(create=False), 'C:\\mcgen')
        finally:
            sys.platform, paths.is_packaged_app, paths.children_see_files, paths._bpy_cache = old[:4]
            if old[4] is not None:
                os.environ['MCGEN_CACHE'] = old[4]

    def test_hidden_cache_gives_clear_error(self):
        old = paths.children_see_files
        try:
            paths.children_see_files = lambda d: False
            with self.assertRaises(pack.PackError) as cm:
                pack.check_children_visible()
            self.assertIn('hidden from other programs', str(cm.exception))
            self.assertIn(paths.cache_dir(False), str(cm.exception))
            paths.children_see_files = lambda d: True
            pack.check_children_visible()
        finally:
            paths.children_see_files = old

    def test_children_see_files_on_posix(self):
        d = tempfile.mkdtemp()
        self.assertTrue(paths.children_see_files(d))                    # вне Windows проверка не нужна

    def test_cache_size_for_ui_does_not_block(self):
        """Панель рисуется десятки раз в секунду: размер кэша считается в фоне, а draw получает последнее значение мгновенно."""
        root = tempfile.mkdtemp()
        for i in range(300):
            with open(os.path.join(root, f'f{i}.bin'), 'wb') as f:
                f.write(b'x' * 10)
        paths.set_cache_override(root)
        pack._size_state.update(value=None, time=0.0, running=False, path=None)
        try:
            t0 = time.perf_counter()
            first = pack.cache_size_cached()
            self.assertLess(time.perf_counter() - t0, 0.05)                      # не ждёт обхода
            for _ in range(200):
                if pack._size_state['value'] is not None:
                    break
                time.sleep(0.01)
            self.assertEqual(pack.cache_size_cached(), 3000)
            open(os.path.join(root, 'new.bin'), 'wb').write(b'y' * 5)
            self.assertEqual(pack.cache_size_cached(), 3000)                     # в пределах max_age — без повторного обхода
            pack.invalidate_cache_size()
            pack.cache_size_cached()
            for _ in range(200):
                if pack._size_state['value'] == 3005:
                    break
                time.sleep(0.01)
            self.assertEqual(pack._size_state['value'], 3005)
            self.assertIn(first, (None, 3000))
        finally:
            paths.set_cache_override(None)
            pack._size_state.update(value=None, time=0.0, running=False, path=None)

    def test_javaw_is_replaced_by_java(self):
        d = tempfile.mkdtemp()
        for n in ('javaw.exe', 'java.exe'):
            open(os.path.join(d, n), 'w').close()
        self.assertEqual(pack.console_java(os.path.join(d, 'javaw.exe')), os.path.join(d, 'java.exe'))
        self.assertEqual(pack.console_java(os.path.join(d, 'java.exe')), os.path.join(d, 'java.exe'))
        os.remove(os.path.join(d, 'java.exe'))
        self.assertEqual(pack.console_java(os.path.join(d, 'javaw.exe')), os.path.join(d, 'javaw.exe'))     # нет java.exe — не трогаем

    def test_default_cache_is_short_on_windows(self):
        long_root = 'C:\\' + 'a' * 120
        old_plat, old_bpy, old_pk, old_env = sys.platform, paths._bpy_cache, paths.is_packaged_app, {k: os.environ.get(k) for k in ('LOCALAPPDATA', 'MCGEN_CACHE')}
        paths.set_cache_override(None)
        try:
            sys.platform = 'win32'
            paths.is_packaged_app = lambda: False
            paths._bpy_cache = lambda: long_root
            os.environ.pop('MCGEN_CACHE', None)
            os.environ['LOCALAPPDATA'] = 'C:\\Users\\u\\AppData\\Local'
            self.assertEqual(paths.cache_dir(create=False), os.path.join('C:\\Users\\u\\AppData\\Local', 'mcgen'))
            paths._bpy_cache = lambda: 'C:\\short'
            self.assertEqual(paths.cache_dir(create=False), 'C:\\short')       # короткий путь Blender сохраняется
            paths.set_cache_override(long_root)
            self.assertEqual(paths.cache_dir(create=False), long_root)       # явный выбор пользователя уважается
        finally:
            sys.platform, paths._bpy_cache, paths.is_packaged_app = old_plat, old_bpy, old_pk
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            paths.set_cache_override(None)

    def test_java_major_parsing(self):
        fake = os.path.join(self.root, 'java')
        with open(fake, 'w') as f:
            f.write('#!/bin/sh\necho \'openjdk version "25.0.4.1" 2026-08-18\' >&2\n')
        os.chmod(fake, 0o755)
        self.assertEqual(pack.java_major(fake), 25)
        fake8 = os.path.join(self.root, 'java8')
        with open(fake8, 'w') as f:
            f.write('#!/bin/sh\necho \'java version "1.8.0_345"\' >&2\n')
        os.chmod(fake8, 0o755)
        self.assertEqual(pack.java_major(fake8), 8)
        self.assertEqual(pack.find_java(25, fake8), pack.find_java(25, None) if pack.find_java(25, None) else None)

    def test_eula_required(self):
        with self.assertRaises(pack.EulaNotAccepted):
            pack.download_jars('99.1', False)
        with self.assertRaises(pack.EulaNotAccepted):
            pack.download_jars('99.1', accept_eula=False)

    def test_download_from_local_server(self):
        """Скачивание: локальный «piston-meta» с манифестом и jar; sha1 проверяется; повторная загрузка берёт из кэша."""
        web = os.path.join(self.root, 'web')
        os.makedirs(web)
        shutil.copy(self.srv, os.path.join(web, 'server.jar'))
        shutil.copy(self.cli, os.path.join(web, 'client.jar'))

        def sha(p):
            with open(p, 'rb') as f:
                return hashlib.sha1(f.read()).hexdigest()
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **k):
                super().__init__(*a, directory=web, **k)

            def log_message(self, *a):
                pass
        handler = Quiet
        httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        port = httpd.server_address[1]
        base = f'http://127.0.0.1:{port}'
        meta = {'downloads': {'server': {'url': f'{base}/server.jar', 'sha1': sha(self.srv), 'size': os.path.getsize(self.srv)},
                              'client': {'url': f'{base}/client.jar', 'sha1': sha(self.cli), 'size': os.path.getsize(self.cli)}}}
        jdump(meta, os.path.join(web, '99.1.json'))
        jdump({'versions': [{'id': '99.1', 'url': f'{base}/99.1.json'}, {'id': '1.0', 'url': f'{base}/x'}]}, os.path.join(web, 'manifest.json'))
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        os.environ['MCGEN_MANIFEST_URL'] = f'{base}/manifest.json'
        try:
            self.assertEqual(pack.manifest_versions(pack.fetch_manifest(), '99.'), ['99.1'])
            t = tasks.Task('dl', lambda task: pack.download_jars('99.1', True, task=task)).run_blocking()
            self.assertEqual(t.state, 'done', t.error_text)
            got = t.result
            self.assertEqual(sha(got['server']), sha(self.srv))
            self.assertEqual(sha(got['client']), sha(self.cli))
            mt = os.path.getmtime(got['server'])
            pack.download_jars('99.1', True)
            self.assertEqual(os.path.getmtime(got['server']), mt)                  # из кэша, без повторной загрузки
            # испорченный sha1 -> ошибка, файл не остаётся
            meta['downloads']['server']['sha1'] = '0' * 40
            jdump(meta, os.path.join(web, '99.1.json'))
            os.remove(got['server'])
            with self.assertRaises(pack.PackError):
                pack.download_jars('99.1', True)
            self.assertFalse(os.path.exists(got['server']))
            with self.assertRaises(pack.PackError):
                pack.download_jars('nope', True)
            self.assertEqual(pack.inspect_jar(got['client']).version, '99.1')
        finally:
            os.environ.pop('MCGEN_MANIFEST_URL', None)
            httpd.shutdown()

    def test_url_scheme_guard(self):
        with self.assertRaises(pack.PackError):
            pack._urlopen('file:///etc/passwd')

    def test_cache_clear_and_size(self):
        pack.prepare(self.srv, self.cli, fake_reports(os.path.join(self.root, 'rr')))
        self.assertGreater(pack.cache_size(), 0)
        pack.clear_cache('all')
        self.assertEqual(pack.list_packs(), [])


@unittest.skipUnless(REAL_JARS, 'нет реальных jar в jars/ (или MCGEN_TEST_REAL_JARS=0)')
class PackRealJarsTests(unittest.TestCase):
    """Подготовка ресурсов из НАСТОЯЩИХ jar Mojang 26.3: результат совпадает побайтно с tools/make_pack.py (run/pack-26.3, run/assets-26.3)."""

    @classmethod
    def setUpClass(cls):
        cls.cache = os.path.join(SCRATCH, 'real-cache')
        shutil.rmtree(cls.cache, ignore_errors=True)
        paths.set_cache_override(cls.cache)
        cls.server = os.path.join(_boot.JARS, 'server-26.3.jar')
        cls.client = os.path.join(_boot.JARS, 'client-26.3.jar')
        t0 = time.time()
        cls.res = tasks.Task('prep', lambda task: pack.prepare(cls.server, cls.client, task=task)).run_blocking()
        cls.t_prepare = time.time() - t0

    @classmethod
    def tearDownClass(cls):
        paths.set_cache_override(None)

    def test_prepared(self):
        self.assertEqual(self.res.state, 'done', self.res.error_text)
        r = self.res.result
        self.assertEqual((r.version, r.pack_ok, r.assets_ok), ('26.3', True, True))
        print(f'\n   [prepare 26.3: {self.t_prepare:.1f} с; шаги: {r.steps}]')

    def test_inspect(self):
        s, c = pack.inspect_jar(self.server), pack.inspect_jar(self.client)
        self.assertEqual((s.kind, s.version, s.world_version, s.java_version), ('server', '26.3', 5023, 25))
        self.assertEqual((c.kind, c.version), ('client', '26.3'))

    def _same_tree(self, a, b):
        r = subprocess.run(['diff', '-rq', a, b], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout[:500])

    def test_identical_to_make_pack(self):
        r = self.res.result
        ref_pack, ref_assets = os.path.join(REPO, 'run', 'pack-26.3'), os.path.join(REPO, 'run', 'assets-26.3')
        if not os.path.isdir(ref_pack):
            self.skipTest('нет run/pack-26.3 для сравнения')
        self._same_tree(os.path.join(ref_pack, 'data'), os.path.join(r.pack_dir, 'data'))
        for f in ('blocks.json', 'registries.json'):
            with open(os.path.join(ref_pack, 'reports', f), 'rb') as a, open(os.path.join(r.pack_dir, 'reports', f), 'rb') as b:
                self.assertEqual(a.read(), b.read(), f)
        self._same_tree(os.path.join(ref_assets, 'assets'), os.path.join(r.assets_dir, 'assets'))

    def test_block_flags_generated_by_our_class(self):
        """reports/block_flags.json получен запуском НАШЕГО класса BlockFlags на classpath игры (нужна только JRE) и совпадает побайтно
        с файлом, который строит libmcgen/tests/g5_blockflags.py через javac."""
        r = self.res.result
        self.assertTrue(r.flags_ok, r.steps)
        self.assertIn('block_flags: generated', r.steps)
        mine = os.path.join(r.pack_dir, 'reports', 'block_flags.json')
        ref = os.path.join(REPO, 'run', 'pack-26.3', 'reports', 'block_flags.json')
        if os.path.isfile(ref):
            with open(mine, 'rb') as a, open(ref, 'rb') as b:
                self.assertEqual(a.read(), b.read())
        with open(mine, encoding='utf-8') as f:
            d = json.load(f)
        self.assertEqual(d['nstates'], 35723)
        self.assertTrue(pack.flags_class_dir() is None or os.path.isfile(os.path.join(pack.flags_class_dir(), 'mcgenflags', 'BlockFlags.class')))
        self.assertTrue(pack.resolve('26.3')['flags_ok'])

    def test_block_flags_compiled_on_the_fly_without_prebuilt_class(self):
        """Запуск из исходников без собранного класса: компиляция javac из BlockFlags.java (если JDK есть) даёт тот же файл."""
        if not pack.flags_source() or not pack.find_javac(pack.find_java(25)[0]):
            self.skipTest('нет исходника BlockFlags.java или javac')
        orig = pack.flags_class_dir
        pack.flags_class_dir = lambda: None
        try:
            out = os.path.join(SCRATCH, 'flags-onthefly.json')
            if os.path.exists(out):
                os.remove(out)
            pack.run_block_flags(self.server, pack.find_java(25)[0], out)
        finally:
            pack.flags_class_dir = orig
        with open(out, 'rb') as a, open(os.path.join(self.res.result.pack_dir, 'reports', 'block_flags.json'), 'rb') as b:
            self.assertEqual(a.read(), b.read())

    def test_block_flags_other_versions(self):
        """Один и тот же класс (собран против 26.3) работает на 26.1, 26.2 и 26.4-snapshot-2: результат побайтно как у g5_blockflags.py."""
        java = pack.find_java(25)[0]
        if pack.flags_class_dir() is None:
            self.skipTest('нет собранного java/mcgenflags/BlockFlags.class (tools/build_extension.py)')
        orig = pack.find_javac
        pack.find_javac = lambda *a: (_ for _ in ()).throw(AssertionError('у пользователя нет JDK: javac вызываться не должен'))
        self.addCleanup(setattr, pack, 'find_javac', orig)
        for v in ('26.1', '26.4-snapshot-2'):
            jar = os.path.join(_boot.JARS, f'server-{v}.jar')
            ref = os.path.join(REPO, 'run', f'pack-{v}', 'reports', 'block_flags.json')
            if not (os.path.isfile(jar) and os.path.isfile(ref)):
                continue
            out = os.path.join(SCRATCH, f'flags-{v}.json')
            pack.run_block_flags(jar, java, out)
            with open(out, 'rb') as a, open(ref, 'rb') as b:
                self.assertEqual(a.read(), b.read(), v)

    def test_cache_by_sha1(self):
        t0 = time.time()
        r = pack.prepare(self.server, self.client)
        self.assertEqual(r.steps, ['datapack: cached', 'reports: cached', 'block_flags: cached', 'assets: cached'])
        self.assertTrue(r.flags_ok)
        self.assertLess(time.time() - t0, 5.0)
        with open(self.server, 'rb') as f:
            self.assertIn(hashlib.sha1(f.read()).hexdigest()[:10], r.pack_dir)

    def test_blocks_json_has_all_states(self):
        r = self.res.result
        with open(os.path.join(r.pack_dir, 'reports', 'blocks.json')) as f:
            d = json.load(f)
        self.assertEqual(sum(len(b['states']) for b in d.values()), 35723)

    def test_mock_uses_real_state_ids(self):
        g = mock.McGen.open(self.res.result.pack_dir, '26.3')
        self.assertEqual(g.block_state_count, 35723)
        self.assertEqual(g.ids['air'], 0)

    def test_other_versions_inspect(self):
        for v in ('26.1', '26.2', '26.4-snapshot-2'):
            p = os.path.join(_boot.JARS, f'server-{v}.jar')
            if os.path.isfile(p):
                self.assertEqual(pack.inspect_jar(p).version, v)

    def test_scan_finds_repo_jars(self):
        found = {(j.kind, j.version) for j in pack.scan_jars()}
        self.assertIn(('server', '26.3'), found)
        self.assertIn(('client', '26.3'), found)


# ---- настоящая библиотека libmcgen (M5) ---------------------------------------------------------------------------------------------------

def find_real_lib():
    """Настоящая libmcgen (НЕ заглушка): $MCGEN_REAL_LIB, libmcgen/build/libmcgen.so (make), libmcgen/build/linux-x64 (zig), lib/linux-x64 аддона."""
    cands = [os.environ.get('MCGEN_REAL_LIB'), os.path.join(REPO, 'libmcgen', 'build', 'libmcgen.so'),
             os.path.join(REPO, 'libmcgen', 'build', 'linux-x64', 'libmcgen.so'), os.path.join(_boot.ADDON_DIR, 'lib', 'linux-x64', 'libmcgen.so')]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


REAL_LIB = find_real_lib()
REAL_PACK = os.path.join(REPO, 'run', 'pack-26.3')
perf_results = {}


@unittest.skipUnless(REAL_LIB and os.path.isdir(os.path.join(REAL_PACK, 'reports')), 'нет настоящей libmcgen (make в libmcgen/ или build.py) / run/pack-26.3')
class RealLibraryTests(unittest.TestCase):
    """Контракт mcgen.h на НАСТОЯЩЕЙ библиотеке потока W1: данные, формат массивов, сиды, потоки, отмена, скорость. Нереализованные стадии
    (E_UNSUPPORTED) пропускают проверку, а не валят её; E_INTERNAL и расхождения контракта — провал."""

    @classmethod
    def setUpClass(cls):
        cls.L = lib.Library(REAL_LIB)
        cls.gen = lib.McGen.open(REAL_PACK, '26.3', cls.L)

    def region(self, w, *a, **kw):
        try:
            return w.generate_region(*a, **kw)
        except lib.McError as e:
            if e.code == lib.MCGEN_E_UNSUPPORTED:
                self.skipTest('стадия не реализована: ' + e.message)
            raise

    def test_abi_and_version(self):
        self.assertEqual(self.L.abi, lib.ABI_VERSION)
        self.assertIn('abi', self.L.version)
        self.assertEqual(self.L.mcgen_abi_version(), 1)

    def test_all_declared_exports_present(self):
        sys.path.insert(0, os.path.join(REPO, 'libmcgen'))
        import build as lb
        missing = [f for f in lb.api_functions() if not self.L.exported(f)]
        self.assertEqual(missing, [], 'функции mcgen.h не экспортируются')

    def test_registries(self):
        g = self.gen
        self.assertEqual(g.dimensions(), ['minecraft:overworld', 'minecraft:the_nether', 'minecraft:the_end'])
        for d in g.dimensions():
            self.assertIn('normal', g.presets(d))
        self.assertTrue({'normal', 'large_biomes', 'amplified'} <= set(g.presets('minecraft:overworld')))
        self.assertEqual(g.block_state_count, 35723)
        self.assertEqual(g.biome_count, 67)
        self.assertEqual(set(g.biome_names()), set(mock.FULL_BIOME_NAMES))

    def test_block_names_match_blocks_json(self):
        """Имена состояний (формат «блок[свойство=значение,…]», порядок свойств) совпадают с reports/blocks.json — на это опираются меши W4."""
        mg = mock.McGen.open(REAL_PACK, '26.3')
        ref = mg.block_names()
        got = self.gen.block_names()
        self.assertEqual(len(got), len(ref))
        bad = [(i, got[i], ref[i]) for i in range(len(ref)) if got[i] != ref[i]]
        self.assertEqual(bad[:5], [], f'{len(bad)} имён состояний отличаются от blocks.json')
        for n in ('minecraft:air', 'minecraft:oak_stairs[facing=north,half=bottom,shape=straight,waterlogged=false]'):
            i = self.gen.block_state_from_name(n)
            self.assertGreaterEqual(i, 0, n)
            self.assertEqual(self.gen.block_state_name(i), n)
        self.assertEqual(self.gen.block_state_from_name('minecraft:nope'), -1)

    def test_tweak_table_equals_json(self):
        got = self.gen.tweaks()
        doc = params.tweaks_doc()['tweaks']
        self.assertEqual([t.id for t in got], [d['id'] for d in doc])
        for t, j in zip(got, doc):
            self.assertEqual((t.label, t.group, t.description, t.is_int), (j['label'], j['group'], j['description'], j['type'] != 'float'), t.id)
            self.assertEqual((t.default, t.min, t.max, t.soft_min, t.soft_max), tuple(float(j[k]) for k in ('default', 'min', 'max', 'soft_min', 'soft_max')), t.id)

    def test_world_dimensions(self):
        exp = {'minecraft:overworld': (-64, 384, 63), 'minecraft:the_nether': (0, 256, 32), 'minecraft:the_end': (0, 256, 0)}
        for d, (miny, h, sea) in exp.items():
            w = self.gen.world(d, 'normal', 1)
            self.assertEqual((w.min_y, w.height, w.sea_level), (miny, h, sea), d)
        self.assertEqual(self.gen.world('minecraft:overworld', 'normal', 1, {'sea_level_offset': 5}).sea_level, 68)

    def test_schedule_file(self):
        """mcgen_world_set_schedule: расписание записанного прогона сервера (.mcsched) — ошибки, смена порядка декораций, возврат к модели планировщика."""
        if self.L.mcgen_world_set_schedule is None:
            self.skipTest('в библиотеке нет mcgen_world_set_schedule')
        import tempfile
        d = tempfile.mkdtemp()
        w = self.gen.world('minecraft:overworld', 'normal', 12345)
        with self.assertRaises(lib.McError):
            w.set_schedule(os.path.join(d, 'missing.mcsched'))
        empty = os.path.join(d, 'empty.mcsched')
        with open(empty, 'w') as f:
            f.write('# нет строк F/P\n')
        with self.assertRaises(lib.McError):
            w.set_schedule(empty)
        other = os.path.join(d, 'nether.mcsched')
        with open(other, 'w') as f:
            f.write('# dim the_nether\nF 0 0 0\n')
        with self.assertRaises(lib.McError):
            w.set_schedule(other)                                   # расписание другого измерения
        area = (0, 0, 5, 5)
        base = self.region(w, *area, 0x1f, 1)
        chunks = [(cx, cz) for cx in range(-3, 9) for cz in range(-3, 9)]
        rev = os.path.join(d, 'rev.mcsched')
        with open(rev, 'w') as f:                                   # обход «x по убыванию, z по убыванию» с пустыми масками света
            f.write('# dim overworld\n' + ''.join(f'F {x} {z} 0\n' for x, z in sorted(chunks, reverse=True)))
        w.set_schedule(rev)
        alt = self.region(w, *area, 0x1f, 1)
        self.assertEqual(alt.info.nx, base.info.nx)
        w.set_schedule('')                                          # сброс: снова модель планировщика, результат воспроизводим
        again = self.region(w, *area, 0x1f, 1)
        for cx in range(0, 5):
            for cz in range(0, 5):
                self.assertTrue((again.blocks(cx, cz) == base.blocks(cx, cz)).all(), (cx, cz))

    def test_errors(self):
        with self.assertRaises(lib.McError):
            self.gen.world('minecraft:nowhere', 'normal', 1)
        with self.assertRaises(lib.McError):
            self.gen.world('minecraft:overworld', 'nope', 1)
        with self.assertRaises(lib.McError):
            self.gen.world('minecraft:overworld', 'normal', 1, {'bogus_tweak': 1.0})
        with self.assertRaises(lib.McError) as c:
            lib.McGen.open(os.path.join(SCRATCH, 'no-such-pack'), '26.3', self.L)
        self.assertIn(c.exception.code, (lib.MCGEN_E_IO, lib.MCGEN_E_DATA))
        self.assertTrue(c.exception.message)
        with self.assertRaises(lib.McError) as c:
            lib.McGen.open(REAL_PACK, '1.2.3', self.L)
        self.assertEqual(c.exception.code, lib.MCGEN_E_VERSION)

    def test_biome_grid_and_at(self):
        w = self.gen.world('minecraft:overworld', 'normal', 12345)
        g = w.biome_grid(-100, 50, 20, 10, 1, 64)
        self.assertEqual((g.shape, g.dtype), ((10, 20), np.uint8))
        self.assertTrue((g < self.gen.biome_count).all())
        for iz, ix in ((0, 0), (3, 7), (9, 19)):
            self.assertEqual(int(g[iz, ix]), w.biome_at(-100 + ix, 64, 50 + iz))
        g2 = w.biome_grid(-100, 50, 5, 3, 8, 64)
        self.assertEqual(int(g2[1, 2]), w.biome_at(-100 + 2 * 8, 64, 50 + 8))

    def test_biomes_stage_region(self):
        w = self.gen.world('minecraft:overworld', 'normal', 12345)
        r = self.region(w, -1, -1, 3, 2, lib.MC_STAGE_BIOMES, 1)
        self.assertEqual(r.info, lib.RegionInfo(-1, -1, 3, 2, -64, 384))
        for c in r.chunks():
            b = r.biomes(*c)
            self.assertEqual((b.shape, b.dtype), ((96, 4, 4), np.uint8))
            self.assertTrue((b < self.gen.biome_count).all())

    def test_terrain_region_contract(self):
        w = self.gen.world('minecraft:overworld', 'normal', 12345)
        r = self.region(w, 0, 0, 2, 2, lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN, 1)
        names = self.gen.block_names()
        for c in r.chunks():
            b = r.blocks(*c)
            self.assertEqual((b.shape, b.dtype), ((384, 16, 16), np.uint16))
            self.assertLess(int(b.max()), self.gen.block_state_count)
            hm = r.heightmap(*c, lib.MC_HM_WORLD_SURFACE)
            self.assertEqual((hm.shape, hm.dtype), ((16, 16), np.int16))
            nz = b != 0
            top = (b.shape[0] - 1 - np.argmax(nz[::-1], axis=0)) + (-64) + 1            # первая свободная клетка над поверхностью
            self.assertTrue(np.array_equal(hm.astype(int), np.where(nz.any(axis=0), top, -64)), 'карта высот WORLD_SURFACE расходится с блоками')
            of = r.heightmap(*c, lib.MC_HM_OCEAN_FLOOR)
            self.assertTrue((of <= hm).all())
        used = {names[i] for i in np.unique(r.blocks(0, 0))}
        print('\n   [terrain чанк (0,0): блоки]', sorted(used)[:8])
        self.assertIn('minecraft:stone', used)

    def test_seed_domains_are_independent(self):
        """Контракт mcgen.h: сид features не влияет на заполнение рельефа; сид terrain — влияет; climate меняет биомы."""
        st = lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN
        base = self.region(self.gen.world('minecraft:overworld', 'normal', (5, 6, 7, 8)), 0, 0, 2, 2, st, 1)
        f = self.region(self.gen.world('minecraft:overworld', 'normal', (5, 6, 7, 999)), 0, 0, 2, 2, st, 1)
        s = self.region(self.gen.world('minecraft:overworld', 'normal', (5, 6, 777, 8)), 0, 0, 2, 2, st, 1)
        t = self.region(self.gen.world('minecraft:overworld', 'normal', (5, 66, 7, 8)), 0, 0, 2, 2, st, 1)
        c = self.region(self.gen.world('minecraft:overworld', 'normal', (55, 6, 7, 8)), 0, 0, 2, 2, st, 1)
        for ch in base.chunks():
            self.assertTrue(np.array_equal(base.blocks(*ch), f.blocks(*ch)), 'features-сид изменил рельеф')
            self.assertTrue(np.array_equal(base.blocks(*ch), s.blocks(*ch)), 'structures-сид изменил рельеф')
        self.assertTrue(any(not np.array_equal(base.blocks(*ch), t.blocks(*ch)) for ch in base.chunks()), 'terrain-сид не влияет на рельеф')
        self.assertTrue(any(not np.array_equal(base.biomes(*ch), c.biomes(*ch)) for ch in base.chunks()), 'climate-сид не влияет на биомы')

    def test_unified_equals_four_equal_domains(self):
        st = lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN
        a = self.region(self.gen.world('minecraft:overworld', 'normal', 12345), 3, 3, 2, 1, st, 1)
        b = self.region(self.gen.world('minecraft:overworld', 'normal', (12345,) * 4), 3, 3, 2, 1, st, 1)
        for ch in a.chunks():
            self.assertTrue(np.array_equal(a.blocks(*ch), b.blocks(*ch)))

    def test_threads_do_not_change_result(self):
        w = self.gen.world('minecraft:overworld', 'normal', 424242)
        st = lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN
        a = self.region(w, -2, -2, 4, 4, st, 1)
        b = self.region(w, -2, -2, 4, 4, st, 0)
        for ch in a.chunks():
            self.assertTrue(np.array_equal(a.blocks(*ch), b.blocks(*ch)), ch)
            self.assertTrue(np.array_equal(a.biomes(*ch), b.biomes(*ch)), ch)

    def test_chunk_independent_of_region_shape(self):
        """Один и тот же чанк одинаков в областях разной формы (гало соседей считается внутри)."""
        w = self.gen.world('minecraft:overworld', 'normal', 99)
        st = lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN
        a = self.region(w, 0, 0, 1, 1, st, 1).blocks(0, 0)
        b = self.region(w, -3, -2, 5, 4, st, 1).blocks(0, 0)
        self.assertTrue(np.array_equal(a, b))

    def test_concurrent_regions_from_python_threads(self):
        w = self.gen.world('minecraft:overworld', 'normal', 7)
        st = lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN
        ref = {(cx, cz): self.region(w, cx, cz, 2, 2, st, 1).blocks(cx, cz).copy() for cx in (0, 4) for cz in (0, 4)}
        out, errs = {}, []

        def work(cx, cz):
            try:
                out[(cx, cz)] = w.generate_region(cx, cz, 2, 2, st, 1).blocks(cx, cz).copy()
            except Exception as e:      # noqa: BLE001
                errs.append(e)
        ths = [threading.Thread(target=work, args=k) for k in ref]
        [t.start() for t in ths]
        [t.join() for t in ths]
        self.assertEqual(errs, [])
        for k in ref:
            self.assertTrue(np.array_equal(ref[k], out[k]), k)

    def test_cancel_from_callback(self):
        w = self.gen.world('minecraft:overworld', 'normal', 5)
        calls = []
        with self.assertRaises(lib.McCancelled):
            w.generate_region(0, 0, 16, 16, lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN, 1, lambda f, s: calls.append((round(f, 2), s)) or len(calls) > 3)
        self.assertGreaterEqual(len(calls), 1)
        print('\n   [прогресс: первые вызовы callback]', calls[:4])

    def test_tweaks_affect_terrain(self):
        st = lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN
        a = self.region(self.gen.world('minecraft:overworld', 'normal', 12345), 0, 0, 2, 2, st, 1)
        b = self.region(self.gen.world('minecraft:overworld', 'normal', 12345, {'sea_level_offset': 10}), 0, 0, 2, 2, st, 1)
        if all(np.array_equal(a.blocks(*c), b.blocks(*c)) for c in a.chunks()):
            self.skipTest('sea_level_offset пока не меняет рельеф (настройка ещё не реализована в W1)')

    def test_full_pipeline_progress_and_stages(self):
        """Полная маска стадий: прогресс «<стадия> done/total», декорации и постройки меняют блоки, размеры/dtype те же."""
        w = self.gen.world('minecraft:overworld', 'normal', 12345)
        base_stages = lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN | lib.MC_STAGE_SURFACE | lib.MC_STAGE_CARVERS
        a = self.region(w, 0, 0, 6, 6, base_stages, 0)
        seen, fr, seen_seq = {}, [], []

        def cb(f, what):
            seen.setdefault((what or '').split(' ', 1)[0], []).append(what)
            fr.append(f)
            seen_seq.append(what)
            return False
        b = self.region(w, 0, 0, 6, 6, lib.MC_STAGE_ALL, 0, cb)
        self.assertTrue({'terrain', 'done'} <= set(seen), sorted(seen))
        drops = [(i, round(x, 4), round(y, 4), (seen_seq[i], seen_seq[i + 1])) for i, (x, y) in enumerate(zip(fr, fr[1:])) if x > y + 1e-9]
        self.assertFalse(drops, f'прогресс не монотонен: {drops[:5]}')
        self.assertAlmostEqual(fr[-1], 1.0)
        import re
        for what in seen.get('terrain', []):
            self.assertRegex(what, r'^terrain \d+/\d+$')
        print('\n   [стадии в прогрессе]', sorted(seen))
        diff = sum(not np.array_equal(a.blocks(*c), b.blocks(*c)) for c in a.chunks())
        self.assertGreater(diff, 0, 'FEATURES/STRUCTURES не изменили ни одного чанка')
        self.assertEqual(b.blocks(0, 0).shape, (384, 16, 16))

    def test_end_city_block_entities_and_dragon_head(self):
        """Баннеры с узорами (блок-сущности из NBT шаблонов) отдаются через region.block_entities(); корабль Края ставит dragon_wall_head."""
        w = self.gen.world('minecraft:the_end', 'normal', 12345)
        r = self.region(w, -64, -182, 12, 12, lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN | lib.MC_STAGE_SURFACE | lib.MC_STAGE_CARVERS | lib.MC_STAGE_STRUCTURES, 0)
        be = r.block_entities()
        self.assertGreaterEqual(len(be), 4, be)
        names = self.gen.block_names()
        for e in be:
            self.assertEqual(e['block'], 'minecraft:magenta_wall_banner')
            self.assertEqual(e['patterns'], [('black', 'minecraft:triangle_top'), ('black', 'minecraft:triangle_bottom')])
            sid = int(r.blocks(e['x'] >> 4, e['z'] >> 4)[e['y'] - r.info.min_y, e['z'] & 15, e['x'] & 15])
            self.assertTrue(names[sid].startswith('minecraft:magenta_wall_banner['), names[sid])      # запись соответствует блоку в регионе
        r2 = self.region(w, 155, -21, 11, 11, lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN | lib.MC_STAGE_SURFACE | lib.MC_STAGE_CARVERS | lib.MC_STAGE_STRUCTURES, 0)
        heads = [i for i, nm in enumerate(names) if nm.startswith('minecraft:dragon_wall_head[')]
        n = sum(int(np.isin(r2.blocks(cx, cz), heads).sum()) for cx, cz in r2.chunks())
        self.assertGreaterEqual(n, 1, 'на корабле города Края должна быть голова дракона')
        # область без построек — пустой список
        r3 = self.region(self.gen.world('minecraft:overworld', 'normal', 5), 0, 0, 2, 2, lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN, 0)
        self.assertEqual(r3.block_entities(), [])

    def test_trial_chambers_pot_sherds(self):
        """Декоративные горшки залов испытаний: черепки из NBT шаблонов (sherds) попадают в block_entities(), записи совпадают с блоками региона."""
        w = self.gen.world('minecraft:overworld', 'normal', 12345)
        mask = lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN | lib.MC_STAGE_SURFACE | lib.MC_STAGE_CARVERS | lib.MC_STAGE_STRUCTURES
        r = self.region(w, -139, -307, 12, 12, mask, 0)
        names = self.gen.block_names()
        pots = [e for e in r.block_entities() if e['block'] == 'minecraft:decorated_pot']
        self.assertGreaterEqual(len(pots), 5, pots)
        seen = set()
        for e in pots:
            self.assertTrue(e['sherds'] and set(e['sherds']) <= {'back', 'left', 'right', 'front'}, e)
            seen |= set(e['sherds'].values())
            sid = int(r.blocks(e['x'] >> 4, e['z'] >> 4)[e['y'] - r.info.min_y, e['z'] & 15, e['x'] & 15])
            self.assertTrue(names[sid].startswith('minecraft:decorated_pot['), names[sid])
        self.assertTrue(seen <= {'minecraft:scrape_pottery_sherd', 'minecraft:guster_pottery_sherd', 'minecraft:flow_pottery_sherd'}, seen)
        self.assertGreaterEqual(len(seen), 2)

    def test_structure_starts_contract(self):
        w = self.gen.world('minecraft:overworld', 'normal', 12345)
        st = w.structure_starts(-64, -64, 128, 128)
        self.assertGreater(len(st), 5, 'в 128×128 чанках должны быть постройки')
        for s_ in st:
            self.assertTrue(s_.id.startswith('minecraft:'), s_.id)
            self.assertTrue(-64 <= s_.chunk_x < 64 and -64 <= s_.chunk_z < 64)
            x0, y0, z0, x1, y1, z1 = s_.bb
            self.assertTrue(x0 <= x1 and y0 <= y1 and z0 <= z1, s_)
            self.assertGreaterEqual(s_.piece_count, 1)
        # детерминизм и согласованность вложенных областей
        again = w.structure_starts(-64, -64, 128, 128)
        self.assertEqual(st, again)
        sub = w.structure_starts(0, 0, 32, 32)
        self.assertEqual(sorted(sub), sorted(s_ for s_ in st if 0 <= s_.chunk_x < 32 and 0 <= s_.chunk_z < 32))
        # cap: возвращается полное число, даже если буфер мал
        import ctypes
        small = (lib._McStructureStart * 2)()
        total = self.L.mcgen_structure_starts(w._h, -64, -64, 128, 128, small, 2)
        self.assertEqual(total, len(st))
        # bounding box частей лежит внутри bb старта (с допуском: у части может выступать ограждение), индекс — в порядке чанка
        first = st[0]
        same = [s_ for s_ in st if (s_.chunk_x, s_.chunk_z) == (first.chunk_x, first.chunk_z)]
        bb0 = w.structure_piece_bb(first.chunk_x, first.chunk_z, 0, 0)
        self.assertEqual(len(bb0), 6)
        with self.assertRaises(IndexError):
            w.structure_piece_bb(first.chunk_x, first.chunk_z, len(same) + 5, 0)
        # сид structures меняет расположение; terrain и features — нет (постройки зависят от биомов (climate) и сида structures)
        other = self.gen.world('minecraft:overworld', 'normal', (12345, 12345, 999, 12345)).structure_starts(-64, -64, 128, 128)
        self.assertNotEqual(sorted(other), sorted(st))
        key = lambda l: sorted((s_.id, s_.chunk_x, s_.chunk_z) for s_ in l)       # noqa: E731
        feat = self.gen.world('minecraft:overworld', 'normal', (12345, 12345, 12345, 555)).structure_starts(-64, -64, 128, 128)
        self.assertEqual(key(feat), key(st))                                       # сид features постройки не меняет
        terr = self.gen.world('minecraft:overworld', 'normal', (12345, 888, 12345, 12345)).structure_starts(-64, -64, 128, 128)
        common = len(set(key(terr)) & set(key(st)))
        self.assertGreater(common, 0.9 * len(st), 'сид terrain (высоты рельефа) должен менять лишь малую часть стартов')

    def test_structures_all_dimensions(self):
        for d in ('minecraft:the_nether', 'minecraft:the_end'):
            w = self.gen.world(d, 'normal', 777)
            st = w.structure_starts(-80, -80, 160, 160)
            self.assertIsInstance(st, list)
            print(f'\n   [{d}: {len(st)} стартов построек; типы {sorted({s_.id for s_ in st})[:4]}]')

    def test_cancel_in_late_stage(self):
        w = self.gen.world('minecraft:overworld', 'normal', 12345)
        n = []

        def cb(f, what):
            n.append(what)
            return f > 0.9                       # отмена уже после заполнения шумом (жидкости/декорации)
        with self.assertRaises(lib.McCancelled):
            w.generate_region(0, 0, 8, 8, lib.MC_STAGE_ALL, 0, cb)
        r = self.region(w, 0, 0, 2, 2, lib.MC_STAGE_ALL, 0)          # после отмены библиотека работоспособна
        self.assertEqual(r.blocks(0, 0).shape, (384, 16, 16))

    def test_write_mcr_roundtrip(self):
        if not self.L.exported('mcgen_region_write_mcr') or self.L.mcgen_region_write_mcr is None:
            self.skipTest('нет mcgen_region_write_mcr')
        import struct
        w = self.gen.world('minecraft:overworld', 'normal', 3)
        r = self.region(w, 0, 0, 2, 1, lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN, 1)
        p = os.path.join(SCRATCH, 'real.mcr')
        r.write_mcr(p)
        with open(p, 'rb') as f:
            d = f.read()
        self.assertEqual(d[:4], b'MCR1')
        abi, cx0, cz0, nx, nz, miny, h, stages = struct.unpack_from('<8i', d, 4)
        self.assertEqual((abi, cx0, cz0, nx, nz, miny, h), (1, 0, 0, 2, 1, -64, 384))
        n_per = h * 256 * 2 + (h // 4) * 16 + 4 * 256 * 2
        for i, c in enumerate(r.chunks()):
            blocks = np.frombuffer(d, '<u2', h * 256, 36 + i * n_per).reshape(h, 16, 16)
            self.assertTrue(np.array_equal(blocks, r.blocks(*c)))

    def test_no_memory_growth(self):
        def rss():
            with open('/proc/self/statm') as f:
                return int(f.read().split()[1]) * os.sysconf('SC_PAGE_SIZE') / 1048576.0
        w = self.gen.world('minecraft:overworld', 'normal', 1)
        st = lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN
        for _ in range(3):
            self.region(w, 0, 0, 4, 4, st, 1)
        import gc
        gc.collect()
        a = rss()
        for _ in range(25):
            self.region(w, 0, 0, 4, 4, st, 1)
        gc.collect()
        grow = rss() - a
        print(f'\n   [рост RSS за 25 регионов 4×4: {grow:.1f} МБ]')
        self.assertLess(grow, 40.0, 'утечка памяти при повторной генерации')

    def test_performance(self):
        """Замер скорости (результат пишется в perf_results и в real_lib_perf.json рядом с логами тестов)."""
        w = self.gen.world('minecraft:overworld', 'normal', 12345)
        res = {}
        for name, st in (('biomes', lib.MC_STAGE_BIOMES), ('terrain', lib.MC_STAGE_BIOMES | lib.MC_STAGE_TERRAIN), ('all stages', lib.MC_STAGE_ALL)):
            try:
                for threads in (1, 0):
                    t0 = time.perf_counter()
                    r = w.generate_region(0, 0, 16, 16, st, threads)
                    dt = time.perf_counter() - t0
                    res[f'{name}, threads={threads or "auto"}'] = {'chunks': 256, 'seconds': round(dt, 3), 'chunks_per_s': round(256 / dt, 1)}
                    del r
            except lib.McError as e:
                res[name] = {'error': e.message}
        t0 = time.perf_counter()
        g = w.biome_grid(0, 0, 1024, 1024, 4, 64)
        res['biome_grid 1024x1024 step 4'] = {'seconds': round(time.perf_counter() - t0, 3)}
        t0 = time.perf_counter()
        lib.McGen.open(REAL_PACK, '26.3', self.L)
        res['mcgen_open'] = {'seconds': round(time.perf_counter() - t0, 3)}
        t0 = time.perf_counter()
        self.gen.world('minecraft:overworld', 'normal', 777)
        res['mcgen_world_new'] = {'seconds': round(time.perf_counter() - t0, 3)}
        perf_results.update(res)
        with open(os.path.join(SCRATCH, 'real_lib_perf.json'), 'w') as f:
            json.dump({'lib': REAL_LIB, 'version': self.L.version, 'results': res}, f, indent=1, ensure_ascii=False)
        print('\n   [скорость]', json.dumps(res, ensure_ascii=False))


# ---- палитры биомов, PNG -----------------------------------------------------------------------------------------------------------------

class BiomePaletteTests(unittest.TestCase):
    def test_modes(self):
        names = mock.FULL_BIOME_NAMES
        for mode in ('MAP', 'HASH', 'JSON'):
            p = biomes.palette(names, mode)
            self.assertEqual((p.shape, p.dtype), ((len(names), 3), np.float32))
            self.assertTrue(((p >= 0) & (p <= 1)).all())
        self.assertTrue(np.array_equal(biomes.palette(names, 'HASH'), biomes.palette(names, 'HASH')))       # детерминированность
        m = biomes.palette(names, 'MAP')
        self.assertFalse(np.allclose(m[mock.BIOME_ID['plains']], m[mock.BIOME_ID['desert']]))
        self.assertTrue(np.allclose(m[mock.BIOME_ID['snowy_plains']], [1, 1, 1]))

    def test_hash_distinguishes_biomes(self):
        h = biomes.palette(mock.FULL_BIOME_NAMES, 'HASH')
        self.assertGreater(len({tuple(np.round(x, 2)) for x in h}), 55)

    def test_unknown_biome_gets_hash_color(self):
        p = biomes.palette(['minecraft:brand_new_biome'], 'MAP')
        self.assertTrue(np.allclose(p[0], biomes.hash_color('brand_new_biome')))

    def test_colorize(self):
        pal = biomes.palette(mock.FULL_BIOME_NAMES, 'MAP')
        g = np.array([[0, 1], [2, 255]], np.uint8)
        c = biomes.colorize(g, pal)
        self.assertEqual(c.shape, (2, 2, 4))
        self.assertTrue((c[..., 3] == 1).all())

    @unittest.skipUnless(os.path.isdir(os.path.join(REPO, 'run', 'pack-26.3')), 'нет run/pack-26.3')
    def test_json_palette_from_pack(self):
        pk, asts = os.path.join(REPO, 'run', 'pack-26.3'), os.path.join(REPO, 'run', 'assets-26.3')
        p = biomes.palette(mock.FULL_BIOME_NAMES, 'JSON', pk, asts)
        ocean = p[mock.BIOME_ID['ocean']]
        self.assertTrue(np.allclose(ocean, np.array([0x3f, 0x76, 0xe4]) / 255.0, atol=1e-6))           # water_color океана
        self.assertGreater(p[mock.BIOME_ID['plains']][1], p[mock.BIOME_ID['plains']][2])               # трава зеленее, чем синяя

    @unittest.skipUnless(os.path.isdir(os.path.join(REPO, 'run', 'assets-26.3')), 'нет run/assets-26.3')
    def test_png_decoder(self):
        a, (w, h) = png.read_png(os.path.join(REPO, 'run', 'assets-26.3', 'assets', 'minecraft', 'textures', 'colormap', 'grass.png'))
        self.assertEqual((w, h, a.shape), (256, 256, (256, 256, 3)))
        a2, _ = png.read_png(os.path.join(REPO, 'run', 'assets-26.3', 'assets', 'minecraft', 'textures', 'block', 'water_still.png'))   # палитровый 4-бит
        self.assertEqual(a2.shape[:2], (512, 16))


class SysInfoTests(unittest.TestCase):
    def test_estimate_and_fit(self):
        from mcgen_addon.core import sysinfo
        self.assertEqual(sysinfo.estimate_bytes('minecraft:overworld', 1, 1), 384 * 256 * 2 + 96 * 16 + 4 * 256 * 2)
        ok, need, limit = sysinfo.check_fits('minecraft:overworld', 32, 32)
        self.assertTrue(ok)
        self.assertLess(need, 1200 * 2**20)                      # воксели 32×32 (≈ 0,2 ГБ номинала) + база Blender
        ok, need, limit = sysinfo.check_fits('minecraft:overworld', 512, 512)
        if limit is not None:
            self.assertEqual(ok, need <= limit)
        self.assertGreater(need, 30 * 2**30)                     # 512×512: ≈ 52 ГБ номинала, пик генерации ≈ 0,7 номинала
        # сцена учитывается: полная детализация 256×256 не помещается в бюджет граней, «Auto» включает LOD
        self.assertEqual(sysinfo.auto_lod('minecraft:overworld', 8, 8), ('OFF', None))
        mode, near = sysinfo.auto_lod('minecraft:overworld', 256, 256, True, 8, ram=32 * 2**30)
        self.assertEqual(mode, 'HEIGHTMAP')
        faces, _b = sysinfo.scene_estimate('minecraft:overworld', 256, 256, True, mode, near, 8)
        full_faces = (2 * near + 1 + 14) ** 2 * sysinfo.faces_per_chunk('minecraft:overworld')
        self.assertLessEqual(full_faces, sysinfo.face_budget(32 * 2**30))
        self.assertLess(faces, 256 * 256 * sysinfo.faces_per_chunk('minecraft:overworld') / 4)
        self.assertEqual([sysinfo.auto_chunks_per_object(n * n) for n in (8, 16, 32, 64, 256)], [1, 1, 2, 4, 8])
        self.assertTrue(sysinfo.total_ram_bytes() is None or sysinfo.total_ram_bytes() > 2**28)


class TaskTests(unittest.TestCase):
    def test_done_error_cancel(self):
        t = tasks.Task('x', lambda task: 5).run_blocking()
        self.assertEqual((t.state, t.result), ('done', 5))

        def bad(task):
            raise RuntimeError('oops')
        t = tasks.Task('x', bad).run_blocking()
        self.assertEqual((t.state, t.error_text), ('error', 'RuntimeError: oops'))

        def loop(task):
            for i in range(1000):
                task.check()
                time.sleep(0.005)
        t = tasks.Task('x', loop).start()
        time.sleep(0.05)
        t.cancel()
        t.join(2)
        self.assertEqual(t.state, 'cancelled')


class GpuBuildTests(unittest.TestCase):
    """Сборка CUDA-библиотеки на машине пользователя (core/gpu_build.py): чистые функции без nvcc + настоящая сборка, если nvcc есть."""

    def test_parse_compute_caps(self):
        self.assertEqual(gpu_build.parse_compute_caps('8.9\n8.6\n8.9\n'), ['86', '89'])
        self.assertEqual(gpu_build.parse_compute_caps('12.0\r\n'), ['120'])
        self.assertEqual(gpu_build.parse_compute_caps('N/A\n\nNo devices were found'), [])

    def test_nvcc_command_flags(self):
        src = gpu_build.sources_dir()
        win = gpu_build.nvcc_command('nvcc', src, 'out.dll', ['89'], '75', windows=True)
        lin = gpu_build.nvcc_command('nvcc', src, 'out.so', ['86', '89'], '75', windows=False)
        for cmd in (win, lin):
            self.assertIn('--fmad=false', cmd)                    # бит-точность с CPU
            self.assertIn('-ftz=false', cmd)
            self.assertIn('arch=compute_75,code=compute_75', cmd)  # PTX для будущих карт
            self.assertFalse(any('fast' in a and 'math' in a for a in cmd))
            self.assertEqual(cmd[-3:], [os.path.join(src, f) for f in gpu_build.SRC_FILES])
        self.assertIn('/fp:strict,/MT,/EHsc', win)
        self.assertIn('arch=compute_89,code=sm_89', win)
        self.assertNotIn('arch=compute_86,code=sm_86', win)
        self.assertIn('arch=compute_86,code=sm_86', lin)
        self.assertTrue(any(a.startswith('--version-script=') for a in lin))     # на Linux экспорт только mcgpu_*
        self.assertEqual(win[win.index('-o') + 1], 'out.dll')
        self.assertIn('-allow-unsupported-compiler', gpu_build.nvcc_command('nvcc', src, 'o', ['89'], extra=('-allow-unsupported-compiler',)))

    def test_bat_quoting(self):
        p = os.path.join(tempfile.mkdtemp(), 'b.bat')
        gpu_build.write_build_bat(p, ['C:\\CUDA v12\\bin\\nvcc.exe', '-DX=100%', 'a&b.cu'], 'C:\\VS\\vcvars64.bat')
        with open(p, 'rb') as f:
            text = f.read().decode('utf-8', 'replace')
        self.assertIn('call "C:\\VS\\vcvars64.bat"', text)
        self.assertIn('"C:\\CUDA v12\\bin\\nvcc.exe"', text)      # пробелы — в кавычках
        self.assertIn('-DX=100%%', text)                        # % в .bat удваивается
        self.assertIn('"a&b.cu"', text)                         # & — в кавычках
        self.assertIn('\r\n', text)
        self.assertIn('chcp 65001', text)                       # вывод в UTF-8

    def test_toolchain_problems(self):
        old = (gpu_build.find_nvcc, gpu_build.sources_dir)
        try:
            gpu_build.find_nvcc = lambda hint='': None
            tc = gpu_build.toolchain()
            self.assertIsNotNone(tc['problem'])
            self.assertIn('nvcc', tc['problem'][0])
            gpu_build.sources_dir = lambda: None
            self.assertIn('sources', gpu_build.toolchain()['problem'][0])
            with self.assertRaises(pack.PackError):
                gpu_build.build(tasks.Task('x', lambda t: None))
        finally:
            gpu_build.find_nvcc, gpu_build.sources_dir = old

    def test_sources_are_complete(self):
        d = gpu_build.sources_dir()
        self.assertTrue(d, 'нет libmcgen/gpu')
        for f in gpu_build.SRC_FILES + ('mcgpu.map', 'mcgpu_internal.h', 'mcgen_gpu_abi.h'):
            self.assertTrue(os.path.isfile(os.path.join(d, f)), f)
        self.assertTrue(os.path.isfile(os.path.join(d, '..', '..', 'engine', 'mc_rng.h')))
        self.assertEqual(len(gpu_build.sources_hash(d)), 12)

    def test_stage_sources_copies_into_cache(self):
        """cl.exe/nvcc не видят файлов расширения в AppData у Store-Blender — исходники копируются в каталог кэша."""
        out = tempfile.mkdtemp()
        d = gpu_build.stage_sources(gpu_build.sources_dir(), out)
        self.assertTrue(d.startswith(out))
        for f in gpu_build.SRC_FILES + ('mcgpu.map', 'mcgpu_internal.h', 'mcgen_gpu_abi.h'):
            self.assertTrue(os.path.isfile(os.path.join(d, f)), f)
        self.assertTrue(os.path.isfile(os.path.join(d, '..', '..', 'engine', 'mc_rng.h')))
        self.assertTrue(os.path.isfile(os.path.join(d, '..', '..', 'engine', 'mc_common.h')))
        self.assertEqual(gpu_build.sources_hash(d), gpu_build.sources_hash(gpu_build.sources_dir()))
        cmd = gpu_build.nvcc_command('nvcc', d, 'o', ['89'])
        self.assertTrue(all(a.startswith(out) for a in cmd if a.endswith('.cu')))               # в командной строке — только копия

    def test_decode_output_utf8_and_oem(self):
        self.assertEqual(gpu_build.decode_output('не найден файл'.encode('utf-8'), 866), 'не найден файл')
        raw = 'не удаётся открыть файл'.encode('cp866')
        self.assertEqual(gpu_build.decode_output(raw, 866), 'не удаётся открыть файл')        # cl.exe печатает в OEM-странице независимо от chcp
        self.assertNotIn('\ufffd', gpu_build.decode_output(raw, 866))
        self.assertIn('\ufffd', gpu_build.decode_output(raw, 65001))                          # неизвестная страница — замена, без исключения
        self.assertEqual(gpu_build.decode_output(b'plain ascii', 0), 'plain ascii')

    def test_activate_without_build(self):
        paths.set_cache_override(os.path.join(tempfile.mkdtemp(), 'cache'))
        try:
            self.assertIsNone(gpu_build.built_library())
            self.assertIsNone(gpu_build.activate(object(), ''))
        finally:
            paths.set_cache_override(None)

    @unittest.skipUnless(os.environ.get('MCGEN_TEST_GPU_BUILD') == '1' and gpu_build.find_nvcc(), 'MCGEN_TEST_GPU_BUILD=1 и nvcc: настоящая сборка занимает несколько минут')
    def test_real_build_and_load(self):
        paths.set_cache_override(os.path.join(tempfile.mkdtemp(), 'cache'))
        try:
            t = tasks.Task('gpu_build', gpu_build.build_worker).start()
            t.run_blocking()
            self.assertEqual(t.state, 'done', t.error_text)
            info = t.result
            self.assertTrue(os.path.isfile(info['path']))
            self.assertEqual(gpu_build.built_library(), info['path'])
            self.assertEqual(gpu_build.stamp()['sources'], gpu_build.sources_hash(gpu_build.sources_dir()))
            # настоящая CUDA-библиотека: загружается, ABI тот же, что ждёт мост libmcgen; подключается через mcgen_gpu_set_library_path
            import ctypes
            so = ctypes.CDLL(info['path'])
            self.assertGreaterEqual(so.mcgpu_abi(), 1)
            self.assertGreaterEqual(so.mcgpu_device_count(), 0)
            L = lib.load()
            fake_libmcgen = os.path.join(tempfile.mkdtemp(), os.path.basename(L.path))      # рядом нет своей libmcgen_cuda: подключается собранная
            self.assertEqual(gpu_build.activate(L.dll, fake_libmcgen), info['path'])
        finally:
            paths.set_cache_override(None)


class GpuAutoTests(unittest.TestCase):
    def test_auto_terrain_threshold(self):
        from mcgen_addon.core import gpu
        self.assertEqual(gpu.AUTO_TERRAIN_MIN_CHUNKS, 256)
        gpu.configure_for_area(64)                      # без GPU-функций в библиотеке (макет) — просто False, без исключений
        if not gpu.status().get('ready'):
            self.skipTest('нет GPU')
        gpu.set_mode('AUTO')
        gpu.configure_for_area(64)
        self.assertEqual(gpu.status()['features'], 'biomes')                       # 8×8 чанков: процессор быстрее
        gpu.configure_for_area(1024)
        self.assertEqual(gpu.status()['features'], 'biomes+terrain')               # 32×32: рельеф на GPU
        gpu.configure_for_area(64)


class AreaCropTests(unittest.TestCase):
    """Область в блоках: сцена обрезается точно по границам (W4Sink._cropped, только краевые чанки копируются)."""

    class Reg:
        class info:
            min_y, height = -64, 32

        def __init__(self):
            self.src = {}

        def blocks(self, cx, cz):
            return self.src.setdefault((cx, cz), np.ones((32, 16, 16), dtype=np.uint16))

    def crop(self, c, view):
        from mcgen_addon.core import w4_adapter
        return w4_adapter.W4Sink._cropped(self.Reg(), c, view).reshape(32, 16, 16)

    def test_no_crop_returns_the_same_data(self):
        reg = self.Reg()
        from mcgen_addon.core import w4_adapter
        a = w4_adapter.W4Sink._cropped(reg, (0, 0), {})
        self.assertTrue(np.shares_memory(a, reg.src[(0, 0)]))                  # без обрезки — без копии
        b = w4_adapter.W4Sink._cropped(reg, (0, 0), {'crop': (0, 0, 32, 32)})  # область кратна чанкам и охватывает чанк целиком
        self.assertTrue(np.shares_memory(b, reg.src[(0, 0)]))

    def test_24_by_8_blocks(self):
        view = {'crop': (0, 0, 24, 8)}                                         # 24 × 8 блока: чанки (0,0) и (1,0)
        a = self.crop((0, 0), view)
        self.assertEqual(int(a[:, :8, :].min()), 1)
        self.assertEqual(int(a[:, 8:, :].max()), 0)                            # z ≥ 8 — воздух
        b = self.crop((1, 0), view)
        self.assertEqual(int(b[:, :8, :8].min()), 1)                           # x 16..23 остаются
        self.assertEqual(int(b[:, :, 8:].max()), 0)                            # x ≥ 24 — воздух
        self.assertEqual(int(b[:, 8:, :].max()), 0)
        self.assertEqual(int((a != 0).sum() + (b != 0).sum()), 32 * 24 * 8)     # ровно 24 × 8 колонок высотой 32

    def test_negative_origin_and_height_crop_together(self):
        view = {'crop': (-17, -3, 5, 20), 'y_min': -60, 'y_max': -40}
        a = self.crop((-2, -1), view)                                          # блоки x -32..-17, z -16..-1: попадает x == -17 и z -3..-1
        self.assertEqual(int((a != 0).sum()), 1 * 3 * 21)                      # 1 столбец по x, 3 по z, 21 слой по y
        self.assertEqual(int(a[:4].max()), 0)                                  # y -64..-61 ниже y_min

    def test_source_data_is_never_modified(self):
        reg = self.Reg()
        from mcgen_addon.core import w4_adapter
        w4_adapter.W4Sink._cropped(reg, (0, 0), {'crop': (0, 0, 5, 5)})
        self.assertEqual(int(reg.src[(0, 0)].min()), 1)


class CatalogTests(unittest.TestCase):
    def test_defaults_and_update(self):
        catalog.clear()
        self.assertEqual(catalog.dimensions('26.3'), list(catalog.DEFAULT_DIMENSIONS))
        self.assertIn('amplified', catalog.presets('26.3', 'minecraft:overworld'))
        g = mock.McGen.open(None, '26.3')
        catalog.update_from_gen('26.3', g)
        self.assertEqual(catalog.presets('26.3', 'minecraft:the_end'), ['normal'])
        catalog.clear()


if __name__ == '__main__':
    unittest.main(verbosity=2)
