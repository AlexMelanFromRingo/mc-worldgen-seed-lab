# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Язык и правила проекта

* Все тексты, комментарии, docs, сообщения коммитов и заметки релизов — **по-русски**; идентификаторы — как в оригинале.
* **Эталон правды — настоящий код игры**, а не cubiomes и не память. Утверждение о поведении игры подкрепляется `файл:строка` из `src/dec/<V>/` или результатом запуска (oracle, ванильный сервер). В docs — только измеренные цифры.
* Порт должен давать **результат, идентичный оригиналу, без упрощений**. Расхождение с сервером сначала классифицируется (баг модели или недетерминизм самой игры — см. ниже), а не маскируется.
* libmcgen пишется заново по математике/поведению, **без построчного копирования декомпилята**. Всё, что в игре лежит в датапаке, читается из pack-каталога; в C — только то, что в игре зашито в Java.
* Бит-точность: `-ffp-contract=off`, без `-ffast-math`/FMA. Две численные ветки: 26.1/26.2 (`double`) и 26.3+ (`float`, `NoiseStack`), выбор по `McVersion` (`engine/mc_common.h`).
* Материалы Mojang (`jars/`, `src/`, `run/`) и `refs/` — вне git. Код Mojang с 26.1 не обфусцирован; декомпилят Vineflower — `src/dec/<V>/net/minecraft/...`. Сравнивая версии, сравнивайте **весь** `net/minecraft` (например, `Mth` лежит в `util`, не в `world/level`).

## Окружение и подготовка

Linux/WSL2, gcc, Python 3 + numpy, JDK 25, CUDA 12 (необязательно, `sm_89`), Blender 4.5.14 и 5.2.2 в `~/tools/blender-<v>-linux-x64/`. Перф-профилирование в WSL — `valgrind --tool=callgrind` (`perf` недоступен).

```bash
make setup V="26.1 26.2 26.3"          # jar Mojang → датапак src/data-<V>, библиотеки src/bundle-<V>, декомпилят src/dec/<V>
python3 tools/make_pack.py 26.3 [26.1 26.2 26.4-snapshot-2]   # run/pack-<V> (данные для libmcgen) и run/assets-<V> (ресурсы клиента)
export MCGEN_ROOT=$PWD                 # бинарники engine/crack ищут data/ здесь
```
`run/` (pack-каталоги, эталонные миры `run/gt/…`, серверы) создаётся инструментами и может отсутствовать — пересоздавать, а не искать в git. Версии: `26.1`, `26.2`, `26.3`, `26.4-snapshot-2`.

## Сборка и тесты

```bash
make libmcgen                          # libmcgen/build/{libmcgen.so,libmcgen.a,mcgen-cli}; свой каталог: make -C libmcgen B=build_x
make -C libmcgen test                  # быстрые самопроверки (нужен run/pack-26.3)
make -C libmcgen gpu                   # необязательная libmcgen_cuda (gpu/build.sh); make -C libmcgen g9 — ворота GPU = CPU
make libmcgen-all                      # 4 платформы через zig cc (libmcgen/build.py)
python3 tools/build_extension.py [--build-libs] [--test 4.5,5.2]   # blender/dist/mcgen-*.zip
make mcquery && tools/mcquery 26.3 ow 12345 0 0 8 8 16             # биомы/климат движка engine/
make crack ARCH=sm_89 | make crack-cpu                              # crack/bin/*
make oracle V=26.3 && oracle/run.sh 26.3 serve                      # Java-эталон на классах игры
python3 tests/diff_biomes.py --versions 26.3 --dims overworld --seeds 3 --size 32
```

Аддон:
```bash
python3 blender/tests/addon/run_tests.py [--blender 4.5,5.2] [--backend mock,lib] [--skip-core]   # вся матрица
python3 blender/tests/addon/test_core.py -v TestCase.test_name                                  # один тест ядра без Blender
```
Не запускать два `run_tests.py` одновременно (общий кэш). Python-замеры через аддон по умолчанию грузят `blender/mcgen_addon/lib/linux-x64/libmcgen.so` (старую копию) — для свежего кода задавать `MCGEN_LIB=libmcgen/build/libmcgen.so` (и `MCGEN_CUDA_LIB=…`). Тест не вставлять между `@unittest.skipUnless` и `def`.

Сверка с настоящим сервером (ворота G1…G9, скрипты `libmcgen/tests/g*_*.py`, инструменты `tools/gt/`):
```bash
python3 tools/gt/gen_world.py --version 26.3 --variant features --dim overworld --seed 8675309 --cx 0 --cz 0 --radius 6 [--tag x --force]
python3 tools/gt/diff.py --ref run/gt/26.3/<вариант>/<мир> --mcr ours.mcr          # блок-в-блок; --vs-world — эталон против эталона
python3 tools/gt/determinism.py --version 26.3 --variant features ...               # повторный прогон сервера и сравнение
```
Варианты (`datapack.py --list`): `raw`, `veins`, `surface`, `carvers`, `features`, `full`, `feature:<id>`, `structure:<id>` — стадии изолируются датапаком. Сервер — один на машину (`flock /tmp/mcgen-server.lock`); памяти хоста мало для двух серверов параллельно. Не использовать `pkill -f`/`pgrep -f` с шаблоном из собственной команды (находит/убивает саму оболочку) — ждать по файлу-маркеру.

## Архитектура (большая картина)

* `engine/` — заголовочный C (host+device): `mc_rng.h` (LCG, Xoroshiro, позиционные фабрики), `mc_noise.h` (NormalNoise DOUBLE/FLOAT), `mc_climate.h`, `mc_biomes.h` (порт `Climate.RTree`), `mc_end.h`, `mc_data.h` (данные из `data/`). Общая основа для `tools/mcquery`, `crack/` и libmcgen.
* `crack/` — CUDA/OpenMP-краккеры seed (структуры 48 бит → lift до 64, биомы, слаймы, пиллары, шахты, бедрок Незера); описание и замеры — `docs/20–23`.
* `oracle/` — Java-процесс на настоящих классах Mojang, отвечает на запросы (биомы, df, высоты, старты структур) для дифф-тестов.
* `libmcgen/` — полный генератор мира, C11 без зависимостей; публичный ABI — `include/mcgen.h` (`McGen` неизменяем и потокобезопасен → `McWorld` → `mcgen_generate_region` → `McRegion` с u16-блоками `[y][z][x]`, биомами, картами высот). Стадии маской: BIOMES < TERRAIN (`terrain*.c`, density-функции `df_*.c`) < SURFACE (`surface.c`) < CARVERS (`carver.c`) < FEATURES (`feature*.c`, регистрация — `feature_register_all()`; новая фича = `feature_<группа>.c` + строка там) < STRUCTURES (`structure*.c`, `jigsaw.c`, `template.c`, `processor.c`, `structures/<имя>.c`); затем пост-обработка (`structure_post.c` `update_shape`, `fluidpp.c` растекание жидкостей — всегда последним шагом, `light.c`). `region.c` оркестрирует область + гало соседей. Мешер — `src/mesh/mesh.c` (`mcmesh_*`, вызывается из аддона). Тонкие настройки — `tweaks.json` → `gen/mcgen_tweaks_table.h` (`gen_tweaks.py`). Дамп MCR1 — формат в `libmcgen/README.md`, Python-читатель `tools/gt/mcr.py`.
* `blender/mcgen_addon/` — расширение Blender 4.2+: `core/` без `bpy` (мост ctypes `lib.py`, макет `mock.py`, `backend.py`, ресурсы пользователя `pack.py`, задачи `jobs.py`/`tasks.py`, адаптер сцены `w4_adapter.py`), `mesh/` (`mesher.py` поверх C-мешера, `lod.py`, `edit.py`), `render/` (`scene.py` SceneBuilder: меш на группу чанков, сварка, `materials.py`, PBR из атласа `assets/pbr.py`), `ui/`, `assets/` (blockstates/models/атлас из клиентского jar пользователя). Координаты: Blender = (x, −z, y). Ресурсы Mojang не кладутся в аддон — берутся из jar пользователя на лету.
* `tools/gt/` — эталоны ванильного сервера (`gen_world.py`, `datapack.py`, `anvil.py`, `diff.py`), запись расписания сервера (JFR `jfr/chunkgen.jfc`, `jfr_order.py`, `record_schedule.py` → `.mcsched`), Java-агент отладки `tools/gt/agent` (`-Ddbg.watch`, `-Ddbg.rm`, `-Ddbg.treeat`…), модель планировщика `sched_sim.py`.

## Недетерминизм декораций — обязательно знать

Рельеф, поверхность, карверы, биомы, старты построек у игры детерминированы. Стадия FEATURES (и блоки построек) зависит от порядка шагов соседних чанков, видимости света и событий выгрузки — это гонки потоков сервера, подробно в `docs/blender/nondeterminism.md`. Поэтому: «100 % против произвольного прогона» не определено; libmcgen по умолчанию использует модель планировщика (`feature_sched.c`), а точное воспроизведение конкретного прогона — по записанному расписанию (`MCGEN_FEATURES_SEQ=file`, `.mcsched`, `mcgen-cli --schedule`). Новое единичное расхождение сначала проверять сверкой попыток с сервером (агент + `MCGEN_TREE_TRACE[_AT]`/`MCGEN_ORE_TRACE`, запись JFR в том же прогоне), прежде чем искать баг модели.

## Производительность и память (уроки)

* Любая правка libmcgen «ради скорости/памяти» доказывается побайтной идентичностью: дампы `mcgen-cli … --out x.mcr` старой и новой сборки (`make -C libmcgen B=build_base` до правки) для 26.2/26.3 × overworld/the_nether/the_end должны совпадать `cmp`. Многопоточный вывод детерминирован — расхождение = баг.
* Внутри Blender `malloc/calloc` библиотеки — это jemalloc самого Blender (он экспортирует символы): большой `calloc` обнуляет всё вручную. Поэтому массив блоков региона выделяется прямо у ОС (`big_zalloc` в `region.c`: mmap/VirtualAlloc), а воздух (id 0) в нетронутую память не пишется (`blocks_fill_air`, проверка `st != st_air` в `terrain*.c`) — страницы над рельефом не выделяются.
* WSL2: первое касание страницы и `madvise` со сбросом TLB очень дороги; не делать системный вызов на каждый чанк (на 256×256 чанков это минуты системного времени). Смотреть `utime/stime` потоков в `/proc/<pid>/task/*/stat` — gdb/perf недоступны (ptrace_scope=1, нет perf).
* Замер аддона headless: `blender/tests/addon/perf_pipeline.py` (`run_tests.py --perf --perf-n N`); настройки вида *Auto* (`core/sysinfo.py`: `auto_chunks_per_object`, `auto_lod`, `scene_estimate`) рассчитаны по измеренным граням на чанк — при изменении мешера пересчитать `FACES_PER_CHUNK`.
* Проверка детерминизма самой игры без инструментов проекта: `tools/gt/vanilla_repeat.py --jar jars/server-<V>.jar --seed S --runs N --accept-eula` (пример и разбор причины — `docs/blender/nondeterminism.md` §0).

## Коммиты и релизы

* Коммит только через аудит: `git add -A && tools/audit_staged.sh && git commit …` (личные пути, ELF, файлы > 6 МБ). При находках аудита — не коммитить.
* Версия аддона — в `blender/mcgen_addon/blender_manifest.toml` и README. Релиз: `git push origin main`, затем `gh release create vX.Y.Z --target main` с четырьмя zip и контрольными суммами; заметки писать через `<<'EOF'` (неквотированный heredoc выполняет бэктики). В заметках прямо указывать, что не проверено (живые Windows/macOS).
* Для аддона: не «упрощать» мир (не отбрасывать замкнутые пещеры/невидимую геометрию) — мир строится 1:1; `shade_flat` медленный — использовать атрибут `sharp_face`; `img.colorspace_settings.name` ставить ДО `img.pixels`.
