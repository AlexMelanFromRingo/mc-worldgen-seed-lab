#!/usr/bin/env python3
"""Повторные прогоны ЧИСТОГО ванильного сервера и сравнение миров блок-в-блок (проверка детерминизма самой игры).

    tools/gt/vanilla_repeat.py --jar jars/server-26.2.jar --seed 12345 --runs 8 --accept-eula [--dir каталог] [--keep]

Каждый прогон: новый мир, server.properties = значения по умолчанию + level-seed (никаких датапаков, forceload, gamerule, команд),
запуск до строки «Done (», затем `stop`. Сравниваются чанки со статусом full, которые есть во всех прогонах (у 26.x это чанк точки
появления). Печатает варианты (одинаковые миры — один вариант) и координаты расхождений между первым прогоном и представителем
каждого другого варианта. Чтение .mca/NBT — своё, без остального кода проекта (чтобы проверка не зависела от него).
Скачивая/запуская server.jar, вы принимаете Minecraft EULA — флаг --accept-eula обязателен. Подробности: docs/blender/nondeterminism.md §0.
"""
import argparse, glob, gzip, hashlib, os, shutil, socket, struct, subprocess, sys, tempfile, threading, time, zlib


# ------------------------------------------------------------------ NBT / Anvil
def _nbt(b, p, t):
    if t == 1: return struct.unpack_from('>b', b, p)[0], p + 1
    if t == 2: return struct.unpack_from('>h', b, p)[0], p + 2
    if t == 3: return struct.unpack_from('>i', b, p)[0], p + 4
    if t == 4: return struct.unpack_from('>q', b, p)[0], p + 8
    if t == 5: return struct.unpack_from('>f', b, p)[0], p + 4
    if t == 6: return struct.unpack_from('>d', b, p)[0], p + 8
    if t == 7:
        n = struct.unpack_from('>i', b, p)[0]; return bytes(b[p + 4:p + 4 + n]), p + 4 + n
    if t == 8:
        n = struct.unpack_from('>H', b, p)[0]; return bytes(b[p + 2:p + 2 + n]).decode('utf-8', 'replace'), p + 2 + n
    if t == 9:
        et, n = struct.unpack_from('>bi', b, p); p += 5; out = []
        for _ in range(n):
            v, p = _nbt(b, p, et); out.append(v)
        return out, p
    if t == 10:
        d = {}
        while True:
            tt = b[p]; p += 1
            if tt == 0: return d, p
            n = struct.unpack_from('>H', b, p)[0]; name = bytes(b[p + 2:p + 2 + n]).decode('utf-8', 'replace'); p += 2 + n
            d[name], p = _nbt(b, p, tt)
    if t == 11:
        n = struct.unpack_from('>i', b, p)[0]; return list(struct.unpack_from(f'>{n}i', b, p + 4)), p + 4 + 4 * n
    if t == 12:
        n = struct.unpack_from('>i', b, p)[0]; return list(struct.unpack_from(f'>{n}q', b, p + 4)), p + 4 + 8 * n
    raise ValueError(f'NBT tag {t}')


def nbt_root(data):
    n = struct.unpack_from('>H', data, 1)[0]
    return _nbt(data, 3 + n, data[0])[0]


def read_region(path):
    out, b = {}, open(path, 'rb').read()
    if len(b) < 8192: return out
    rx, rz = map(int, os.path.basename(path).split('.')[1:3])
    for i in range(1024):
        off = int.from_bytes(b[4 * i:4 * i + 3], 'big')
        if not off: continue
        p = off * 4096; ln = struct.unpack_from('>i', b, p)[0]; comp = b[p + 4]; raw = b[p + 5:p + 4 + ln]
        data = gzip.decompress(raw) if comp == 1 else zlib.decompress(raw) if comp == 2 else raw if comp == 3 else None
        if data is None: raise ValueError(f'{path}: сжатие {comp} не поддержано')
        out[(rx * 32 + (i & 31), rz * 32 + (i >> 5))] = nbt_root(memoryview(data))
    return out


def state_name(c):
    if isinstance(c, str): return c if ':' in c else 'minecraft:' + c            # 26.3+: палитра строками
    if '' in c and 'Name' not in c: return state_name(c[''])
    n = c.get('Name', c.get('id')); pr = c.get('Properties', c.get('properties'))
    return n + ('[' + ','.join(f'{k}={pr[k]}' for k in sorted(pr)) + ']' if pr else '')


def chunk_blocks(ch):
    """{(x, y, z) в мире: имя состояния} только для непустых секций; воздух не хранится."""
    cx, cz = ch['xPos'], ch['zPos']; out = {}
    for s in ch.get('sections', []):
        bs = s.get('block_states')
        if not bs: continue
        pal = [state_name(c) for c in bs['palette']]
        data = bs.get('data')
        bits = max(4, (len(pal) - 1).bit_length()); per = 64 // bits; mask = (1 << bits) - 1
        for i in range(4096):
            v = 0 if (len(pal) == 1 or data is None) else ((data[i // per] & 0xFFFFFFFFFFFFFFFF) >> ((i % per) * bits)) & mask
            nm = pal[v]
            if nm != 'minecraft:air':
                out[(cx * 16 + (i & 15), s['Y'] * 16 + (i >> 8), cz * 16 + ((i >> 4) & 15))] = nm
    return out


def full_chunks(world):
    res = {}
    for p in glob.glob(f'{world}/dimensions/minecraft/overworld/region/*.mca') + glob.glob(f'{world}/region/*.mca'):
        for k, c in read_region(p).items():
            if c.get('Status') == 'minecraft:full': res[k] = c
    return res


# ------------------------------------------------------------------ сервер
def run_server(jar, home, level, seed, java, xmx):
    s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()
    with open(f'{home}/server.properties', 'w') as f:
        f.write(f'level-seed={seed}\nlevel-name={level}\nonline-mode=false\nserver-port={port}\n')
    p = subprocess.Popen([java, f'-Xmx{xmx}', '-jar', os.path.abspath(jar), 'nogui'], cwd=home, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, bufsize=1)
    done = False
    with open(f'{home}/{level}.log', 'w') as log:
        for line in p.stdout:
            log.write(line)
            if not done and 'Done (' in line:
                done = True; p.stdin.write('stop\n'); p.stdin.flush()
    p.wait()
    if not done: raise RuntimeError(f'сервер не дошёл до «Done»: см. {home}/{level}.log')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--jar', required=True); ap.add_argument('--seed', default='12345'); ap.add_argument('--runs', type=int, default=8)
    ap.add_argument('--dir'); ap.add_argument('--java', default='java'); ap.add_argument('--xmx', default='4g')
    ap.add_argument('--keep', action='store_true', help='оставить миры'); ap.add_argument('--accept-eula', action='store_true')
    ap.add_argument('--show', type=int, default=40, help='сколько расхождений печатать на вариант')
    a = ap.parse_args()
    if not a.accept_eula:
        sys.exit('нужен --accept-eula: запуск server.jar означает принятие Minecraft EULA (https://aka.ms/MinecraftEULA)')
    home = os.path.abspath(a.dir or tempfile.mkdtemp(prefix='vanilla_repeat_'))
    os.makedirs(home, exist_ok=True)
    open(f'{home}/eula.txt', 'w').write('eula=true\n')
    worlds = []
    try:
        for i in range(1, a.runs + 1):
            level = f'w{a.seed}_{i}'; shutil.rmtree(f'{home}/{level}', ignore_errors=True)
            t0 = time.time(); run_server(a.jar, home, level, a.seed, a.java, a.xmx)
            worlds.append(f'{home}/{level}'); print(f'прогон {i}/{a.runs}: {time.time() - t0:.0f} с', flush=True)
        blocks = []
        for w in worlds:
            fc = full_chunks(w)
            blocks.append({k: chunk_blocks(c) for k, c in fc.items()})
        common = sorted(set.intersection(*(set(b) for b in blocks)))
        print(f'\nчанки full во всех прогонах: {common}')
        variants = {}
        for i, b in enumerate(blocks):
            h = hashlib.md5(repr(sorted((k, sorted(b[k].items())) for k in common)).encode()).hexdigest()[:8]
            variants.setdefault(h, []).append(i + 1)
        print('варианты (хэш: прогоны):')
        for h, v in variants.items(): print(f'  {h}: {v}')
        ref = blocks[0]
        for h, v in variants.items():
            j = v[0] - 1
            if j == 0: continue
            diffs = []
            for k in common:
                A, B = ref[k], blocks[j][k]
                for pos in set(A) | set(B):
                    x, y = A.get(pos, 'minecraft:air'), B.get(pos, 'minecraft:air')
                    if x != y: diffs.append((pos, x, y))
            diffs.sort()
            print(f'\nпрогон 1 против прогона {v[0]} (вариант {h}): {len(diffs)} блоков различаются')
            for pos, x, y in diffs[:a.show]: print(f'  {pos}: {x}  |  {y}')
        if len(variants) == 1: print('\nвсе прогоны совпали (в этих чанках)')
    finally:
        if not a.keep and not a.dir: shutil.rmtree(home, ignore_errors=True)


if __name__ == '__main__':
    main()
