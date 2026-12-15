"""Объём ОЗУ (без сторонних пакетов) и оценка памяти под воксели: защита от случайной генерации 512×512 чанков (≈ 50 ГБ)."""
import ctypes
import os
import subprocess
import sys

CHUNK_BYTES = {'minecraft:overworld': 384 * 256 * 2, 'minecraft:the_nether': 256 * 256 * 2, 'minecraft:the_end': 256 * 256 * 2}
EXTRA_PER_CHUNK = (384 // 4) * 16 + 4 * 256 * 2            # биомы + 4 карты высот


def estimate_bytes(dimension, nx, nz):
    """Память под блоки/биомы/карты высот региона (u16 блоки + биомы + высоты) — без мешей."""
    return (CHUNK_BYTES.get(dimension, 384 * 256 * 2) + EXTRA_PER_CHUNK) * nx * nz


def total_ram_bytes():
    """Физическая память в байтах или None."""
    try:
        if sys.platform.startswith('linux'):
            with open('/proc/meminfo') as f:
                for ln in f:
                    if ln.startswith('MemTotal:'):
                        return int(ln.split()[1]) * 1024
        elif sys.platform == 'darwin':
            return int(subprocess.check_output(['sysctl', '-n', 'hw.memsize'], text=True).strip())
        elif sys.platform.startswith('win'):
            class MEMSTAT(ctypes.Structure):
                _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong), ('ullTotalPhys', ctypes.c_ulonglong),
                            ('ullAvailPhys', ctypes.c_ulonglong), ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                            ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong), ('sullAvailExtendedVirtual', ctypes.c_ulonglong)]
            m = MEMSTAT()
            m.dwLength = ctypes.sizeof(MEMSTAT)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                return int(m.ullTotalPhys)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


# Сколько из номинального объёма вокселей реально занято в памяти: воздух с id 0 над рельефом генератор не пишет (страницы не выделяются).
# Измерено на 26.3, сид 12345, 256×256 чанков (13,1 ГБ номинала): пик генератора 8,0 ГБ (0,61, вместе с рабочей памятью стадий), после генерации ≈ 0,5.
VOXEL_PEAK_FRACTION = 0.7
VOXEL_KEEP_FRACTION = 0.55
BASE_BYTES = 600 * 2**20             # Blender, таблицы состояний, атлас, разобранный датапак


def need_bytes(dimension, nx, nz, scene_bytes=0):
    """Пик памяти процесса: максимум из «генерация» (воксели с рабочей памятью) и «сцена» (воксели после генерации + меши) плюс база."""
    v = estimate_bytes(dimension, nx, nz)
    return int(max(v * VOXEL_PEAK_FRACTION, v * VOXEL_KEEP_FRACTION + scene_bytes) + BASE_BYTES)


def check_fits(dimension, nx, nz, scene_bytes=0, fraction=0.75):
    """(ok, нужно_байт, лимит_байт|None): пик памяти (need_bytes) не должен превышать fraction физической памяти."""
    need = need_bytes(dimension, nx, nz, scene_bytes)
    ram = total_ram_bytes()
    return (ram is None or need <= ram * fraction), need, (int(ram * fraction) if ram else None)


# ---- большие области: сколько чанков на объект и где кончается полная детализация -------------------------------------------------
# Грани сцены на чанк при полной детализации: (с жадным слиянием, без). Измерено на Blender 5.2, 26.3, сид 12345 (2026-12-16): Overworld 32×32 и 64×64 —
# 2 520–3 040 со слиянием, 5 640 без; Незер 32×32 — 1 920; Край у главного острова — 9 (внешние острова плотнее). Берётся с запасом: оценка не должна занижать.
FACES_PER_CHUNK = {'minecraft:overworld': (3100, 5700), 'minecraft:the_nether': (2600, 4800), 'minecraft:the_end': (300, 600)}
LOD_FACES_PER_CHUNK = 150            # дальний LOD по карте высот (колонны stride 2): измерено ≈ 60–120 граней на чанк
SCENE_BYTES_PER_FACE = 180           # ОЗУ Blender на грань (вершины после сварки, рёбра, углы, UV, цвет, нормали): измерено 160–180
FACE_BUDGET_CAP = 16_000_000         # потолок граней полной детализации: вьюпорт (≈ 140 Б на грань в видеопамяти, 2 треугольника на грань) остаётся отзывчивым
_RAM_CACHE = None
SCENE_RAM_FRACTION = 0.25            # доля ОЗУ под меши полной детализации (остальное — воксели, Blender, текстуры)


def auto_chunks_per_object(n_chunks):
    """Чанков по стороне в объекте Blender для «Auto»: до 16×16 чанков — по объекту на чанк (быстрые правки), дальше крупнее —
    тысячи объектов тормозят вьюпорт и аутлайнер сильнее, чем пересборка группы при правке."""
    n = int(n_chunks)
    if n <= 256:
        return 1
    if n <= 1024:
        return 2
    if n <= 4096:
        return 4
    return 8


def faces_per_chunk(dimension, greedy=True):
    f = FACES_PER_CHUNK.get(dimension, FACES_PER_CHUNK['minecraft:overworld'])
    return f[0] if greedy else f[1]


def face_budget(ram=None):
    """Сколько граней полной детализации можно держать в сцене: доля ОЗУ, но не больше FACE_BUDGET_CAP."""
    if ram is None:
        global _RAM_CACHE
        if _RAM_CACHE is None:
            _RAM_CACHE = total_ram_bytes() or 0          # панель рисуется часто: объём ОЗУ читается один раз
        ram = _RAM_CACHE
    if not ram:
        return FACE_BUDGET_CAP
    return int(min(FACE_BUDGET_CAP, ram * SCENE_RAM_FRACTION / SCENE_BYTES_PER_FACE))


def auto_lod(dimension, nx, nz, greedy=True, cpo=1, ram=None):
    """Дальний LOD для «Auto»: ('OFF', None), если вся область в полной детализации укладывается в бюджет граней, иначе ('HEIGHTMAP', радиус) —
    радиус полной детализации в чанках вокруг центра (группы объектов округляют его вверх до границы группы, это учтено). Воксели и сам мир
    от этого не меняются: правки, Update Layers и перенос центра детализации («Full Detail Here») работают со всеми блоками."""
    fpc = faces_per_chunk(dimension, greedy)
    budget = face_budget(ram)
    n = int(nx) * int(nz)
    if n * fpc <= budget:
        return 'OFF', None
    cpo = max(1, int(cpo))
    big = max(int(nx), int(nz))

    def side(r):                                  # сторона полной детализации с округлением до групп: (2r+1) + до 2·(cpo−1) с краёв
        return min(big, 2 * r + 1 + 2 * (cpo - 1))

    r = 2
    while side(r) < big and side(r + 1) ** 2 * fpc <= budget:
        r += 1
    return 'HEIGHTMAP', r


def scene_estimate(dimension, nx, nz, greedy=True, lod_mode='OFF', lod_near=16, cpo=1):
    """(грани, байты) сцены для настроек вида — для подписи в панели и проверки перед генерацией."""
    fpc = faces_per_chunk(dimension, greedy)
    n = int(nx) * int(nz)
    if lod_mode == 'OFF':
        full = n
    else:
        side_x = min(int(nx), 2 * int(lod_near) + 1 + 2 * (max(1, int(cpo)) - 1))
        side_z = min(int(nz), 2 * int(lod_near) + 1 + 2 * (max(1, int(cpo)) - 1))
        full = side_x * side_z
    faces = full * fpc + (n - full) * LOD_FACES_PER_CHUNK
    return faces, faces * SCENE_BYTES_PER_FACE


def process_memory():
    """(текущий RSS, пиковый RSS) процесса в байтах; (0, 0), если платформа не поддержана."""
    try:
        if sys.platform.startswith('linux'):
            with open('/proc/self/statm') as f:
                rss = int(f.read().split()[1]) * os.sysconf('SC_PAGE_SIZE')
            peak = rss
            with open('/proc/self/status') as f:
                for ln in f:
                    if ln.startswith('VmHWM:'):
                        peak = int(ln.split()[1]) * 1024
            return rss, peak
        if sys.platform == 'darwin':
            import resource
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss          # на macOS — байты
            return peak, peak
        if sys.platform.startswith('win'):
            class PMC(ctypes.Structure):
                _fields_ = [('cb', ctypes.c_ulong), ('PageFaultCount', ctypes.c_ulong), ('PeakWorkingSetSize', ctypes.c_size_t),
                            ('WorkingSetSize', ctypes.c_size_t), ('QuotaPeakPagedPoolUsage', ctypes.c_size_t), ('QuotaPagedPoolUsage', ctypes.c_size_t),
                            ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t), ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                            ('PagefileUsage', ctypes.c_size_t), ('PeakPagefileUsage', ctypes.c_size_t)]
            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            h = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                return int(pmc.WorkingSetSize), int(pmc.PeakWorkingSetSize)
    except (OSError, ValueError, AttributeError, ImportError):
        pass
    return 0, 0
