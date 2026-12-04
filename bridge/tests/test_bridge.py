"""Юнит-тесты ядра моста. Всё синхронно — без потоков, без железа, без sleep.

Стратегия: `Bridge` получает управляемые зависимости — часы (FakeClock),
проверку живости (FakeLiveness) и сток снэпшотов (CollectingSink). Это позволяет
точно проверить автомат, порядок карточек, reaper, дебаунс-логику и формат JSON.
"""
import json
import os
import pathlib
import random
import sys
import types

import pytest

import bridge as b


# --- Тестовые дублёры ---------------------------------------------------------
class FakeClock:
    """Монотонные часы + сдвигающееся вместе с ними wall-время.

    Мосту нужны оба: монотонное — для дебаунса/возраста, абсолютное (мс) — для
    «брошенности» сессии и сравнения со временем из реестра Claude Code.
    """

    def __init__(self, start=1000.0, wall_start=1_700_000_000.0):
        self.t = start
        self.w = wall_start

    def __call__(self):
        return self.t

    def wall(self):
        return self.w

    def advance(self, dt):
        self.t += dt
        self.w += dt
        return self.t

    def advance_hours(self, hours):
        return self.advance(hours * 3600)


class FakeLiveness:
    """Считает живыми только pid из множества alive."""

    def __init__(self, alive=()):
        self.alive = set(alive)

    def __call__(self, pid):
        return pid in self.alive


class CollectingSink:
    def __init__(self):
        self.lines = []

    def send(self, line):
        self.lines.append(line)
        return True


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def liveness():
    return FakeLiveness()


@pytest.fixture
def sink():
    return CollectingSink()


def make_bridge(cfg, clock, liveness, sink, probe=lambda: None):
    """Мост с полностью управляемыми зависимостями.

    probe по умолчанию отдаёт None («реестра нет») — чтобы тесты никогда не
    заглядывали в реальный ~/.claude и оставались детерминированными.
    """
    return b.Bridge(cfg, sink=sink, clock=clock, is_alive=liveness,
                    wall_clock=clock.wall, registry_probe=probe)


@pytest.fixture
def bridge(clock, liveness, sink):
    return make_bridge(b.Config(max_sessions=6), clock, liveness, sink)


def ids(bridge):
    return [s["id"] for s in bridge.build_snapshot()["sessions"]]


def state_of(bridge, sid):
    return bridge.sessions[sid].state


# --- basename_of --------------------------------------------------------------
@pytest.mark.parametrize("cwd,expected", [
    ("/home/e/proj/worktree-4", "worktree-4"),
    ("/home/e/proj/worktree-4/", "worktree-4"),
    ("C:\\work\\bitrixpet", "bitrixpet"),
    ("C:\\work\\bitrixpet\\", "bitrixpet"),
    ("/single", "single"),
    ("", "session"),
    ("/", "session"),
    (None, "session"),
])
def test_basename_of(cwd, expected):
    assert b.basename_of(cwd) == expected


# --- transliterate ------------------------------------------------------------
@pytest.mark.parametrize("src,expected", [
    ("каталог", "katalog"),
    ("проект", "proekt"),
    ("Проект", "Proekt"),
    ("bitrixpet", "bitrixpet"),        # ASCII без изменений
    ("api-рефактор", "api-refaktor"),  # смесь
    ("щи", "shchi"),                    # многобуквенный маппинг
    ("объект", "obekt"),                # ъ выкидывается
    ("", ""),
])
def test_transliterate(src, expected):
    assert b.transliterate(src) == expected


def test_transliterate_drops_other_non_ascii():
    assert b.transliterate("café→π") == "caf"  # é, →, π невыразимы → выкинуты


# --- shorten_middle -----------------------------------------------------------
@pytest.mark.parametrize("s,n,expected", [
    ("short", 16, "short"),                 # короче лимита — как есть
    ("exactly-sixteen!", 16, "exactly-sixteen!"),  # ровно лимит
    ("feature-knowledgebase-migration-v2", 16, "feature-~tion-v2"),
    ("abcdefghijklmnop", 8, "abcd~nop"),
    ("toolongname", 3, "too"),              # слишком мало для маркера
    ("x", 0, ""),
])
def test_shorten_middle(s, n, expected):
    result = b.shorten_middle(s, n)
    assert result == expected
    assert len(result) <= n or n <= 0


def test_shorten_middle_keeps_worktrees_distinguishable():
    a = b.shorten_middle("feature-knowledgebase-migration-v2", 16)
    c = b.shorten_middle("feature-knowledgebase-migration-v3", 16)
    assert a != c  # общий префикс, но различимы по хвосту


# --- display_name (basename → транслит → обрезка) -----------------------------
def test_card_shows_session_title_not_folder(clock, liveness, sink):
    """На карточке — название сессии из реестра, каталог лишь запасной вариант.

    Сессий в одном репозитории обычно несколько, и по имени каталога все карточки
    выглядели одинаково. Название режется с хвоста: это фраза, смысл в её начале.
    """
    br = make_bridge(b.Config(max_sessions=6, name_max=16), clock, liveness, sink)
    br.handle_event({"session_id": "s1", "event": "start", "cwd": "/work/Claudiki"})
    s = br.sessions["s1"]
    assert br.card_name(s) == "Claudiki", "без названия остаётся каталог"

    s.reg_name = "тест, что название выводится"
    assert br.card_name(s) == "тест, что назва~", "длинное название режется с хвоста"
    assert len(br.card_name(s)) <= 16

    s.reg_name = "Короткое"
    assert br.card_name(s) == "Короткое", "короткое название не трогаем"

    s.reg_name = "   "
    assert br.card_name(s) == "Claudiki", "пустое название — не название"


def test_display_name_cyrillic_and_long():
    # Кириллица едет на экран как есть: у прошивки свой шрифт, транслит больше не нужен
    assert b.display_name("/home/e/проекты/каталог", 16) == "каталог"
    long = b.display_name("/repo/.worktrees/feature-knowledgebase-migration-v2", 16)
    assert long == "feature-~tion-v2" and len(long) <= 16


# --- coerce_pid ---------------------------------------------------------------
@pytest.mark.parametrize("value,expected", [
    (None, None),
    (123, 123),
    ("456", 456),
    ("nan", None),
    (object(), None),
    (12.9, 12),
])
def test_coerce_pid(value, expected):
    assert b.coerce_pid(value) == expected


# --- Автомат: start и переходы ------------------------------------------------
def test_handle_event_stores_display_name(bridge):
    # кириллица сохраняется как есть, длинное worktree-имя режется по центру
    bridge.handle_event({"session_id": "ru", "event": "start", "cwd": "/home/e/проекты/каталог"})
    assert bridge.sessions["ru"].name == "каталог"
    bridge.handle_event({"session_id": "wt", "event": "start",
                         "cwd": "/repo/.worktrees/feature-knowledgebase-migration-v2"})
    assert bridge.sessions["wt"].name == "feature-~tion-v2"


def test_start_creates_idle_session(bridge):
    dirty = bridge.handle_event({"session_id": "a", "event": "start",
                                 "cwd": "/p/proj", "pid": 42})
    assert dirty is True
    assert bridge.sessions["a"].state == b.IDLE
    assert bridge.sessions["a"].name == "proj"
    assert bridge.sessions["a"].pid == 42


@pytest.mark.parametrize("event,code", [
    ("working", b.WORKING),
    ("waiting", b.WAITING),
    ("idle", b.IDLE),
    ("error", b.ERROR),
])
def test_state_transitions(bridge, event, code):
    bridge.handle_event({"session_id": "a", "event": "start", "cwd": "/p/x"})  # старт → IDLE
    dirty = bridge.handle_event({"session_id": "a", "event": event})
    assert state_of(bridge, "a") == code
    # грязный только если состояние реально изменилось (старт уже IDLE)
    assert dirty is (code != b.IDLE)


def test_repeated_same_state_not_dirty(bridge):
    bridge.handle_event({"session_id": "a", "event": "start", "cwd": "/p/x"})
    assert bridge.handle_event({"session_id": "a", "event": "working"}) is True
    # повтор того же состояния не помечает грязным
    assert bridge.handle_event({"session_id": "a", "event": "working"}) is False


def test_start_again_resets_to_idle_and_updates(bridge):
    bridge.handle_event({"session_id": "a", "event": "start", "cwd": "/p/old", "pid": 1})
    bridge.handle_event({"session_id": "a", "event": "error"})
    bridge.handle_event({"session_id": "a", "event": "start", "cwd": "/p/new", "pid": 2})
    s = bridge.sessions["a"]
    assert s.state == b.IDLE and s.name == "new" and s.pid == 2


def test_unknown_event_ignored(bridge):
    bridge.handle_event({"session_id": "a", "event": "start", "cwd": "/p/x"})
    assert bridge.handle_event({"session_id": "a", "event": "flying"}) is False
    assert state_of(bridge, "a") == b.IDLE


def test_event_without_session_id_ignored(bridge):
    assert bridge.handle_event({"event": "working"}) is False
    assert bridge.sessions == {}


def test_unknown_session_created_on_the_fly(bridge):
    # не-start событие для незнакомой сессии → создаём с state из события и pid=None
    dirty = bridge.handle_event({"session_id": "z", "event": "waiting", "cwd": "/p/mcp"})
    assert dirty is True
    s = bridge.sessions["z"]
    assert s.state == b.WAITING and s.pid is None and s.name == "mcp"


def test_end_removes_session(bridge):
    bridge.handle_event({"session_id": "a", "event": "start", "cwd": "/p/x"})
    assert bridge.handle_event({"session_id": "a", "event": "end"}) is True
    assert "a" not in bridge.sessions


def test_end_unknown_session_not_dirty(bridge):
    assert bridge.handle_event({"session_id": "ghost", "event": "end"}) is False


def test_garbage_pid_becomes_none(bridge):
    bridge.handle_event({"session_id": "a", "event": "start", "cwd": "/p/x", "pid": "oops"})
    assert bridge.sessions["a"].pid is None


# --- Снэпшот ------------------------------------------------------------------
def test_snapshot_stable_order_by_first_seen(bridge, clock):
    for sid in ("first", "second", "third"):
        clock.advance(1)
        bridge.handle_event({"session_id": sid, "event": "start", "cwd": f"/p/{sid}"})
    # обновление статуса не меняет порядок
    bridge.handle_event({"session_id": "first", "event": "working"})
    assert ids(bridge) == ["first", "second", "third"]


def test_snapshot_respects_max_sessions(clock, liveness, sink):
    # при переполнении на экран идут САМЫЕ СВЕЖИЕ, а не самые старые: старые
    # брошенные сессии не должны вытеснять те, где сейчас работают
    cfg = b.Config(max_sessions=3)
    br = make_bridge(cfg, clock, liveness, sink)
    for i in range(6):
        clock.advance(1)
        br.handle_event({"session_id": f"s{i}", "event": "idle", "cwd": f"/p/{i}"})
    snap = br.build_snapshot()
    assert len(snap["sessions"]) == 3
    # выбраны свежие (s3..s5), а разложены по времени появления — карточки не прыгают
    assert [s["id"] for s in snap["sessions"]] == ["s3", "s4", "s5"]


def test_duplicate_names_get_session_suffix(clock, liveness, sink):
    # два claude в одном репо → одинаковый basename → добавляем суффикс session_id
    cfg = b.Config(max_sessions=6)
    br = make_bridge(cfg, clock, liveness, sink)
    br.handle_event({"session_id": "99ce5dce-aaaa", "event": "working", "cwd": "/x/Claudiki"})
    br.handle_event({"session_id": "8d7d7c21-bbbb", "event": "waiting", "cwd": "/x/Claudiki"})
    # id в снэпшоте укорочен (буфер прошивки id[24]), поэтому сверяем по имени
    names = sorted(s["name"] for s in br.build_snapshot()["sessions"])
    assert names == ["Claudiki#8d7d", "Claudiki#99ce"]


def test_unique_names_keep_no_suffix(bridge):
    bridge.handle_event({"session_id": "a1", "event": "idle", "cwd": "/x/alpha"})
    bridge.handle_event({"session_id": "b2", "event": "idle", "cwd": "/x/beta"})
    names = {s["name"] for s in bridge.build_snapshot()["sessions"]}
    assert names == {"alpha", "beta"}  # без суффиксов


def test_duplicate_long_names_stay_within_limit(clock, liveness, sink):
    cfg = b.Config(max_sessions=6, name_max=16)
    br = make_bridge(cfg, clock, liveness, sink)
    cwd = "/repo/.worktrees/feature-knowledgebase-migration"
    br.handle_event({"session_id": "aaaa1111", "event": "working", "cwd": cwd})
    br.handle_event({"session_id": "bbbb2222", "event": "working", "cwd": cwd})
    for s in br.build_snapshot()["sessions"]:
        assert len(s["name"]) <= 16


# --- Суб-агенты ---------------------------------------------------------------
def test_subagent_increment_decrement(bridge):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    assert bridge.handle_event({"session_id": "a", "event": "subagent"}) is True
    assert bridge.sessions["a"].subagents == 1
    bridge.handle_event({"session_id": "a", "event": "subagent"})
    assert bridge.sessions["a"].subagents == 2
    bridge.handle_event({"session_id": "a", "event": "subagent_done"})
    assert bridge.sessions["a"].subagents == 1


def test_subagent_done_floors_at_zero(bridge):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    bridge.handle_event({"session_id": "a", "event": "subagent_done"})
    assert bridge.sessions["a"].subagents == 0


def test_working_preserves_subagents(bridge):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    bridge.handle_event({"session_id": "a", "event": "subagent"})
    bridge.handle_event({"session_id": "a", "event": "working"})   # PostToolUse — не сбрасывает
    assert bridge.sessions["a"].subagents == 1


def test_idle_preserves_subagents(bridge):
    # Субагенты фоновые: Stop родителя (idle) приходит, пока они ещё работают.
    # Пузырьки должны пережить конец хода — декремент только по subagent_done.
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    bridge.handle_event({"session_id": "a", "event": "subagent"})
    bridge.handle_event({"session_id": "a", "event": "subagent"})
    assert bridge.handle_event({"session_id": "a", "event": "idle"}) is True
    assert bridge.sessions["a"].subagents == 2 and bridge.sessions["a"].state == b.IDLE


def test_background_subagent_survives_parent_stop(bridge):
    # Полный жизненный цикл фонового субагента: spawn → Stop родителя (серый,
    # пузырёк жив) → PostToolUse субагента (снова WORKING) → финальный SubagentStop.
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    bridge.handle_event({"session_id": "a", "event": "subagent"})
    bridge.handle_event({"session_id": "a", "event": "idle", "subs": 1})   # Stop родителя
    snap = {s["id"]: s for s in bridge.build_snapshot()["sessions"]}
    assert snap["a"]["state"] == b.IDLE and snap["a"]["sub"] == 1
    bridge.handle_event({"session_id": "a", "event": "working"})    # PostToolUse субагента
    assert bridge.sessions["a"].subagents == 1
    bridge.handle_event({"session_id": "a", "event": "subagent_done", "subs": 0})
    assert bridge.sessions["a"].subagents == 0
    assert "sub" not in {s["id"]: s for s in bridge.build_snapshot()["sessions"]}["a"]


def test_intermediate_subagent_stop_keeps_bubble(bridge):
    # SubagentStop срабатывает на каждую остановку субагента, в т.ч. промежуточную
    # (у него живые фоновые дети → в background_tasks он ещё running). Пузырёк
    # должен пережить такой «ложный финиш» благодаря абсолютному subs из конверта.
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    bridge.handle_event({"session_id": "a", "event": "subagent"})
    bridge.handle_event({"session_id": "a", "event": "subagent_done", "subs": 1})
    assert bridge.sessions["a"].subagents == 1
    bridge.handle_event({"session_id": "a", "event": "subagent_done", "subs": 0})
    assert bridge.sessions["a"].subagents == 0


def test_subagent_done_without_subs_falls_back_to_decrement(bridge):
    # Старая обёртка (конверт без background_tasks) → прежний декремент.
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    bridge.handle_event({"session_id": "a", "event": "subagent"})
    bridge.handle_event({"session_id": "a", "event": "subagent_done"})
    assert bridge.sessions["a"].subagents == 0


def test_idle_subs_sync_clears_leaked_counter(bridge):
    # Утёкший счётчик (потерянный SubagentStop) лечится синхронизацией на Stop.
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    bridge.handle_event({"session_id": "a", "event": "subagent"})
    bridge.handle_event({"session_id": "a", "event": "subagent"})
    assert bridge.handle_event({"session_id": "a", "event": "idle", "subs": 0}) is True
    assert bridge.sessions["a"].subagents == 0


def test_subs_ignores_garbage(bridge):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    bridge.handle_event({"session_id": "a", "event": "subagent"})
    bridge.handle_event({"session_id": "a", "event": "idle", "subs": "мусор"})
    assert bridge.sessions["a"].subagents == 1   # некорректный subs — игнор, счётчик цел


def test_start_resets_subagents(bridge):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    bridge.handle_event({"session_id": "a", "event": "subagent"})
    bridge.handle_event({"session_id": "a", "event": "start", "cwd": "/p/x"})
    assert bridge.sessions["a"].subagents == 0


def test_compact_start_keeps_state_and_subagents(bridge):
    """Автокомпакт шлёт SessionStart(source=compact) посреди работы команды.

    Живой случай: SubagentStop привёз subs=8, через 4с компакт обнулил счётчик и
    поставил IDLE — пузырьки работающих teammate пропали с экрана.
    """
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    bridge.handle_event({"session_id": "a", "event": "subagent_done", "subs": 8})
    assert bridge.handle_event({"session_id": "a", "event": "start", "cwd": "/p/x",
                                "pid": 77, "source": "compact"}) is False
    s = bridge.sessions["a"]
    assert s.subagents == 8 and s.state == b.WORKING and s.pid == 77


def test_compact_start_of_unknown_session_creates_it(bridge):
    assert bridge.handle_event({"session_id": "n", "event": "start", "cwd": "/p/x",
                                "source": "compact"}) is True
    assert bridge.sessions["n"].state == b.IDLE


def test_subagent_unknown_session_created_working(bridge):
    assert bridge.handle_event({"session_id": "z", "event": "subagent", "cwd": "/p/mcp"}) is True
    assert bridge.sessions["z"].subagents == 1 and bridge.sessions["z"].state == b.WORKING


def test_snapshot_includes_sub_and_omits_zero(bridge):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/proj"})
    assert "sub" not in bridge.build_snapshot()["sessions"][0]   # 0 → не шлём
    bridge.handle_event({"session_id": "a", "event": "subagent"})
    assert bridge.build_snapshot()["sessions"][0]["sub"] == 1


def test_snapshot_sub_capped_at_5(bridge):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/proj"})
    for _ in range(9):
        bridge.handle_event({"session_id": "a", "event": "subagent"})
    assert bridge.build_snapshot()["sessions"][0]["sub"] == 5   # в снэпшоте кап 5
    assert bridge.sessions["a"].subagents == 9                   # внутри — реальное число


def test_snapshot_field_shape(bridge):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/proj"})
    snap = bridge.build_snapshot()
    assert snap["v"] == 1
    assert snap["sessions"][0] == {"id": "a", "name": "proj", "state": b.WORKING}


def test_snapshot_line_is_compact_json_with_newline(bridge):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/proj"})
    line = bridge.snapshot_line()
    assert line.endswith("\n")
    assert ", " not in line and ": " not in line  # компактно, без пробелов
    assert json.loads(line) == bridge.build_snapshot()


# --- Reaper -------------------------------------------------------------------
def test_reap_removes_dead_pids(bridge, liveness):
    liveness.alive = {100}
    bridge.handle_event({"session_id": "live", "event": "start", "cwd": "/p/a", "pid": 100})
    bridge.handle_event({"session_id": "dead", "event": "start", "cwd": "/p/b", "pid": 200})
    removed = bridge.reap()
    assert removed == ["dead"]
    assert "live" in bridge.sessions and "dead" not in bridge.sessions


def test_reap_keeps_sessions_without_pid(bridge):
    bridge.handle_event({"session_id": "nopid", "event": "waiting", "cwd": "/p/a"})
    assert bridge.reap() == []
    assert "nopid" in bridge.sessions


def test_reap_no_dead_returns_empty(bridge, liveness):
    liveness.alive = {100}
    bridge.handle_event({"session_id": "live", "event": "start", "cwd": "/p/a", "pid": 100})
    assert bridge.reap() == []


# --- push / дебаунс-коалессинг ------------------------------------------------
def test_push_sends_one_snapshot(bridge, sink):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    assert bridge.push() is True
    assert len(sink.lines) == 1
    assert json.loads(sink.lines[0])["sessions"][0]["id"] == "a"


def test_push_diag_logs_and_counts(caplog):
    import logging
    cfg = b.Config(diag=True)
    clock = FakeClock()
    br = make_bridge(cfg, clock, FakeLiveness(), CollectingSink())
    br.handle_event({"session_id": "a", "event": "working", "cwd": "/p/proj"})
    with caplog.at_level(logging.INFO, logger="octo.bridge"):
        assert br.push("event") is True
        clock.advance(1.234)
        br.push("heartbeat")
    assert br._push_n == 2
    assert "PUSH #1 reason=event" in caplog.text
    assert "n=1" in caplog.text and "proj:W" in caplog.text
    assert "dt=1234ms" in caplog.text  # интервал между пушами виден в логе


def test_push_no_diag_is_silent(bridge, sink, caplog):
    import logging
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/x"})
    with caplog.at_level(logging.INFO, logger="octo.bridge"):
        bridge.push()
    assert "PUSH #" not in caplog.text  # без OCTO_DIAG — тихо
    assert len(sink.lines) == 1


def test_multiple_events_coalesce_into_one_push(bridge, sink):
    # серия событий → мост «грязный», но пуш читает состояние один раз → одна строка
    for ev in ("working", "waiting", "idle", "error"):
        bridge.handle_event({"session_id": "a", "event": ev, "cwd": "/p/x"})
    bridge.push()
    assert len(sink.lines) == 1
    assert json.loads(sink.lines[0])["sessions"][0]["state"] == b.ERROR


# --- Config из окружения ------------------------------------------------------
def test_config_defaults(monkeypatch):
    for k in list(os.environ):
        if k.startswith("OCTO_"):
            monkeypatch.delenv(k, raising=False)
    cfg = b.Config()
    assert cfg.port == 8787
    assert cfg.serial_port == "auto"
    assert cfg.max_sessions == 6
    assert cfg.mock is False


def test_config_from_env(monkeypatch):
    monkeypatch.setenv("OCTO_BRIDGE_PORT", "9999")
    monkeypatch.setenv("OCTO_SERIAL_PORT", "COM7")
    monkeypatch.setenv("OCTO_MAX_SESSIONS", "2")
    monkeypatch.setenv("OCTO_MOCK", "1")
    cfg = b.Config()
    assert cfg.port == 9999 and cfg.serial_port == "COM7"
    assert cfg.max_sessions == 2 and cfg.mock is True


# --- parse_event_body ---------------------------------------------------------
def test_parse_event_body_empty():
    assert b.parse_event_body(b"") == {}


def test_parse_event_body_valid():
    assert b.parse_event_body(b'{"event":"idle"}') == {"event": "idle"}


def test_parse_event_body_invalid_raises():
    with pytest.raises(json.JSONDecodeError):
        b.parse_event_body(b"not json")


# --- pid_alive (реальная ОС) --------------------------------------------------
def test_pid_alive_none_is_true():
    assert b.pid_alive(None) is True


def test_pid_alive_self_is_true():
    assert b.pid_alive(os.getpid()) is True


def test_pid_alive_bogus_is_false():
    assert b.pid_alive(999_999_999) is False


def test_pid_alive_unreaped_child_is_false():
    """Вышедший, но не прибранный родителем процесс — мёртв (PhpStorm Light после /exit)."""
    import subprocess
    import time

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        deadline = time.monotonic() + 5
        while b.pid_alive(child.pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert b.pid_alive(child.pid) is False
    finally:
        child.wait()


class _FakeProc:
    def __init__(self, status="running", mem_exc=None):
        self._status, self._mem_exc = status, mem_exc

    def status(self):
        return self._status

    def memory_info(self):
        if self._mem_exc:
            raise self._mem_exc


@pytest.mark.parametrize("proc, alive", [
    (_FakeProc(), True),
    (_FakeProc(status="zombie"), False),
    (_FakeProc(status="idle", mem_exc=b.psutil.NoSuchProcess(1)), False),
    (_FakeProc(mem_exc=b.psutil.AccessDenied(1)), True),
])
def test_pid_alive_psutil_statuses(monkeypatch, proc, alive):
    monkeypatch.setattr(b.psutil, "Process", lambda pid: proc)
    assert b.pid_alive(1) is alive


# --- LoggingSink --------------------------------------------------------------
def test_logging_sink_returns_false():
    assert b.LoggingSink().send("{}\n") is False


# --- autodetect_port ----------------------------------------------------------
def _port(device, vid=None, pid=None, desc=""):
    return types.SimpleNamespace(device=device, vid=vid, pid=pid, description=desc)


def test_autodetect_prefers_known_usb_id():
    ports = [_port("COM1", 0x1111, 0x2222), _port("COM5", 0x1A86, 0x7523)]  # CH340
    assert b.autodetect_port(lambda: ports) == "COM5"


def test_autodetect_single_usb_port_fallback():
    # единственный USB-порт с неизвестным VID — берём: скорее всего это и есть плата
    assert b.autodetect_port(lambda: [_port("COM9", 0x9999, 0x1)]) == "COM9"


def test_autodetect_ignores_port_without_vid():
    # COM1 на материнке существует всегда. Мост однажды «нашёл» его при отключённой
    # плате, открыл и молча сыпал снэпшоты в никуда — экран просто не обновлялся.
    assert b.autodetect_port(lambda: [_port("COM1")]) is None


def test_autodetect_picks_usb_over_motherboard_port():
    ports = [_port("COM1"), _port("COM3", 0x1A86, 0x7523)]      # COM1 без VID, COM3 CH340
    assert b.autodetect_port(lambda: ports) == "COM3"


def test_autodetect_unknown_usb_wins_over_legacy_port():
    ports = [_port("COM1"), _port("COM4", 0xDEAD, 0xBEEF)]      # неизвестный, но USB
    assert b.autodetect_port(lambda: ports) == "COM4"


def test_autodetect_ambiguous_returns_none():
    ports = [_port("COM1", 0x1, 0x1), _port("COM2", 0x2, 0x2)]
    assert b.autodetect_port(lambda: ports) is None


def test_autodetect_no_ports_returns_none():
    assert b.autodetect_port(lambda: []) is None


# --- SerialSink с фейковым serial ---------------------------------------------
class FakePort:
    def __init__(self, fail_write=False):
        self.is_open = True
        self.written = []
        self.fail_write = fail_write

    def write(self, data):
        if self.fail_write:
            raise IOError("boom")
        self.written.append(data)

    def flush(self):
        pass

    def close(self):
        self.is_open = False


@pytest.fixture
def fake_serial(monkeypatch):
    """Подменяет модульный serial фейком, отдающим заранее заданный порт."""
    holder = {"port": FakePort(), "raise_open": False}

    def Serial(port, baud, **kw):
        if holder["raise_open"]:
            raise IOError("cannot open")
        holder["port"].opened_as = port
        return holder["port"]

    monkeypatch.setattr(b, "serial", types.SimpleNamespace(Serial=Serial))
    return holder


def test_serialsink_writes_line(fake_serial):
    sink = b.SerialSink("COM3", 115200)
    assert sink.send("hello\n") is True
    assert fake_serial["port"].written == [b"hello\n"]


def test_serialsink_write_failure_recovers(fake_serial):
    fake_serial["port"] = FakePort(fail_write=True)
    sink = b.SerialSink("COM3", 115200)
    assert sink.send("x\n") is False
    assert sink._ser is None  # переоткроется на следующей отправке


def test_serialsink_open_failure_returns_false(fake_serial):
    fake_serial["raise_open"] = True
    sink = b.SerialSink("COM3", 115200)
    assert sink.send("x\n") is False


def test_serialsink_auto_uses_autodetect(fake_serial):
    sink = b.SerialSink("auto", 115200, list_ports_fn=lambda: [_port("COMX", 0x1A86, 0x7523)])
    assert sink.send("x\n") is True
    assert fake_serial["port"].opened_as == "COMX"


def test_serialsink_auto_no_device_returns_false(fake_serial):
    sink = b.SerialSink("auto", 115200, list_ports_fn=lambda: [])
    assert sink.send("x\n") is False


def test_serialsink_none_when_serial_missing(monkeypatch):
    monkeypatch.setattr(b, "serial", None)
    sink = b.SerialSink("COM3", 115200)
    assert sink.send("x\n") is False


# --- HTTP-сервер (интеграция в процессе, эфемерный порт) ----------------------
import threading  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402


def _serve(cfg_port=0):
    cfg = b.Config(port=cfg_port)
    server = b.bind_singleton(cfg)
    assert server is not None
    server.bridge = make_bridge(cfg, FakeClock(), FakeLiveness(), CollectingSink())
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


def _post(port, path, body):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    return urllib.request.urlopen(req, timeout=2)


def test_http_event_and_status_roundtrip():
    server, port = _serve()
    try:
        with _post(port, "/event",
                   json.dumps({"session_id": "a", "event": "working", "cwd": "/p/proj"}).encode()) as r:
            assert r.status == 200
            assert json.loads(r.read())["ok"] is True

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=2) as r:
            snap = json.loads(r.read())
        assert snap["v"] == 1
        assert snap["sessions"][0] == {"id": "a", "name": "proj", "state": b.WORKING}
    finally:
        server.shutdown()
        server.server_close()


def test_http_bad_json_still_returns_200():
    # хук не должен «зависнуть» — даже на мусоре сервер отвечает 200
    server, port = _serve()
    try:
        with _post(port, "/event", b"not json at all") as r:
            assert r.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_http_unknown_paths_404():
    server, port = _serve()
    try:
        with pytest.raises(urllib.error.HTTPError) as e1:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/nope", timeout=2)
        assert e1.value.code == 404
        with pytest.raises(urllib.error.HTTPError) as e2:
            _post(port, "/wrong", b"{}")
        assert e2.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_bind_singleton_second_instance_returns_none():
    server, port = _serve()
    try:
        assert b.bind_singleton(b.Config(port=port)) is None  # порт занят → второй инстанс None
    finally:
        server.shutdown()
        server.server_close()


def test_bind_singleton_reraises_other_oserror(monkeypatch):
    import errno

    def boom(*a, **k):
        raise OSError(errno.EACCES, "denied")

    monkeypatch.setattr(b, "ThreadingHTTPServer", boom)
    with pytest.raises(OSError):
        b.bind_singleton(b.Config(port=0))


# --- Фолбэк-ветки (без psutil, дефолтное автоопределение, кэш serial и пр.) ----
def test_pid_alive_without_psutil(monkeypatch):
    monkeypatch.setattr(b, "psutil", None)
    assert b.pid_alive(None) is True
    assert b.pid_alive(os.getpid()) is True
    assert b.pid_alive(999_999_999) is False


def test_autodetect_default_uses_real_comports():
    # без list_ports_fn берётся serial.tools.list_ports.comports — просто должно отработать
    result = b.autodetect_port()
    assert result is None or isinstance(result, str)


def test_autodetect_no_pyserial(monkeypatch):
    monkeypatch.setattr(b, "_list_ports", None)
    assert b.autodetect_port() is None


def test_serialsink_reuses_open_connection(fake_serial):
    sink = b.SerialSink("COM3", 115200)
    assert sink.send("a\n") is True
    assert sink.send("b\n") is True  # переиспользует уже открытый порт
    assert fake_serial["port"].written == [b"a\n", b"b\n"]


def test_serialsink_close_swallows_error(fake_serial):
    class BadClose(FakePort):
        def close(self):
            raise IOError("close failed")

    fake_serial["port"] = BadClose()
    sink = b.SerialSink("COM3", 115200)
    sink.send("x\n")       # открывает
    sink.close()            # не должно бросить, несмотря на ошибку close()
    assert sink._ser is None


def test_pid_updated_on_non_start_event(bridge):
    bridge.handle_event({"session_id": "a", "event": "start", "cwd": "/p/x"})  # pid=None
    assert bridge.sessions["a"].pid is None
    bridge.handle_event({"session_id": "a", "event": "working", "pid": 55})
    assert bridge.sessions["a"].pid == 55


# --- Отбор карточек: приоритет и брошенные сессии -----------------------------
def test_stale_idle_session_hidden(bridge, clock):
    bridge.handle_event({"session_id": "a", "event": "idle", "cwd": "/p/a"})
    clock.advance_hours(5)   # больше stale_idle_hours (дефолт 4)
    bridge.handle_event({"session_id": "b", "event": "idle", "cwd": "/p/b"})
    visible, hidden = bridge.select_visible()
    assert [s.session_id for s in visible] == ["b"]
    assert [s.session_id for s, _ in hidden] == ["a"]
    assert "idle 5.0ч" in hidden[0][1]


def test_short_stale_threshold_applies_only_to_idle(bridge, clock):
    # WAITING ждёт человека и по короткому порогу не скрывается
    for sid, event in (("w", "waiting"), ("e", "error"), ("k", "working"), ("i", "idle")):
        bridge.handle_event({"session_id": sid, "event": event, "cwd": f"/p/{sid}"})
    clock.advance_hours(10)     # > stale_idle_hours (4), но < stale_any_hours (24)
    _, hidden = bridge.select_visible()
    assert [s.session_id for s, _ in hidden] == ["i"]


def test_long_stale_threshold_applies_to_every_state(bridge, clock):
    # статус тоже протухает: «работает» сутки без событий — значит брошена
    for sid, event in (("w", "waiting"), ("e", "error"), ("k", "working")):
        bridge.handle_event({"session_id": sid, "event": event, "cwd": f"/p/{sid}"})
    clock.advance_hours(30)
    visible, hidden = bridge.select_visible()
    assert visible == []
    assert all("тишина 30.0ч" in reason for _, reason in hidden)


def test_stale_any_threshold_disabled_by_zero(clock, liveness, sink):
    br = make_bridge(b.Config(max_sessions=6, stale_any_hours=0), clock, liveness, sink)
    br.handle_event({"session_id": "k", "event": "working", "cwd": "/p/k"})
    clock.advance_hours(500)
    visible, hidden = br.select_visible()
    assert [s.session_id for s in visible] == ["k"] and hidden == []


def test_short_stale_threshold_disabled_by_zero(clock, liveness, sink):
    # нулём отключается только короткий порог; длинный (24ч) продолжает работать
    br = make_bridge(b.Config(max_sessions=6, stale_idle_hours=0), clock, liveness, sink)
    br.handle_event({"session_id": "a", "event": "idle", "cwd": "/p/a"})
    clock.advance_hours(10)
    visible, hidden = br.select_visible()
    assert [s.session_id for s in visible] == ["a"] and hidden == []
    clock.advance_hours(20)
    _, hidden = br.select_visible()
    assert [s.session_id for s, _ in hidden] == ["a"]


def test_session_without_activity_stamp_not_penalised(bridge, clock):
    # сессии из mock_loop не имеют last_active_ms — их нельзя считать брошенными
    bridge.handle_event({"session_id": "a", "event": "idle", "cwd": "/p/a"})
    bridge.sessions["a"].last_active_ms = 0.0
    clock.advance_hours(99)
    assert bridge.stale_reason(bridge.sessions["a"], clock.wall() * 1000) is None


def test_working_wins_slots_over_idle(clock, liveness, sink):
    br = make_bridge(b.Config(max_sessions=2), clock, liveness, sink)
    for sid in ("i1", "i2", "i3"):
        clock.advance(1)
        br.handle_event({"session_id": sid, "event": "idle", "cwd": f"/p/{sid}"})
    clock.advance(1)
    br.handle_event({"session_id": "busy", "event": "working", "cwd": "/p/busy"})
    clock.advance(1)
    br.handle_event({"session_id": "asks", "event": "waiting", "cwd": "/p/asks"})
    # WORKING важнее WAITING, WAITING важнее IDLE
    assert [s["id"] for s in br.build_snapshot()["sessions"]] == ["busy", "asks"]


def test_stale_session_hidden_even_with_free_slots(clock, liveness, sink):
    # слот остаётся пустым: «здесь никто не работает» — это правда, а карточка
    # трёхдневной давности только мешает читать экран
    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink)
    br.handle_event({"session_id": "old", "event": "idle", "cwd": "/p/old"})
    clock.advance_hours(50)
    br.handle_event({"session_id": "new", "event": "working", "cwd": "/p/new"})
    visible, hidden = br.select_visible()
    assert [s.session_id for s in visible] == ["new"]
    assert [s.session_id for s, _ in hidden] == ["old"]


def test_hidden_sessions_logged_once(bridge, clock, caplog):
    import logging
    br = bridge
    br.handle_event({"session_id": "a", "event": "idle", "cwd": "/p/a"})
    clock.advance_hours(9)
    br.handle_event({"session_id": "b", "event": "working", "cwd": "/p/b"})
    with caplog.at_level(logging.INFO, logger="octo.bridge"):
        br.build_snapshot()
        br.build_snapshot()   # heartbeat строит снэпшот раз в 5с — лог не должен плыть
    assert sum("не на экране" in r.message for r in caplog.records) == 1


def test_order_prefers_registry_started_ms(bridge, clock):
    # порядок на экране — по времени старта сессии, даже если мост узнал о ней позже
    bridge.handle_event({"session_id": "late-but-old", "event": "working", "cwd": "/p/a"})
    clock.advance(5)
    bridge.handle_event({"session_id": "early", "event": "working", "cwd": "/p/b"})
    bridge.sessions["late-but-old"].started_ms = 1.0          # родилась давно
    bridge.sessions["early"].started_ms = clock.wall() * 1000  # родилась только что
    assert ids(bridge) == ["late-but", "early"]                # id в снэпшоте укорочен


# --- Чтение реестра сессий Claude Code ----------------------------------------
def registry_fs(files):
    """Фейковая ФС для read_session_registry: {путь: dict|None}."""
    import fnmatch

    def lister(pattern):
        return [p for p in files if fnmatch.fnmatch(p, pattern)]

    def reader(path):
        # Пути внутри моста собираются через os.path.join, и на Windows в них
        # разделитель "\". Настоящий open() ест оба, поэтому и двойник должен —
        # иначе тесты реестра зелёные только на Linux.
        return files.get(path.replace("\\", "/"))

    return {"lister": lister, "reader": reader}


def test_read_registry_interactive_sessions():
    fs = registry_fs({
        "/r/sessions/100.json": {
            "pid": 100, "sessionId": "sid-a", "cwd": "/work/proj", "kind": "interactive",
            "name": "proj-a1", "status": "busy", "statusUpdatedAt": 1700, "startedAt": 1000,
            "procStart": "777",
        },
    })
    entries = b.read_session_registry("/r", **fs)
    assert entries == [{
        "session_id": "sid-a", "pid": 100, "cwd": "/work/proj", "kind": "interactive",
        "name": "proj-a1", "status": "busy", "status_ms": 1700.0, "started_ms": 1000.0,
        "proc_start": "777", "agent": None,
    }]


def test_read_registry_skips_broken_and_nameless():
    fs = registry_fs({
        "/r/sessions/1.json": None,                    # битый JSON
        "/r/sessions/2.json": {"pid": 2},              # нет sessionId
        "/r/sessions/3.json": {"sessionId": "ok"},
    })
    entries = b.read_session_registry("/r", **fs)
    assert [e["session_id"] for e in entries] == ["ok"]


def test_read_registry_roster_supplements_not_overwrites():
    # у фоновой сессии status есть только в sessions/, а живой PID воркера — в roster
    fs = registry_fs({
        "/r/sessions/900.json": {"pid": None, "sessionId": "bg", "status": "idle",
                                 "statusUpdatedAt": 500, "kind": "interactive"},
        "/r/daemon/roster.json": {"workers": {"bg8": {
            "sessionId": "bg", "pid": 900, "procStart": "42", "startedAt": 111,
            "cwd": "/work/bg"}}},
    })
    entry, = b.read_session_registry("/r", **fs)
    assert entry["pid"] == 900 and entry["proc_start"] == "42"
    assert entry["status"] == "idle" and entry["kind"] == "background"
    assert entry["started_ms"] == 111.0


def test_read_registry_roster_only_worker():
    fs = registry_fs({"/r/daemon/roster.json": {"updatedAt": 9, "workers": {
        "w": {"sessionId": "solo", "pid": 5, "cwd": "/w"},
        "bad": {"pid": 6},                     # без sessionId — пропуск
        "junk": "not a dict",
    }}})
    entries = b.read_session_registry("/r", **fs)
    assert [e["session_id"] for e in entries] == ["solo"]
    assert entries[0]["kind"] == "background" and entries[0]["status_ms"] == 9.0


def test_read_registry_jobs_only_enrich_known_sessions():
    # в jobs/ лежат и завершённые (state=done), и отложенные задания без процесса —
    # самостоятельным источником сессий они быть не могут
    fs = registry_fs({
        "/r/sessions/7.json": {"pid": 7, "sessionId": "live", "status": "idle"},
        "/r/jobs/live/state.json": {"sessionId": "live", "state": "blocked", "name": "фон"},
        "/r/jobs/gone/state.json": {"sessionId": "finished", "state": "done", "name": "старьё"},
        "/r/jobs/empty/state.json": None,
    })
    entries = b.read_session_registry("/r", **fs)
    assert [e["session_id"] for e in entries] == ["live"]
    assert entries[0]["status"] == "blocked" and entries[0]["name"] == "фон"


def test_read_registry_stale_job_does_not_override_fresher_session_status():
    # фоновую сессию открыли заново интерактивно: state.json задания так и остался
    # «blocked» на старом вопросе — перебивать свежий idle из sessions/ он не должен
    fresh = b.iso_ms("2026-11-11T11:42:30.000Z")
    fs = registry_fs({
        "/r/sessions/7.json": {"pid": 7, "sessionId": "old", "status": "idle", "statusUpdatedAt": fresh},
        "/r/sessions/8.json": {"pid": 8, "sessionId": "new", "status": "idle", "statusUpdatedAt": fresh},
        "/r/jobs/old/state.json": {"sessionId": "old", "state": "blocked", "updatedAt": "2026-11-11T11:39:22.314Z"},
        "/r/jobs/new/state.json": {"sessionId": "new", "state": "blocked", "updatedAt": "2026-11-11T11:45:00Z"},
    })
    got = {e["session_id"]: e for e in b.read_session_registry("/r", **fs)}
    assert got["old"]["status"] == "idle" and got["old"]["status_ms"] == fresh
    assert got["new"]["status"] == "blocked" and got["new"]["status_ms"] == b.iso_ms("2026-11-11T11:45:00Z")
    assert b.iso_ms("вчера") is None and b.iso_ms(None) is None


def test_registry_shell_status_is_idle_with_background_command(bridge):
    # busy на время фонового сжатия, потом «shell» — ход окончен, фоновая команда жива
    bridge.handle_event({"session_id": "s", "event": "idle", "cwd": "/p/s"})
    sess = bridge.sessions["s"]
    bridge._apply_entry(sess, {"status": "busy", "status_ms": sess.last_active_ms + 1})
    assert sess.state == b.WORKING
    assert bridge._apply_entry(sess, {"status": "shell", "status_ms": sess.last_active_ms + 1})
    assert sess.state == b.IDLE


def test_read_registry_absent_returns_none():
    # ни одного источника → None («реестра нет»), а не пустой список
    assert b.read_session_registry("/r", **registry_fs({})) is None
    assert b.read_session_registry("/r", **registry_fs({"/r/jobs/x/state.json": {"sessionId": "z"}})) is None


def test_read_registry_default_root_and_readers(tmp_path, monkeypatch):
    (tmp_path / ".claude" / "sessions").mkdir(parents=True)
    (tmp_path / ".claude" / "sessions" / "5.json").write_text(
        json.dumps({"pid": 5, "sessionId": "real", "status": "idle"}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    entries = b.read_session_registry()
    assert [e["session_id"] for e in entries] == ["real"]


def test_read_json_bad_file(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert b._read_json(str(bad)) is None
    assert b._read_json(str(tmp_path / "missing.json")) is None
    lst = tmp_path / "list.json"
    lst.write_text("[1,2]", encoding="utf-8")
    assert b._read_json(str(lst)) is None   # не dict — не наш формат


# --- Живость записи реестра ---------------------------------------------------
def test_registry_entry_alive_variants(monkeypatch):
    alive = FakeLiveness([10])
    assert b.registry_entry_alive({"pid": None}, alive) is True          # фоновая без PID
    assert b.registry_entry_alive({"pid": 11}, alive) is False           # PID мёртв
    assert b.registry_entry_alive({"pid": 10, "proc_start": None}, alive) is True
    monkeypatch.setattr(b, "proc_start_ticks", lambda pid: "999")
    assert b.registry_entry_alive({"pid": 10, "proc_start": "999"}, alive) is True
    # PID переиспользован другим процессом — файл реестра остался с прошлого
    assert b.registry_entry_alive({"pid": 10, "proc_start": "111"}, alive) is False
    monkeypatch.setattr(b, "proc_start_ticks", lambda pid: None)
    assert b.registry_entry_alive({"pid": 10, "proc_start": "111"}, alive) is True  # не Linux


def test_proc_start_ticks_real():
    mine = b.proc_start_ticks(os.getpid())
    assert mine is None or mine.isdigit()      # None вне Linux
    assert b.proc_start_ticks(999_999_999) is None


# --- Сверка состава с реестром ------------------------------------------------
def entry(sid, **kw):
    return b._entry(sid, **kw)


def test_reconcile_none_is_noop(bridge):
    bridge.handle_event({"session_id": "a", "event": "idle", "cwd": "/p/a"})
    assert bridge.reconcile(None) is False          # probe вернул None — реестра нет
    assert "a" in bridge.sessions
    assert bridge._registry_ok is False


def test_reconcile_empty_list_does_not_delete(bridge, clock):
    bridge.handle_event({"session_id": "a", "event": "idle", "cwd": "/p/a"})
    clock.advance(60)
    assert bridge.reconcile([]) is False
    assert "a" in bridge.sessions


def test_reconcile_removes_session_absent_from_registry(bridge, clock):
    bridge.handle_event({"session_id": "ghost", "event": "idle", "cwd": "/p/x"})  # pid=None
    clock.advance(60)
    assert bridge.reconcile([entry("other", pid=1)]) is True
    assert "ghost" not in bridge.sessions


def test_reconcile_removes_ghost_whose_pid_belongs_to_another_session(bridge, clock, liveness):
    # /clear или resume в живом процессе: session_id сменился, PID остался живым
    liveness.alive.add(500)
    bridge.handle_event({"session_id": "old-id", "event": "working", "cwd": "/p/x", "pid": 500})
    clock.advance(60)
    changed = bridge.reconcile([entry("new-id", pid=500, cwd="/p/x")])
    assert changed is True
    assert "old-id" not in bridge.sessions and "new-id" in bridge.sessions


def test_reconcile_grace_protects_young_session(bridge, clock):
    bridge.handle_event({"session_id": "newborn", "event": "working", "cwd": "/p/x"})
    clock.advance(5)          # меньше reconcile_grace_sec (30с) — реестр мог отстать
    assert bridge.reconcile([entry("other", pid=1)]) is False
    assert "newborn" in bridge.sessions


def test_reconcile_keeps_session_with_live_pid_unknown_to_registry(bridge, clock, liveness):
    # реестр не знает этот PID (старая версия CLI / другой запуск) — не наше дело удалять
    liveness.alive.add(700)
    bridge.handle_event({"session_id": "mine", "event": "working", "cwd": "/p/x", "pid": 700})
    clock.advance(60)
    assert bridge.reconcile([entry("other", pid=800)]) is False
    assert "mine" in bridge.sessions


def test_reconcile_adds_unknown_sessions(bridge):
    changed = bridge.reconcile([
        entry("bg", pid=None, cwd="/work/proj", kind="background", status="blocked",
              name="фоновая", status_ms=5000.0, started_ms=4000.0),
    ])
    assert changed is True
    s = bridge.sessions["bg"]
    assert s.state == b.WAITING and s.name == "proj" and s.source == "registry"
    assert s.reg_name == "фоновая" and s.started_ms == 4000.0 and s.last_active_ms == 5000.0


def test_reconcile_unknown_status_defaults_to_idle(bridge):
    bridge.reconcile([entry("x", pid=None, cwd="/w/p", status="взлетает")])
    assert bridge.sessions["x"].state == b.IDLE


def test_reconcile_fills_missing_pid_and_started(bridge, clock, liveness):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/a"})  # pid=None
    liveness.alive.add(321)
    bridge.reconcile([entry("a", pid=321, started_ms=1234.0, name="имя")])
    s = bridge.sessions["a"]
    assert s.pid == 321 and s.started_ms == 1234.0 and s.reg_name == "имя"


def test_reconcile_status_applied_only_when_registry_is_fresher(bridge, clock):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/a"})
    stale_ms = clock.wall() * 1000 - 10_000
    assert bridge.reconcile([entry("a", pid=None, status="idle", status_ms=stale_ms)]) is False
    assert bridge.sessions["a"].state == b.WORKING      # хук свежее — он и прав
    fresh_ms = clock.wall() * 1000 + 10_000
    assert bridge.reconcile([entry("a", pid=None, status="idle", status_ms=fresh_ms)]) is True
    assert bridge.sessions["a"].state == b.IDLE         # реестр свежее — верим ему


def test_reconcile_uses_probe_when_no_argument(clock, liveness, sink):
    calls = []

    def probe():
        calls.append(1)
        return [entry("from-probe", pid=None, cwd="/w/p")]

    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink, probe=probe)
    assert br.reconcile() is True
    assert calls == [1] and "from-probe" in br.sessions
    assert br._registry_ok is True and br._registry_n == 1


def test_reconcile_ignores_dead_registry_entries(bridge, liveness):
    # запись осталась после kill -9 — PID мёртв, сессию не поднимаем
    assert bridge.reconcile([entry("zombie", pid=4242, cwd="/w/p")]) is False
    assert bridge.sessions == {}


# --- Управление: reset и drop -------------------------------------------------
def test_reset_forgets_all_and_rebuilds_from_registry(clock, liveness, sink):
    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink,
                     probe=lambda: [entry("live", pid=None, cwd="/w/live")])
    br.handle_event({"session_id": "junk", "event": "idle", "cwd": "/p/junk"})
    assert br.reset() == 1
    assert "junk" not in br.sessions and "live" in br.sessions


def test_mute_hides_card_until_next_activity(bridge, clock):
    # удалять нельзя: сверка вернула бы сессию через OCTO_REGISTRY_SEC и кнопка
    # выглядела бы сломанной — поэтому «скрыть», а не «удалить»
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/a"})
    assert bridge.mute("a") is True
    assert bridge.mute("nope") is False
    assert "a" in bridge.sessions                       # осталась в состоянии
    visible, hidden = bridge.select_visible()
    assert visible == [] and hidden[0][1] == "скрыта вручную"

    clock.advance(60)
    bridge.handle_event({"session_id": "a", "event": "working"})   # проявила жизнь
    visible, hidden = bridge.select_visible()
    assert [s.session_id for s in visible] == ["a"] and hidden == []


def test_mute_survives_reconcile(bridge, clock):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/a"})
    bridge.mute("a")
    stale_ms = clock.wall() * 1000 - 5000
    bridge.reconcile([b._entry("a", pid=None, status="busy", status_ms=stale_ms)])
    assert bridge.select_visible()[0] == []             # сверка не «расскрывает»


def test_reset_clears_mute(bridge):
    bridge.handle_event({"session_id": "a", "event": "working", "cwd": "/p/a"})
    bridge.mute("a")
    bridge.reset()
    assert bridge.sessions == {}


# --- Дамп состояния (/debug) --------------------------------------------------
def test_build_debug_shape(bridge, clock, liveness):
    liveness.alive.add(11)
    bridge.handle_event({"session_id": "work", "event": "working", "cwd": "/p/w", "pid": 11})
    bridge.handle_event({"session_id": "dead", "event": "idle", "cwd": "/p/d", "pid": 12})
    clock.advance_hours(9)
    bridge.handle_event({"session_id": "fresh", "event": "waiting", "cwd": "/p/f"})
    bridge.push("test")
    dbg = bridge.build_debug()

    assert dbg["bridge"]["sessions_total"] == 3
    assert dbg["bridge"]["push_n"] == 1
    assert dbg["config"]["max_sessions"] == 6
    assert dbg["snapshot"]["v"] == 1
    by_id = {s["id"]: s for s in dbg["sessions"]}
    assert by_id["work"]["pid_alive"] is True
    assert by_id["dead"]["pid_alive"] is False
    assert by_id["fresh"]["pid_alive"] is None          # PID неизвестен
    assert by_id["fresh"]["state_name"] == "WAITING"
    assert by_id["dead"]["visible"] is False
    assert "idle 9.0ч" in by_id["dead"]["hidden_reason"]
    assert by_id["work"]["visible"] is True and by_id["work"]["hidden_reason"] is None


def test_build_debug_reports_sink_status(bridge):
    class SinkWithStatus(CollectingSink):
        def status(self):
            return {"kind": "serial", "connected": True}

    bridge.sink = SinkWithStatus()
    assert bridge.build_debug()["bridge"]["sink"] == {"kind": "serial", "connected": True}
    bridge.sink = CollectingSink()          # без status() — просто имя класса
    assert bridge.build_debug()["bridge"]["sink"] == "CollectingSink"


def test_sink_status_methods(fake_serial):
    sink = b.SerialSink("COM3", 115200)
    assert sink.status() == {"kind": "serial", "port": "COM3", "resolved": None,
                             "connected": False, "opens": 0}
    sink.send("x\n")
    st = sink.status()
    assert st["connected"] is True and st["opens"] == 1
    assert b.LoggingSink().status() == {"kind": "logging", "connected": False}


# --- Логи: файл с ротацией по умолчанию ---------------------------------------
def test_default_log_path_respects_xdg(monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", "/tmp/state")
    # разделитель родной для ОС: сравниваем через join, иначе тест зелёный только на Linux
    assert b.default_log_path() == os.path.join("/tmp/state", "octodash", "bridge.log")


def test_setup_log_handlers_creates_file(tmp_path):
    path = tmp_path / "logs" / "bridge.log"
    handlers, used = b.setup_log_handlers(b.Config(log_file=str(path)))
    try:
        assert used == str(path) and path.parent.is_dir()
        assert len(handlers) == 2
    finally:
        for h in handlers:
            h.close()


def test_setup_log_handlers_can_be_disabled():
    handlers, used = b.setup_log_handlers(b.Config(log_file="-"))
    assert used == "" and len(handlers) == 1


def test_setup_log_handlers_survives_unwritable_path(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    handlers, used = b.setup_log_handlers(b.Config(log_file=str(blocker / "sub" / "log")))
    assert used == "" and len(handlers) == 1      # не смогли — работаем без файла


# --- HTTP: наблюдаемость и управление -----------------------------------------
def _serve_with(probe):
    """HTTP-сервер на эфемерном порту с управляемым реестром."""
    cfg = b.Config(port=0)
    server = b.bind_singleton(cfg)
    assert server is not None
    server.bridge = make_bridge(cfg, FakeClock(), FakeLiveness(), CollectingSink(), probe=probe)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def _delete(port, path):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="DELETE")
    return urllib.request.urlopen(req, timeout=2)


def test_http_debug_exposes_full_state():
    server, port = _serve_with(lambda: None)
    try:
        _post(port, "/event", json.dumps(
            {"session_id": "sid-1", "event": "working", "cwd": "/p/proj", "pid": 4242}).encode())
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/debug", timeout=2) as r:
            dbg = json.loads(r.read())
        assert dbg["bridge"]["sessions_total"] == 1
        assert dbg["sessions"][0]["id"] == "sid-1"
        assert dbg["sessions"][0]["pid"] == 4242
        assert dbg["config"]["max_sessions"] == 6
        assert dbg["snapshot"]["sessions"][0]["name"] == "proj"
    finally:
        server.shutdown()
        server.server_close()


def test_http_resync_runs_reconcile():
    server, port = _serve_with(lambda: [b._entry("from-registry", pid=None, cwd="/w/reg")])
    try:
        with _post(port, "/resync", b"") as r:
            body = json.loads(r.read())
        assert body["ok"] is True and body["changed"] is True
        assert "from-registry" in server.bridge.sessions
    finally:
        server.shutdown()
        server.server_close()


def test_http_reset_forgets_and_rebuilds():
    server, port = _serve_with(lambda: [b._entry("kept", pid=None, cwd="/w/kept")])
    try:
        _post(port, "/event", json.dumps(
            {"session_id": "junk", "event": "idle", "cwd": "/p/junk"}).encode())
        with _post(port, "/reset", b"") as r:
            body = json.loads(r.read())
        assert body["forgotten"] == 1
        assert "junk" not in server.bridge.sessions and "kept" in server.bridge.sessions
    finally:
        server.shutdown()
        server.server_close()


def test_http_delete_session():
    server, port = _serve_with(lambda: None)
    try:
        _post(port, "/event", json.dumps(
            {"session_id": "drop-me", "event": "idle", "cwd": "/p/x"}).encode())
        with _delete(port, "/sessions/drop-me") as r:
            assert json.loads(r.read())["hidden"] == "drop-me"
        assert server.bridge.build_snapshot()["sessions"] == []   # ушла с экрана
        with pytest.raises(urllib.error.HTTPError) as unknown:
            _delete(port, "/sessions/never-existed")
        assert unknown.value.code == 404
        with pytest.raises(urllib.error.HTTPError) as noid:
            _delete(port, "/sessions/")
        assert noid.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_bind_singleton_allows_reuse_on_posix_only(monkeypatch):
    # SO_REUSEADDR нужен, чтобы перезапуск не упирался в TIME_WAIT, но на Windows
    # он позволил бы второму инстансу забиндиться поверх первого
    monkeypatch.setattr(b.os, "name", "posix")
    server = b.bind_singleton(b.Config(port=0))
    try:
        assert b.ThreadingHTTPServer.allow_reuse_address is True
    finally:
        server.server_close()
    monkeypatch.setattr(b.os, "name", "nt")
    server = b.bind_singleton(b.Config(port=0))
    try:
        assert b.ThreadingHTTPServer.allow_reuse_address is False
    finally:
        server.server_close()


# --- Веб-морда ----------------------------------------------------------------
@pytest.mark.parametrize("accept,expected", [
    ("text/html,application/xhtml+xml", True),      # браузер
    ("*/*", False),                                  # curl
    ("application/json", False),
    (None, False),
])
def test_wants_html(accept, expected):
    assert b.wants_html(accept) is expected


def test_ui_page_is_self_contained():
    # ни одного внешнего ресурса: мост не должен зависеть от сети, чтобы показать себя
    assert "src=" not in b.UI_HTML and "href=" not in b.UI_HTML
    assert "http://" not in b.UI_HTML and "https://" not in b.UI_HTML
    assert 'fetch("/debug"' in b.UI_HTML          # данные берёт из того же /debug
    assert "/resync" in b.UI_HTML and "/reset" in b.UI_HTML and "/sessions/" in b.UI_HTML


def test_http_ui_served_as_html():
    server, port = _serve_with(lambda: None)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/ui", timeout=2) as r:
            assert r.headers["Content-Type"] == "text/html; charset=utf-8"
            assert b"OctoDash" in r.read()
    finally:
        server.shutdown()
        server.server_close()


def test_http_root_negotiates_html_or_json():
    server, port = _serve_with(lambda: None)
    try:
        browser = urllib.request.Request(f"http://127.0.0.1:{port}/",
                                         headers={"Accept": "text/html"})
        with urllib.request.urlopen(browser, timeout=2) as r:
            assert b"<!doctype html>" in r.read()[:40]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as r:
            assert json.loads(r.read())["v"] == 1      # curl получает снэпшот, как раньше
    finally:
        server.shutdown()
        server.server_close()


def test_http_favicon_is_no_content():
    # 204 вместо 404: консоль браузера должна быть чистой, чтобы реальная
    # ошибка в ней сразу бросалась в глаза
    server, port = _serve_with(lambda: None)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/favicon.ico", timeout=2) as r:
            assert r.status == 204 and r.read() == b""
    finally:
        server.shutdown()
        server.server_close()


# --- страницы, экраны, энкодер и сон ------------------------------------------
def fill(bridge, n, state="working"):
    """n сессий с разным временем старта — чтобы раскладка была детерминированной."""
    for i in range(n):
        bridge.handle_event({"event": "start", "session_id": f"s{i:02d}",
                             "cwd": f"/work/p{i:02d}", "pid": 1000 + i})
        bridge.handle_event({"event": state, "session_id": f"s{i:02d}"})


def test_paginate_splits_by_max_sessions(clock, liveness, sink):
    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink)
    fill(br, 14)
    pages, stale = br.paginate()
    assert [len(p) for p in pages] == [6, 6, 2] and stale == []
    assert br.page_count() == 3


def test_paginate_is_empty_page_when_no_sessions(bridge):
    pages, _ = bridge.paginate()
    assert pages == [[]] and bridge.page_count() == 1


def test_snapshot_carries_page_and_screen(clock, liveness, sink):
    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink)
    fill(br, 8)
    snap = br.build_snapshot()
    assert snap["p"] == 1 and snap["pn"] == 2 and snap["scr"] == 0
    assert len(snap["sessions"]) == 6


def test_encoder_rotates_pages_with_wraparound(clock, liveness, sink):
    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink)
    fill(br, 14)                                  # 3 страницы
    assert br.handle_encoder("cw") and br.page == 1
    br.handle_encoder("cw")
    assert br.page == 2
    br.handle_encoder("cw")
    assert br.page == 0                           # по кругу
    br.handle_encoder("ccw")
    assert br.page == 2                           # и в обратную сторону


def test_encoder_page_survives_shrinking_page_count(clock, liveness, sink):
    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink)
    fill(br, 14)
    br.handle_encoder("cw"), br.handle_encoder("cw")
    assert br.page == 2
    for i in range(8, 14):                        # сессий стало меньше — страниц тоже
        br.handle_event({"event": "end", "session_id": f"s{i:02d}"})
    snap = br.build_snapshot()
    assert snap["pn"] == 2 and snap["p"] == 2 and br.page == 1


def test_encoder_key_no_longer_switches_screen(bridge):
    """Клик отдан режиму экрана обеда: экраны листаются вращением с зажатой кнопкой.

    Раньше клик листал экраны, и на ручке не оставалось ни одного свободного жеста
    под режим рулетки. Удержание (ручной сон) убрано целиком — гасить нечего.
    """
    assert bridge.handle_encoder("key") is False and bridge.screen == 0
    for expect in (1, 2, 3, 4, 0):
        bridge.handle_encoder("cw", held=True)
        assert bridge.screen == expect


def test_encoder_with_held_button_switches_screen(bridge):
    bridge.handle_encoder("cw", held=True)
    assert bridge.screen == 1 and bridge.page == 0


def test_encoder_does_not_page_outside_aquarium(clock, liveness, sink):
    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink)
    fill(br, 14)
    br.handle_encoder("cw", held=True)            # ушли на кофейню
    assert br.handle_encoder("cw") is False and br.page == 0


def test_encoder_unknown_event_ignored(bridge):
    assert bridge.handle_encoder("wat") is False


def test_hold_sleeps_and_any_turn_wakes(bridge):
    assert bridge.handle_encoder("hold") and bridge.sleeping
    assert bridge.build_snapshot() == {"v": 1, "slp": 1}
    # первый щелчок из сна ТОЛЬКО будит, страницу не листает
    assert bridge.handle_encoder("cw") and not bridge.sleeping and bridge.page == 0


def test_auto_sleep_after_quiet_and_hook_wakes(clock, liveness, sink):
    br = make_bridge(b.Config(max_sessions=6, sleep_min=20), clock, liveness, sink)
    fill(br, 2)
    clock.advance(19 * 60)
    assert br.maybe_sleep() is False and not br.sleeping
    clock.advance(2 * 60)
    assert br.maybe_sleep() is True and br.sleeping
    # WAITING обязан будить: иначе просмотришь, что у тебя спрашивают
    br.handle_event({"event": "waiting", "session_id": "s00"})
    assert not br.sleeping


def test_auto_sleep_disabled_by_zero(clock, liveness, sink):
    br = make_bridge(b.Config(max_sessions=6, sleep_min=0), clock, liveness, sink)
    clock.advance(10 * 3600)
    assert br.maybe_sleep() is False and not br.sleeping


def test_auto_sleep_is_off_by_default_but_hold_still_works(clock, liveness, sink):
    """Автосон выключен по умолчанию, а ручной — работает.

    Подсветка пока не управляется с пина, поэтому «сон» оставляет подсвеченный чёрный
    экран: ночью это хуже живого аквариума. А удержание кнопки — осознанное действие,
    и оно обязано гасить экран независимо от настройки, иначе кнопка выглядит сломанной.
    """
    assert b.Config().sleep_min == 0, "автосон снова включён по умолчанию"

    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink)
    clock.advance(10 * 3600)
    assert br.maybe_sleep() is False and not br.sleeping, "уснул сам, хотя не должен"

    assert br.handle_encoder("hold") is True and br.sleeping, "удержание не гасит экран"
    assert br.handle_encoder("cw") is True and not br.sleeping, "щелчок не разбудил"


@pytest.mark.parametrize("line,expected", [
    ('{"enc":"cw"}', {"enc": "cw", "held": False}),
    ('{"enc":"ccw","k":1}', {"enc": "ccw", "held": True}),
    ('  {"enc":"KEY"}  ', {"enc": "key", "held": False}),
    ('{"esp":"stat","heap":1}', None),             # диагностика — не команда
    ('not json at all', None),
    ('{"enc":42}', None),
    ('[1,2,3]', None),
    ('', None),
])
def test_parse_esp_line(line, expected):
    assert b.parse_esp_line(line) == expected


def test_guard_keeps_thread_alive_and_counts(clock, liveness, sink):
    """Упавший шаг цикла не должен убивать поток — иначе картинка молча замирает.

    Это худший из отказов на длинной дистанции: мост жив, порт открыт, HTTP отвечает,
    а экран не обновляется. Выглядит как «зависло железо» и ищется дольше всего.
    """
    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink)
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("реестр внезапно оказался каталогом")

    assert br.guard("reconcile", boom) is None, "исключение обязано быть проглочено"
    assert br.guard("reconcile", boom) is None
    assert br.guard("push", lambda: 42) == 42, "успешный шаг возвращает своё значение"
    assert len(calls) == 2

    fails = br.build_debug()["bridge"]["fails"]
    assert fails == {"reconcile": 2}, f"сбои не сосчитаны: {fails}"


def test_esp_health_lines_are_counted(clock, liveness, sink):
    """Пульс и загрузка платы учитываются, а не проскакивают как мусор.

    Без счётчика перезагрузок «гаджет работал сутки» и «плата за сутки
    перезагрузилась двадцать раз» выглядят на мосту одинаково.
    """
    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink)
    assert br.note_esp_health('{"esp":"boot","ver":75,"reason":"Power on","heap":31000}')
    assert br.note_esp_health('{"esp":"life","ver":75,"up":60,"heap":30800,'
                              '"frag":6,"maxloop_us":51000}')
    esp = br.build_debug()["bridge"]["esp"]
    assert esp["boots"] == 1 and esp["reason"] == "Power on"
    assert (esp["up"], esp["heap"], esp["frag"], esp["maxloop_us"]) == (60, 30800, 6, 51000)

    assert br.note_esp_health('{"esp":"boot","ver":75,"reason":"Software Watchdog"}')
    assert br.build_debug()["bridge"]["esp"]["boots"] == 2, "вторая загрузка не сосчиталась"


@pytest.mark.parametrize("line", [
    '{"enc":"cw"}',                    # событие ручки — не наше дело
    '{"esp":"shot"}',                  # рамка снимка
    'мусор',
    '',
])
def test_esp_health_ignores_foreign_lines(clock, liveness, sink, line):
    """Чужие строки обязаны проходить дальше: иначе съедим щелчок ручки или снимок."""
    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink)
    assert br.note_esp_health(line) is False


def test_debug_reports_screen_state(clock, liveness, sink):
    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink)
    fill(br, 8)
    br.handle_encoder("cw")
    dbg = br.build_debug()["bridge"]
    assert dbg["page"] == 2 and dbg["pages"] == 2 and dbg["screen"] == 0
    assert dbg["sleeping"] is False and dbg["encoder_events"] == 1


def test_hidden_reason_names_the_page(clock, liveness, sink):
    br = make_bridge(b.Config(max_sessions=6), clock, liveness, sink)
    fill(br, 8)
    _, hidden = br.select_visible()
    assert all(r == "стр. 2" for _, r in hidden) and len(hidden) == 2


# --- вес сессии (размер транскрипта) ------------------------------------------
class FakeSizes:
    """Подставной os.stat: путь → размер в байтах. Тесты не трогают диск."""

    def __init__(self, sizes=None):
        self.sizes = dict(sizes or {})
        self.calls = 0

    def __call__(self, path):
        self.calls += 1
        return self.sizes.get(path, 0) / (1024 * 1024)


def test_transcript_size_mb_reads_file(tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_bytes(b"x" * (3 * 1024 * 1024))
    assert b.transcript_size_mb(str(f)) == 3.0


@pytest.mark.parametrize("path", ["", "/nope/missing.jsonl"])
def test_transcript_size_mb_survives_missing(path):
    # файла нет или путь пуст — ноль, без исключений и без шума в лог
    assert b.transcript_size_mb(path) == 0.0


def test_hook_transcript_updates_weight(clock, liveness, sink):
    sizes = FakeSizes({"/t/a.jsonl": 12 * 1024 * 1024})
    br = make_bridge(b.Config(), clock, liveness, sink)
    br._size_probe = sizes
    br.handle_event({"event": "start", "session_id": "a", "cwd": "/work/a",
                     "transcript": "/t/a.jsonl"})
    assert br.sessions["a"].size_mb == 12.0
    # путь запомнен: следующие хуки могут его не присылать
    sizes.sizes["/t/a.jsonl"] = 20 * 1024 * 1024
    br.handle_event({"event": "working", "session_id": "a"})
    assert br.sessions["a"].size_mb == 20.0


def test_weight_goes_to_snapshot_only_when_meaningful(clock, liveness, sink):
    br = make_bridge(b.Config(), clock, liveness, sink)
    br._size_probe = FakeSizes({"/t/small.jsonl": 300 * 1024,
                                "/t/big.jsonl": 17 * 1024 * 1024})
    br.handle_event({"event": "start", "session_id": "small", "cwd": "/w/s",
                     "transcript": "/t/small.jsonl"})
    br.handle_event({"event": "start", "session_id": "big", "cwd": "/w/b",
                     "transcript": "/t/big.jsonl"})
    cards = {c["id"]: c for c in br.build_snapshot()["sessions"]}
    assert "mb" not in cards["small"]              # 0.3 МБ — копоти нет, поле не гоняем
    assert cards["big"]["mb"] == 17


def test_weight_visible_in_debug(clock, liveness, sink):
    br = make_bridge(b.Config(), clock, liveness, sink)
    br._size_probe = FakeSizes({"/t/a.jsonl": 5 * 1024 * 1024})
    br.handle_event({"event": "start", "session_id": "a", "cwd": "/w/a",
                     "transcript": "/t/a.jsonl"})
    row, = br.build_debug()["sessions"]
    assert row["size_mb"] == 5.0 and row["transcript"] == "/t/a.jsonl"


def test_weight_not_probed_without_transcript(clock, liveness, sink):
    # нет пути — нет обращений к диску вообще
    sizes = FakeSizes()
    br = make_bridge(b.Config(), clock, liveness, sink)
    br._size_probe = sizes
    br.handle_event({"event": "start", "session_id": "a", "cwd": "/w/a"})
    br.handle_event({"event": "working", "session_id": "a"})
    assert sizes.calls == 0 and br.sessions["a"].size_mb == 0.0


# --- кофейня ------------------------------------------------------------------
MON, TUE, WED, THU, FRI, SAT = 0, 1, 2, 3, 4, 5


def hm(h, m=0):
    return h * 60 + m


@pytest.mark.parametrize("dow,expected_hours,lunch,clean,breaks", [
    (MON, (540, 1020), (720, 780), None, 4),
    (TUE, (540, 1020), (720, 780), None, 4),
    (WED, (540, 780),  None,       None, 2),      # короткий день: 14:30 и 16:10 вне часов
    (THU, (540, 1020), (720, 780), None, 4),
    (FRI, (540, 1020), (720, 780), (960, 1020), 3),   # 16:10 накрыт уборкой — выброшен
])
def test_cafe_day_plan(dow, expected_hours, lunch, clean, breaks):
    day = b.cafe_day(dow)
    assert (day["om"], day["cm"]) == expected_hours
    assert day["lunch"] == lunch and day["clean"] == clean
    assert len(day["breaks"]) == breaks


def test_cafe_weekend_has_no_plan():
    assert b.cafe_day(SAT) is None and b.cafe_day(6) is None


@pytest.mark.parametrize("dow,net", [
    (MON, hm(6, 20)), (WED, hm(3, 40)), (FRI, hm(5, 30)),
])
def test_cafe_net_time(dow, net):
    # пятница: 8ч минус обед, минус уборка, минус ТРИ перерыва (четвёртый внутри уборки)
    assert b.cafe_net_minutes(b.cafe_day(dow)) == net


@pytest.mark.parametrize("dow,minute,state,till", [
    (MON, hm(8, 30),  b.CAFE_SHUT,  hm(9)),        # до открытия
    (MON, hm(9),      b.CAFE_OPEN,  hm(10, 20)),   # открылись, до первого перерыва
    (MON, hm(10, 25), b.CAFE_BREAK, hm(10, 30)),
    (MON, hm(12, 30), b.CAFE_LUNCH, hm(13)),
    (MON, hm(16, 15), b.CAFE_BREAK, hm(16, 20)),
    (MON, hm(17, 1),  b.CAFE_SHUT,  hm(9)),        # закрылись — до завтра
    (WED, hm(12, 30), b.CAFE_OPEN,  hm(13)),       # в среду обеда нет
    (WED, hm(14),     b.CAFE_SHUT,  hm(9)),
    (FRI, hm(15, 59), b.CAFE_OPEN,  hm(16)),
    (FRI, hm(16, 15), b.CAFE_CLEAN, hm(17)),       # уборка перебивает перерыв 16:10
    (SAT, hm(12),     b.CAFE_SHUT,  hm(9)),        # выходной
])
def test_cafe_status_boundaries(dow, minute, state, till):
    st = b.cafe_status(dow, minute)
    assert st["st"] == state and st["till"] == till


def test_cafe_status_covers_whole_week():
    # ни одна минута любого дня не должна остаться без определённого состояния
    for dow in range(7):
        for minute in range(0, 1440, 5):
            st = b.cafe_status(dow, minute)
            assert st["st"] in b.CAFE_LABEL and isinstance(st["till"], int)


def test_cafe_sunday_points_to_monday():
    assert b.cafe_status(6, hm(12))["till"] == hm(9)


def test_snapshot_switches_to_cafe(clock, liveness, sink, monkeypatch):
    br = make_bridge(b.Config(), clock, liveness, sink)
    fill(br, 3)
    monkeypatch.setattr(br, "cafe_now", lambda: (MON, hm(12, 30)))
    br.handle_encoder("cw", held=True)
    snap = br.build_snapshot()
    assert snap["scr"] == 1 and "sessions" not in snap
    cafe = snap["cafe"]
    assert cafe["st"] == b.CAFE_LUNCH and cafe["till"] == hm(13)
    assert cafe["om"] == hm(9) and cafe["cm"] == hm(17) and cafe["net"] == hm(6, 20)
    # сегменты отсортированы и помечены типом: 0 перерыв, 1 обед, 2 уборка
    assert cafe["br"] == [[620, 630, 0], [670, 680, 0], [720, 780, 1],
                          [870, 880, 0], [970, 980, 0]]


def test_cafe_friday_marks_cleaning_segment(clock, liveness, sink, monkeypatch):
    br = make_bridge(b.Config(), clock, liveness, sink)
    monkeypatch.setattr(br, "cafe_now", lambda: (FRI, hm(16, 30)))
    br.screen = 1
    cafe = br.build_snapshot()["cafe"]
    assert cafe["st"] == b.CAFE_CLEAN
    assert [s for s in cafe["br"] if s[2] == 2] == [[960, 1020, 2]]


def test_cafe_weekend_snapshot_is_closed(clock, liveness, sink, monkeypatch):
    br = make_bridge(b.Config(), clock, liveness, sink)
    monkeypatch.setattr(br, "cafe_now", lambda: (SAT, hm(12)))
    br.screen = 1
    cafe = br.build_snapshot()["cafe"]
    assert cafe["st"] == b.CAFE_SHUT and cafe["om"] == 0 and cafe["br"] == []


def test_sleep_beats_cafe_screen(clock, liveness, sink):
    br = make_bridge(b.Config(), clock, liveness, sink)
    br.screen = 1
    br.handle_encoder("hold")
    assert br.build_snapshot() == {"v": 1, "slp": 1}


# --- свет по рабочему дню -----------------------------------------------------
@pytest.mark.parametrize("minute,expected", [
    (hm(9),      0),      # рабочий день — полный свет
    (hm(13),     0),
    (hm(17, 59), 0),
    (hm(18),     0),      # сумерки только начинаются
    (hm(19, 30), 50),
    (hm(21),   100),      # стемнело
    (hm(3),    100),
    (hm(7),    100),      # рассвет начинается
    (hm(8),     50),
    (hm(8, 59),  1),
])
def test_night_level(minute, expected):
    assert b.night_level(minute) == expected


def test_night_level_is_monotone_through_the_evening():
    # свет обязан гаснуть монотонно, иначе на экране будет мигание
    values = [b.night_level(m) for m in range(hm(18), hm(21) + 1, 5)]
    assert values == sorted(values) and values[0] == 0 and values[-1] == 100


def test_snapshot_carries_night_only_when_dark(clock, liveness, sink, monkeypatch):
    br = make_bridge(b.Config(), clock, liveness, sink)
    fill(br, 2)
    monkeypatch.setattr(br, "cafe_now", lambda: (MON, hm(13)))
    assert "nl" not in br.build_snapshot()          # днём поле не гоняем
    monkeypatch.setattr(br, "cafe_now", lambda: (MON, hm(22)))
    assert br.build_snapshot()["nl"] == 100


# --- короткие id в снэпшоте ----------------------------------------------------
def test_short_ids_are_trimmed_but_unique(clock, liveness, sink):
    br = make_bridge(b.Config(), clock, liveness, sink)
    for sid in ("11111111-aaaa-bbbb-cccc-000000000001",
                "22222222-aaaa-bbbb-cccc-000000000002"):
        br.handle_event({"event": "start", "session_id": sid, "cwd": "/w/" + sid[:4]})
    ids = [c["id"] for c in br.build_snapshot()["sessions"]]
    assert all(len(i) == 8 for i in ids) and len(set(ids)) == 2


def test_short_ids_grow_when_prefixes_collide(clock, liveness, sink):
    # UUID различаются рано, но если общий префикс длинный — длина сама подрастёт
    br = make_bridge(b.Config(), clock, liveness, sink)
    common = "same-prefix-here-"
    for tail in ("aaa", "bbb"):
        br.handle_event({"event": "start", "session_id": common + tail, "cwd": "/w/" + tail})
    ids = [c["id"] for c in br.build_snapshot()["sessions"]]
    assert len(set(ids)) == 2 and all(len(i) > 8 for i in ids)


def test_short_ids_survive_identical_sessions_list(clock, liveness, sink):
    br = make_bridge(b.Config(), clock, liveness, sink)
    assert br.short_ids([]) == {}


def test_snapshot_id_short_enough_for_firmware_buffer(clock, liveness, sink):
    br = make_bridge(b.Config(), clock, liveness, sink)
    br.handle_event({"event": "start", "session_id": "x" * 64, "cwd": "/w/a"})
    assert len(br.build_snapshot()["sessions"][0]["id"]) <= 20


# --- транскрипт находится сам, без помощи хука --------------------------------
def test_find_transcript_globs_projects():
    files = ["/r/projects/C--work-proj/abc-123.jsonl"]
    got = b.find_transcript("abc-123", "/r", lister=lambda pat: [
        p for p in files if p.startswith("/r/projects/") and p.endswith("abc-123.jsonl")])
    assert got == files[0]


def test_find_transcript_missing_is_empty():
    assert b.find_transcript("nope", "/r", lister=lambda pat: []) == ""
    assert b.find_transcript("", "/r", lister=lambda pat: ["x"]) == ""


def test_refresh_sizes_discovers_path_without_hook(clock, liveness, sink):
    # старая установленная обёртка не присылает transcript — мост обязан справиться сам
    br = make_bridge(b.Config(), clock, liveness, sink)
    br._transcript_probe = lambda sid: f"/found/{sid}.jsonl"
    br._size_probe = FakeSizes({"/found/a.jsonl": 9 * 1024 * 1024})
    br.handle_event({"event": "start", "session_id": "a", "cwd": "/w/a"})
    assert br.sessions["a"].size_mb == 0.0        # хук пути не дал
    assert br.refresh_sizes() is True
    assert br.sessions["a"].size_mb == 9.0
    assert br.build_snapshot()["sessions"][0]["mb"] == 9


def test_refresh_sizes_marks_dirty_only_on_whole_mb(clock, liveness, sink):
    sizes = FakeSizes({"/t/a.jsonl": 4_400_000})
    br = make_bridge(b.Config(), clock, liveness, sink)
    br._size_probe = sizes
    br.handle_event({"event": "start", "session_id": "a", "cwd": "/w/a",
                     "transcript": "/t/a.jsonl"})
    br._dirty.clear()
    sizes.sizes["/t/a.jsonl"] = 4_450_000         # +50 КБ: целые МБ не изменились
    assert br.refresh_sizes() is False and not br._dirty.is_set()
    sizes.sizes["/t/a.jsonl"] = 6_000_000         # 4 → 6 МБ: снэпшот пора обновить
    assert br.refresh_sizes() is True and br._dirty.is_set()


def test_refresh_sizes_skips_sessions_without_transcript(clock, liveness, sink):
    br = make_bridge(b.Config(), clock, liveness, sink)
    br._transcript_probe = lambda sid: ""         # ничего не нашлось
    br._size_probe = FakeSizes()
    br.handle_event({"event": "start", "session_id": "ghost", "cwd": "/w/g"})
    assert br.refresh_sizes() is False
    assert "mb" not in br.build_snapshot()["sessions"][0]


# ---------------------------------------------------------------- цвет сессии
# /color пишет цвет в транскрипт строкой agent-color, «последняя побеждает».
# Повторяется она редко (между повторами бывает по 5 МБ), поэтому мост читает
# файл один раз целиком, а дальше — только прирост.

def _color_line(color, sid="a"):
    return json.dumps({"type": "agent-color", "agentColor": color,
                       "sessionId": sid}, separators=(",", ":")) + "\n"


def _msg_line(text="x"):
    return json.dumps({"type": "user", "message": {"content": text}}) + "\n"


def test_scan_color_takes_the_last_line(tmp_path):
    t = tmp_path / "a.jsonl"
    t.write_text(_msg_line() + _color_line("red") + _msg_line() + _color_line("cyan")
                 + _msg_line(), encoding="utf-8")
    off, color = b.scan_agent_color(str(t), 0, 0)
    assert color == b.COLOR_CODE["cyan"]
    assert off == t.stat().st_size


def test_scan_color_first_line_of_file_counts(tmp_path):
    t = tmp_path / "a.jsonl"
    t.write_text(_color_line("pink") + _msg_line(), encoding="utf-8")
    assert b.scan_agent_color(str(t), 0, 0)[1] == b.COLOR_CODE["pink"]


def test_scan_color_ignores_quoted_mentions(tmp_path):
    # в выводе инструментов строка цвета лежит экранированной внутри JSON-строки —
    # это разговор о цвете, а не цвет
    t = tmp_path / "a.jsonl"
    t.write_text(_msg_line(_color_line("red")) + _msg_line('{"type":"agent-color"'),
                 encoding="utf-8")
    assert b.scan_agent_color(str(t), 0, 0)[1] == 0


def test_scan_color_is_incremental_and_keeps_color(tmp_path):
    t = tmp_path / "a.jsonl"
    t.write_text(_color_line("green") + _msg_line(), encoding="utf-8")
    off, color = b.scan_agent_color(str(t), 0, 0)
    with open(t, "a", encoding="utf-8") as f:
        f.write(_msg_line() * 3)                 # цвет не менялся — строки нет
    off2, color2 = b.scan_agent_color(str(t), off, color)
    assert color2 == b.COLOR_CODE["green"] and off2 > off
    with open(t, "a", encoding="utf-8") as f:
        f.write(_color_line("default"))           # /color default — сброс
    assert b.scan_agent_color(str(t), off2, color2)[1] == 0


def test_scan_color_waits_for_whole_line(tmp_path):
    t = tmp_path / "a.jsonl"
    whole = _color_line("blue")
    t.write_bytes(_msg_line().encode() + whole[:10].encode())   # строка недописана
    off, color = b.scan_agent_color(str(t), 0, 0)
    assert color == 0 and off == len(_msg_line().encode())
    with open(t, "ab") as f:
        f.write(whole[10:].encode())
    assert b.scan_agent_color(str(t), off, color)[1] == b.COLOR_CODE["blue"]


def test_scan_color_across_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "_COLOR_CHUNK", 64)
    t = tmp_path / "a.jsonl"
    t.write_text(_msg_line("y" * 100) + _color_line("orange") + _msg_line("z" * 150),
                 encoding="utf-8")
    assert b.scan_agent_color(str(t), 0, 0)[1] == b.COLOR_CODE["orange"]


def test_scan_color_rescans_truncated_file(tmp_path):
    t = tmp_path / "a.jsonl"
    t.write_text(_color_line("red") + _msg_line() * 20, encoding="utf-8")
    off, color = b.scan_agent_color(str(t), 0, 0)
    t.write_text(_color_line("yellow"), encoding="utf-8")       # файл перезаписан
    assert b.scan_agent_color(str(t), off, color)[1] == b.COLOR_CODE["yellow"]


def test_scan_color_survives_missing_file_and_bad_json(tmp_path):
    assert b.scan_agent_color(str(tmp_path / "nope.jsonl"), 5, 3) == (5, 3)
    assert b.scan_agent_color("", 0, 2) == (0, 2)
    t = tmp_path / "a.jsonl"
    t.write_text('{"type":"agent-color",broken\n', encoding="utf-8")
    assert b.scan_agent_color(str(t), 0, 4)[1] == 4


def test_unknown_color_name_means_no_color(tmp_path):
    t = tmp_path / "a.jsonl"
    t.write_text(_color_line("red") + _color_line("chartreuse"), encoding="utf-8")
    assert b.scan_agent_color(str(t), 0, 0)[1] == 0


def test_color_reaches_snapshot_and_debug(clock, liveness, sink, tmp_path):
    t = tmp_path / "a.jsonl"
    t.write_text(_msg_line() + _color_line("purple"), encoding="utf-8")
    br = make_bridge(b.Config(), clock, liveness, sink)
    br.handle_event({"event": "start", "session_id": "a", "cwd": "/w/a",
                     "transcript": str(t)})
    assert "c" not in br.build_snapshot()["sessions"][0]   # до сверки цвета не знаем
    br._dirty.clear()
    assert br.refresh_sizes() is True and br._dirty.is_set()
    assert br.build_snapshot()["sessions"][0]["c"] == b.COLOR_CODE["purple"]
    assert br.build_debug()["sessions"][0]["color"] == "purple"
    br._dirty.clear()
    assert br.refresh_sizes() is False                     # ничего не поменялось
    with open(t, "a", encoding="utf-8") as f:
        f.write(_color_line("default"))
    assert br.refresh_sizes() is True
    assert "c" not in br.build_snapshot()["sessions"][0]


def test_new_transcript_path_rescans_color(clock, liveness, sink, tmp_path):
    t1, t2 = tmp_path / "1.jsonl", tmp_path / "2.jsonl"
    t1.write_text(_color_line("red") + _msg_line() * 50, encoding="utf-8")
    t2.write_text(_color_line("cyan"), encoding="utf-8")   # короче t1: offset бы соврал
    br = make_bridge(b.Config(), clock, liveness, sink)
    br.handle_event({"event": "start", "session_id": "a", "cwd": "/w/a",
                     "transcript": str(t1)})
    br.refresh_sizes()
    br.handle_event({"event": "working", "session_id": "a", "transcript": str(t2)})
    assert br.sessions["a"].color_off == 0
    br.refresh_sizes()
    assert br.sessions["a"].color == b.COLOR_CODE["cyan"]


def test_discovered_transcript_rescans_color(clock, liveness, sink, tmp_path):
    t = tmp_path / "a.jsonl"
    t.write_text(_color_line("green"), encoding="utf-8")
    br = make_bridge(b.Config(), clock, liveness, sink)
    br._transcript_probe = lambda sid: str(t)
    br.handle_event({"event": "start", "session_id": "a", "cwd": "/w/a"})
    br.sessions["a"].color_off = 999              # остаток от прежнего файла
    br.refresh_sizes()
    assert br.sessions["a"].color == b.COLOR_CODE["green"]


# ---------------------------------------------------------------- снимок экрана
# Сборщик разбирает поток от платы, где ассистент не может ничего проверить
# глазами: плитки приходят вперемешку с диагностикой, а ошибка сборки даст
# просто криво выглядящую картинку — то есть будет принята за баг отрисовки.

def _shot_stream(w, h, tiles):
    """Поток строк ровно в том формате, в котором его печатает прошивка."""
    yield json.dumps({"esp": "shot", "w": w, "h": h})
    for (tx, ty, tw, th, color) in tiles:
        yield json.dumps({"esp": "tile", "x": tx, "y": ty, "w": tw, "h": th})
        for _ in range(th):
            yield "".join(f"{color:04X}" for _ in range(tw))
    yield json.dumps({"esp": "shot_end"})


def test_shot_collector_assembles_tiles():
    c = b.ShotCollector()
    c.start()
    for line in _shot_stream(4, 4, [(0, 0, 2, 2, 0xF800), (2, 2, 2, 2, 0x07E0)]):
        c.feed(line)
    assert c.done.is_set()
    assert c.pixels[0] == 0xF800 and c.pixels[1] == 0xF800      # плитка слева сверху
    assert c.pixels[4 * 2 + 2] == 0x07E0                        # плитка справа снизу
    assert c.pixels[3] == 0                                     # чего не присылали — чёрное


def test_shot_collector_ignores_noise():
    """Диагностика и мусор в общем канале не должны рвать сбор."""
    c = b.ShotCollector()
    c.start()
    lines = list(_shot_stream(2, 2, [(0, 0, 2, 2, 0x001F)]))
    noisy = [lines[0], '{"esp":"boot","ver":14}', lines[1], "не hex вообще",
             lines[2], "{битый json", lines[3], lines[4]]
    for line in noisy:
        c.feed(line)
    assert c.done.is_set()
    assert c.pixels == [0x001F] * 4


def test_shot_collector_survives_truncated_stream(tmp_path):
    """Плата может замолчать посередине — PNG всё равно должен получиться."""
    c = b.ShotCollector()
    c.start()
    for line in list(_shot_stream(4, 4, [(0, 0, 4, 4, 0xFFFF)]))[:3]:
        c.feed(line)
    assert not c.done.is_set()
    path = c.save(str(tmp_path / "shot.png"))
    assert path and os.path.getsize(path) > 0


def test_shot_collector_clips_oversized_tile():
    """Плитка у правого края шире остатка экрана — не должна залезать в след. строку."""
    c = b.ShotCollector()
    c.start()
    c.feed(json.dumps({"esp": "shot", "w": 3, "h": 2}))
    c.feed(json.dumps({"esp": "tile", "x": 2, "y": 0, "w": 3, "h": 1}))
    c.feed("F800F800F800")
    c.feed(json.dumps({"esp": "shot_end"}))
    assert c.pixels == [0, 0, 0xF800, 0, 0, 0]


def test_write_png_is_valid_and_expands_colors(tmp_path):
    p = str(tmp_path / "x.png")
    b.write_png(p, 2, 1, [0xF800, 0x07E0])
    data = open(p, "rb").read()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    import struct, zlib
    # IHDR сразу после сигнатуры: ширина/высота/глубина/тип цвета
    w, h, depth, ctype = struct.unpack(">IIBB", data[16:26])
    assert (w, h, depth, ctype) == (2, 1, 8, 2)
    # пиксели: чистый красный и чистый зелёный после расширения 5/6 бит в 8
    idat = data[data.index(b"IDAT") + 4:]
    raw = zlib.decompress(idat[:struct.unpack(">I", data[data.index(b"IDAT") - 4:data.index(b"IDAT")])[0]])
    assert raw == bytes([0, 255, 0, 0, 0, 255, 0])


def test_request_shot_writes_png(tmp_path, bridge):
    """Полный путь: команда ушла в sink, плитки пришли, PNG на диске."""
    br = bridge
    lines = list(_shot_stream(4, 2, [(0, 0, 4, 2, 0x1234)]))

    def fake_send(line):
        assert line == '{"cmd":"shot"}\n'
        for x in lines:
            br.shot.feed(x)
        return True

    br.sink.send = fake_send
    path = br.request_shot(str(tmp_path / "s.png"), timeout=0.1)
    assert path and os.path.getsize(path) > 0
    assert br.shot.pixels == [0x1234] * 8


def test_request_shot_without_serial_returns_none(tmp_path, bridge):
    br = bridge
    br.sink.send = lambda line: False            # порта нет
    assert br.request_shot(str(tmp_path / "s.png"), timeout=0.01) is None


def test_shot_collector_decodes_rle_and_dup():
    """Сжатые формы должны дать ровно ту же картинку, что сырой hex."""
    c = b.ShotCollector()
    c.start()
    c.feed(json.dumps({"esp": "shot", "w": 4, "h": 3}))
    c.feed(json.dumps({"esp": "tile", "x": 0, "y": 0, "w": 4, "h": 3}))
    c.feed("L02F8000207E0")            # 2 красных, 2 зелёных
    c.feed("#2")                        # ещё две такие же строки
    c.feed(json.dumps({"esp": "shot_end"}))
    row = [0xF800, 0xF800, 0x07E0, 0x07E0]
    assert c.pixels == row * 3
    assert c.complete


def test_shot_dup_before_any_row_is_ignored():
    c = b.ShotCollector()
    c.start()
    c.feed(json.dumps({"esp": "shot", "w": 2, "h": 1}))
    c.feed(json.dumps({"esp": "tile", "x": 0, "y": 0, "w": 2, "h": 1}))
    c.feed("#3")                        # повторять нечего — не должно упасть
    c.feed("00010002")
    c.feed(json.dumps({"esp": "shot_end"}))
    assert c.pixels == [1, 2]


def test_shot_dup_does_not_cross_tiles():
    """Плитки разной ширины: повтор из предыдущей плитки испортил бы строку."""
    c = b.ShotCollector()
    c.start()
    c.feed(json.dumps({"esp": "shot", "w": 4, "h": 2}))
    c.feed(json.dumps({"esp": "tile", "x": 0, "y": 0, "w": 4, "h": 1}))
    c.feed("0001000200030004")
    c.feed(json.dumps({"esp": "tile", "x": 0, "y": 1, "w": 4, "h": 1}))
    c.feed("#1")                        # предыдущей строки в этой плитке нет
    c.feed("0005000600070008")
    c.feed(json.dumps({"esp": "shot_end"}))
    assert c.pixels == [1, 2, 3, 4, 5, 6, 7, 8]


def test_shot_completeness_detects_truncation():
    """Обрыв должен быть виден флагом, а не только криво выглядящей картинкой."""
    c = b.ShotCollector()
    c.start()
    c.feed(json.dumps({"esp": "shot", "w": 2, "h": 4}))
    c.feed(json.dumps({"esp": "tile", "x": 0, "y": 0, "w": 2, "h": 4}))
    c.feed("00010001")                  # прислали 1 строку из 4
    c.feed(json.dumps({"esp": "shot_end"}))
    assert c.done.is_set() and not c.complete
    assert c.missing_rows == 3


def test_shot_completeness_true_only_when_all_rows_arrived():
    c = b.ShotCollector()
    c.start()
    for line in _shot_stream(4, 2, [(0, 0, 4, 2, 0x1234)]):
        c.feed(line)
    assert c.complete and c.missing_rows == 0


def test_shot_rle_matches_raw_for_same_row():
    """Оба формата — один и тот же пиксельный результат (иначе снимок врёт)."""
    raw, rle = b.ShotCollector(), b.ShotCollector()
    row = [0x1111] * 3 + [0x2222] * 2
    for c, line in ((raw, "".join(f"{v:04X}" for v in row)), (rle, "L031111022222")):
        c.start()
        c.feed(json.dumps({"esp": "shot", "w": 5, "h": 1}))
        c.feed(json.dumps({"esp": "tile", "x": 0, "y": 0, "w": 5, "h": 1}))
        c.feed(line)
        c.feed(json.dumps({"esp": "shot_end"}))
    assert raw.pixels == rle.pixels == row


def test_http_enc_endpoint_drives_screens_and_pages():
    """POST /enc — единственный способ проверить ручку без железа."""
    server, port = _serve()
    try:
        def enc(ev):
            with _post(port, "/enc", json.dumps({"enc": ev}).encode()) as r:
                return json.loads(r.read())

        for i in range(8):                   # две страницы
            server.bridge.handle_event({"event": "start", "session_id": f"e{i}",
                                        "cwd": f"/w/p{i}"})
        def held(ev):
            with _post(port, "/enc", json.dumps({"enc": ev, "held": True}).encode()) as r:
                return json.loads(r.read())

        assert held("cw")["screen"] == 1
        assert held("cw")["screen"] == 2
        assert held("cw")["screen"] == 3
        assert held("cw")["screen"] == 4
        r = held("cw")
        assert r["screen"] == 0 and r["pages"] == 2
        assert enc("cw")["page"] == 1
        assert enc("ccw")["page"] == 0
        assert enc("hold")["sleeping"] is True
        r = enc("cw")                        # первый щелчок из сна только будит
        assert r["sleeping"] is False and r["page"] == 0
    finally:
        server.shutdown()
        server.server_close()


def test_http_enc_rejects_garbage():
    server, port = _serve()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(port, "/enc", json.dumps({"enc": "спляши"}).encode())
        assert exc.value.code == 400
    finally:
        server.shutdown()
        server.server_close()


# ------------------------------------------------------------------ рулетка обеда
# Список мест и победитель живут на мосту: список — состояние (правится без
# перепрошивки), «не повторять прошлого» — правило, которому нужна память.

def write_places(tmp_path, names, key="places"):
    p = tmp_path / "places.json"
    p.write_text(json.dumps({key: names}, ensure_ascii=False), encoding="utf-8")
    return str(p)


def test_prepare_place_uppercases_and_shortens():
    assert b.prepare_place("Пельменная") == "ПЕЛЬМЕННАЯ"
    assert b.prepare_place("  фьюжн   экспресс ") == "ФЬЮЖН ЭКСПРЕСС"
    # '№' заменяется: лигатурный глиф в пяти пикселях выходит кривым
    assert b.prepare_place("Столовая №5") == "СТОЛОВАЯ N5"
    long = b.prepare_place("Очень длинное название кафе за углом")
    assert len(long) == b.PLACE_NAME_MAX and "~" in long


def test_load_places_keeps_every_place(tmp_path):
    # Потолка нет намеренно: раньше стояли 12, и всё сверх молча пропадало —
    # человек правил файл и не находил своё место на барабане.
    path = write_places(tmp_path, [f"Место {i}" for i in range(30)])
    places = b.load_places(path)
    assert len(places) == 30
    assert places[0] == "МЕСТО 0" and places[-1] == "МЕСТО 29"


def test_load_places_accepts_bare_array(tmp_path):
    p = tmp_path / "bare.json"
    p.write_text(json.dumps(["Наполи", "Сказка"], ensure_ascii=False), encoding="utf-8")
    assert b.load_places(str(p)) == ["НАПОЛИ", "СКАЗКА"]


def test_load_places_skips_junk_entries(tmp_path):
    path = write_places(tmp_path, ["Наполи", "", None, 42, "  ", "Сказка"])
    assert b.load_places(path) == ["НАПОЛИ", "СКАЗКА"]


def test_load_places_returns_none_on_broken_file(tmp_path):
    # None и пустой список различаются: на None мост держит прошлый состав
    assert b.load_places(str(tmp_path / "нет-файла.json")) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{это не json", encoding="utf-8")
    assert b.load_places(str(bad)) is None
    wrong = tmp_path / "wrong.json"
    wrong.write_text('{"places": "строка вместо списка"}', encoding="utf-8")
    assert b.load_places(str(wrong)) is None


def roulette_bridge(tmp_path, names=("Наполи", "Сказка", "Ростикс"), seed=1):
    # points_file обязателен: рулетка берёт оттуда номер своего ответа, и без явного
    # пути тест полез бы в боевой файл состояния пользователя.
    cfg = b.Config(max_sessions=6, places_file=write_places(tmp_path, list(names)),
                   points_file=str(tmp_path / "points.json"))
    return b.Bridge(cfg, sink=CollectingSink(), clock=FakeClock(), is_alive=FakeLiveness(),
                    wall_clock=lambda: 1_700_000_000.0, registry_probe=lambda: None,
                    rng=random.Random(seed))


def test_roulette_snapshot_shape(tmp_path):
    br = roulette_bridge(tmp_path)
    br.screen = 2
    snap = br.build_snapshot()
    assert snap["scr"] == 2
    # названий в снэпшоте нет: они едут отдельными порциями, снэпшот везёт ревизию
    assert snap["roul"]["rev"] == b.places_rev(["НАПОЛИ", "СКАЗКА", "РОСТИКС"])
    assert snap["roul"]["win"] == -1 and snap["roul"]["sp"] == 0
    # строка снэпшота обязана влезать в приёмный буфер прошивки
    assert len(br.snapshot_line().encode("utf-8")) < 1024


def test_roulette_never_repeats_previous_winner(tmp_path):
    br = roulette_bridge(tmp_path, names=[f"Место {i}" for i in range(6)])
    seen = []
    for _ in range(40):
        assert br.spin_roulette() is True
        seen.append(br.roul_win)
    assert all(a != c for a, c in zip(seen, seen[1:])), "подряд выпало одно и то же"
    assert len(set(seen)) > 1, "выбор вообще не меняется"
    assert br.roul_spin == 40


def test_roulette_single_place_always_wins(tmp_path):
    br = roulette_bridge(tmp_path, names=["Пельменная"])
    for _ in range(3):
        assert br.spin_roulette() is True
        assert br.roul_win == 0


def test_roulette_empty_list_does_not_spin(tmp_path):
    br = roulette_bridge(tmp_path, names=[])
    assert br.spin_roulette() is False
    assert br.roul_win == -1


def test_roulette_reloads_file_by_mtime(tmp_path):
    br = roulette_bridge(tmp_path)
    br.refresh_places()
    assert br.places == ["НАПОЛИ", "СКАЗКА", "РОСТИКС"]
    path = pathlib.Path(br.places_path())
    path.write_text(json.dumps({"places": ["Кайзервюрст"]}, ensure_ascii=False), encoding="utf-8")
    os.utime(path, (1e9, 1e9))                    # заведомо иной mtime
    assert br.refresh_places() is True
    assert br.places == ["КАЙЗЕРВЮРСТ"]
    assert br.refresh_places() is False            # второй раз без изменений


def test_roulette_keeps_list_when_file_breaks(tmp_path):
    """Файл могли править в момент чтения — обнулять барабан из-за этого нельзя."""
    br = roulette_bridge(tmp_path)
    br.refresh_places()
    path = pathlib.Path(br.places_path())
    path.write_text("{сломано", encoding="utf-8")
    os.utime(path, (1e9, 1e9))
    br.refresh_places()
    assert br.places == ["НАПОЛИ", "СКАЗКА", "РОСТИКС"]
    path.unlink()
    br.refresh_places()
    assert br.places == ["НАПОЛИ", "СКАЗКА", "РОСТИКС"]


def test_roulette_win_resets_when_list_changes(tmp_path):
    br = roulette_bridge(tmp_path)
    br.spin_roulette()
    assert br.roul_win >= 0
    path = pathlib.Path(br.places_path())
    path.write_text(json.dumps({"places": ["Наполи"]}, ensure_ascii=False), encoding="utf-8")
    os.utime(path, (1e9, 1e9))
    br.refresh_places()
    assert br.roul_win == -1, "старый индекс мог указывать в пустоту"


def test_roulette_spin_via_encoder_marks_dirty(tmp_path):
    br = roulette_bridge(tmp_path)
    br.screen = 2
    assert br.handle_encoder("spin") is True
    assert br.roul_spin == 1
    assert 0 <= br.roul_win < 3


def test_places_chunks_cover_whole_list_in_order(tmp_path):
    """Длинный список доезжает целиком: порции идут подряд и склеиваются обратно."""
    names = [f"МЕСТО НОМЕР {i}" for i in range(40)]
    lines = b.places_chunks(names)
    assert len(lines) > 1, "40 мест обязаны не влезть в одну строку — иначе тест пустой"
    rebuilt, expect_i = [], 0
    for line in lines:
        assert len(line.encode("utf-8")) <= b.PLACES_LINE_MAX + 1   # +1 — перевод строки
        pl = json.loads(line)["pl"]
        assert pl["rev"] == b.places_rev(names) and pl["n"] == 40
        assert pl["i"] == expect_i, "порции обязаны идти по порядку: плата так и складывает"
        expect_i += len(pl["p"])
        rebuilt += pl["p"]
    assert rebuilt == names
    # b — размер буфера, который плата выделит под имена: имена с завершающими нулями
    assert json.loads(lines[0])["pl"]["b"] == sum(len(n.encode("utf-8")) + 1 for n in names)


def test_places_chunks_of_empty_list_still_sent(tmp_path):
    # Пустой список — тоже состав: плата обязана очистить барабан, а не держать старое
    lines = b.places_chunks([])
    assert len(lines) == 1 and json.loads(lines[0])["pl"]["n"] == 0


def test_places_rev_changes_with_content():
    assert b.places_rev(["А", "Б"]) != b.places_rev(["Б", "А"])
    assert b.places_rev(["А", "Б"]) == b.places_rev(["А", "Б"])


def test_long_list_travels_to_board(tmp_path):
    """Тридцать мест: снэпшот остаётся коротким, а список уезжает по запросу платы."""
    br = roulette_bridge(tmp_path, names=[f"Место {i}" for i in range(30)])
    br.screen = 2
    br.push("test")
    assert len(br.snapshot_line().encode("utf-8")) < 1024
    br.sink.lines.clear()
    assert br.handle_encoder("places") is False, "запрос списка — не жест человека"
    got = []
    for line in br.sink.lines:
        got += json.loads(line)["pl"]["p"]
    assert got == br.places and len(got) == 30


def test_repeated_places_requests_are_flagged(tmp_path, caplog):
    """Плата просит один и тот же список по кругу — значит он до неё не доезжает.

    Ровно так и было на живой плате: порция не влезала в арену JSON прошивки, плата
    молча просила снова каждые пять секунд, а на экране стояло «0 МЕСТ». Сама она об
    этом сказать не может — считать повторы обязан мост.
    """
    br = roulette_bridge(tmp_path)
    with caplog.at_level("WARNING"):
        for _ in range(3):
            br.handle_encoder("places")
    assert any("просит список мест" in r.message for r in caplog.records)


def test_places_request_does_not_wake_screen(tmp_path):
    br = roulette_bridge(tmp_path)
    br.set_sleep(True)
    br.handle_encoder("places")
    assert br.sleeping is True, "плата просит список — человек тут ни при чём"


def test_roulette_picks_only_what_board_took(tmp_path):
    """Плата не уместила весь список — крутим среди принятых, а не в пустоту."""
    br = roulette_bridge(tmp_path, names=[f"Место {i}" for i in range(30)])
    br.refresh_places()
    br.note_esp_health(json.dumps({"esp": "places", "rev": b.places_rev(br.places), "n": 12}))
    assert br.places_fit() == 12
    for _ in range(30):
        assert br.spin_roulette() is True
        assert 0 <= br.roul_win < 12
    # список сменился — прошлый отчёт платы к нему не относится
    path = pathlib.Path(br.places_path())
    path.write_text(json.dumps({"places": ["Наполи"]}, ensure_ascii=False), encoding="utf-8")
    os.utime(path, (1e9, 1e9))
    br.refresh_places()
    assert br.places_fit() == 1


# ------------------------------------------------------- обед: режим на выбывание

def test_cull_first_spin_cuts_to_five_finalists(tmp_path):
    """Первая раскрутка сокращает поле до пятёрки — иначе круг это 24 раскрутки."""
    br = roulette_bridge(tmp_path, names=[f"Место {i}" for i in range(25)])
    br.set_roul_mode(1)
    assert br.cull_round() is True
    assert len(br.roul_alive()) == b.ROUL_FINALISTS
    assert len(br.roul_seq) == 25 - b.ROUL_FINALISTS, "порядок вылета едет на плату целиком"
    assert len(set(br.roul_seq)) == len(br.roul_seq), "одно место вылетело дважды"


def test_cull_then_one_per_spin_until_champion(tmp_path):
    br = roulette_bridge(tmp_path, names=[f"Место {i}" for i in range(9)])
    br.set_roul_mode(1)
    br.cull_round()
    assert len(br.roul_alive()) == 5 and br.roul_champ == -1
    for left in (4, 3, 2, 1):
        assert br.cull_round() is True
        assert len(br.roul_seq) == 1, "в финале выбывает по одному"
        assert len(br.roul_alive()) == left
    assert br.roul_champ >= 0, "остался один — он и победитель"
    assert br.cull_round() is False, "круг сыгран, дальше только сброс"


def test_round_reset_returns_everyone(tmp_path):
    br = roulette_bridge(tmp_path, names=[f"Место {i}" for i in range(8)])
    br.set_roul_mode(1)
    br.cull_round()
    br.cull_round()
    sp = br.roul_spin
    assert br.reset_round() is True
    assert br.roul_alive() == list(range(8)) and br.roul_champ == -1
    assert br.roul_spin > sp, "номер ответа обязан вырасти: плата поймёт, что состояние новое"


def test_cull_mask_and_snapshot_shape(tmp_path):
    br = roulette_bridge(tmp_path, names=[f"Место {i}" for i in range(12)])
    br.screen = 2
    br.set_roul_mode(1)
    br.cull_round()
    roul = br.build_snapshot()["roul"]
    assert roul["md"] == 1
    mask = int(roul["out"], 16)
    assert [i for i in range(12) if mask >> i & 1] == sorted(br.roul_out)
    assert roul["seq"] == br.roul_seq
    assert len(br.snapshot_line().encode("utf-8")) < 1024


def test_click_switches_mode_and_double_click_resets(tmp_path):
    br = roulette_bridge(tmp_path)
    br.screen = 2
    assert br.handle_encoder("key") is True and br.roul_mode == 1
    br.cull_round()
    assert br.roul_out, "круг начался"
    assert br.handle_encoder("dbl") is True and not br.roul_out
    assert br.handle_encoder("key") is True and br.roul_mode == 0
    # вне экрана обеда клик не делает ничего: экраны листаются вращением с зажатой
    br.screen = 0
    assert br.handle_encoder("key") is False and br.screen == 0
    assert br.handle_encoder("dbl") is False


def test_new_places_file_cancels_round(tmp_path):
    """Список сменился — выбывшие указывают в другой состав, круг обязан сброситься."""
    br = roulette_bridge(tmp_path, names=[f"Место {i}" for i in range(8)])
    br.set_roul_mode(1)
    br.cull_round()
    assert br.roul_out
    path = pathlib.Path(br.places_path())
    path.write_text(json.dumps({"places": ["Наполи", "Сказка"]}, ensure_ascii=False),
                    encoding="utf-8")
    os.utime(path, (1e9, 1e9))
    br.refresh_places()
    assert not br.roul_out and br.roul_champ == -1


def test_debug_exposes_roulette(tmp_path):
    br = roulette_bridge(tmp_path)
    br.spin_roulette()
    dbg = br.build_debug()["bridge"]
    assert dbg["places"] == ["НАПОЛИ", "СКАЗКА", "РОСТИКС"]
    assert dbg["roulette_spins"] == 1
    assert dbg["roulette_win"] in dbg["places"]


# ------------------------------------------------------ баллы и автомат на баллы
# Баллы капают за минуты в WORKING и тратятся в автомате. Исход считает мост:
# счёт — состояние, оно обязано переживать перезагрузку платы.

def slot_bridge(tmp_path, clock=None, point_min=30, bet=5, seed=7):
    clock = clock or FakeClock()
    cfg = b.Config(max_sessions=6, point_min=point_min, slot_bet=bet,
                   points_file=str(tmp_path / "points.json"))
    return b.Bridge(cfg, sink=CollectingSink(), clock=clock, is_alive=FakeLiveness(),
                    wall_clock=clock.wall, registry_probe=lambda: None,
                    rng=random.Random(seed)), clock


def test_points_accrue_only_while_working(tmp_path):
    br, clock = slot_bridge(tmp_path, point_min=1)     # балл за минуту — быстрее в тесте
    br.handle_event({"event": "start", "session_id": "s", "cwd": "/w/p"})
    br.handle_event({"event": "idle", "session_id": "s"})
    br._work_mark = clock()
    clock.advance(120)
    assert br.accrue_points() is False, "в IDLE баллы капать не должны"
    assert br.points == 0

    br.handle_event({"event": "working", "session_id": "s"})
    br._work_mark = clock()
    clock.advance(60)
    assert br.accrue_points() is True
    assert br.points == 1 and br.pts_earned == 1


def test_points_ignore_long_gaps(tmp_path):
    """Мост стоял или часы прыгнули — время не начисляем, иначе балл за простой."""
    br, clock = slot_bridge(tmp_path, point_min=1)
    br.handle_event({"event": "start", "session_id": "s", "cwd": "/w/p"})
    br.handle_event({"event": "working", "session_id": "s"})
    br._work_mark = clock()
    clock.advance(3600)
    assert br.accrue_points() is False
    assert br.points == 0


def test_points_survive_restart(tmp_path):
    br, clock = slot_bridge(tmp_path, point_min=1)
    br.handle_event({"event": "start", "session_id": "s", "cwd": "/w/p"})
    br.handle_event({"event": "working", "session_id": "s"})
    br._work_mark = clock()
    clock.advance(180)
    br.accrue_points()
    assert br.points == 3

    again, _ = slot_bridge(tmp_path)                   # «перезапуск» моста
    again.load_points()
    assert again.points == 3 and again.pts_earned == 3


def test_points_file_broken_starts_from_zero(tmp_path):
    (tmp_path / "points.json").write_text("{обрезано", encoding="utf-8")
    br, _ = slot_bridge(tmp_path)
    br.load_points()
    assert br.points == 0, "битый файл счёта не должен валить мост"


def test_slot_spin_deducts_bet_and_pays(tmp_path):
    br, _ = slot_bridge(tmp_path, bet=5)
    br.points = 100
    br._points_loaded = True
    assert br.spin_slot() is True
    a, b_, c = br.slot_reels
    if a == b_ == c:
        expected = 100 - 5 + round(5 * b.SLOT_PAY_TRIPLE)
    elif a == b_ or b_ == c or a == c:
        expected = 100 - 5 + round(5 * b.SLOT_PAY_PAIR)
    else:
        expected = 95
    assert br.points == expected
    assert br.slot_sp == 1 and br.pts_spins == 1


def test_slot_refuses_without_points(tmp_path):
    br, _ = slot_bridge(tmp_path, bet=5)
    br.points = 4
    br._points_loaded = True
    assert br.spin_slot() is False
    assert br.points == 4, "ставка не должна списываться, если её не хватило"
    assert br.slot_win == -1, "прошивке нужен признак «не хватило», а не тихий отказ"
    assert br.slot_sp == 1, "номер спина всё равно меняется, иначе экран не обновится"


def test_slot_payouts_cover_all_three_cases(tmp_path):
    """Все три исхода должны встречаться и считаться по таблице."""
    br, _ = slot_bridge(tmp_path, bet=5)
    br._points_loaded = True
    seen = set()
    for _ in range(400):
        br.points = 100
        br.spin_slot()
        a, b_, c = br.slot_reels
        kind = "3" if a == b_ == c else ("2" if a == b_ or b_ == c or a == c else "0")
        seen.add(kind)
        if kind == "3":
            assert br.slot_win == round(5 * b.SLOT_PAY_TRIPLE)
        elif kind == "2":
            assert br.slot_win == round(5 * b.SLOT_PAY_PAIR)
        else:
            assert br.slot_win == 0
    assert seen == {"0", "2", "3"}, f"встретились не все исходы: {seen}"


def test_slot_return_matches_payout_table(tmp_path):
    """Фактическая отдача обязана сойтись с таблицей выплат.

    Ждём не «меньше ставки»: при 81% игрок уходил в минус на любой дистанции, и
    автомат превращался в налог на баллы. Теперь коэффициенты дают ≈1.08 — счёт
    качает в обе стороны. Ожидание считается из констант, а не вписано числом,
    иначе тест придётся править руками при каждой правке выплат.
    """
    br, _ = slot_bridge(tmp_path, bet=5, seed=1)
    br._points_loaded = True
    n = b.SLOT_SYMS
    want = (b.SLOT_PAY_TRIPLE / (n * n) +          # три одинаковых
            b.SLOT_PAY_PAIR * 3 * (n - 1) / (n * n))  # ровно два одинаковых
    spins, won = 3000, 0
    for _ in range(spins):
        br.points = 100
        br.spin_slot()
        won += br.slot_win
    rtp = won / (spins * 5)
    assert abs(rtp - want) < 0.12, f"отдача {rtp:.2f}, а таблица обещает {want:.2f}"
    assert 0.95 <= want <= 1.10, f"отдача {want:.3f} — целимся около единицы"

    # Матожидание считаем ТОЧНО, перебором всех исходов и с целочисленным округлением
    # выплат: аналитика выше округления не видит, а игрок получает целые баллы.
    bet, n = 5, b.SLOT_SYMS
    ev = 0
    for a in range(n):
        for c in range(n):
            for d in range(n):
                if a == c == d:
                    ev += int(round(bet * b.SLOT_PAY_TRIPLE)) - bet
                elif a == c or c == d or a == d:
                    ev += int(round(bet * b.SLOT_PAY_PAIR)) - bet
                else:
                    ev -= bet
    ev /= n ** 3
    assert -0.1 <= ev <= 0.4, f"матожидание {ev:+.3f} балла за спин при ставке {bet}"

    # Не только СКОЛЬКО отдаётся, но и ГДЕ это лежит: если вся отдача в тройке
    # (1/36), счёт разоряется даже при честной единице — так и вышло на живом
    # прогоне, 79 спинов без единой тройки. Требуем, чтобы частые пары давали
    # заметную долю возврата, а не символическую.
    pair_share = b.SLOT_PAY_PAIR * 3 * (n - 1) / (n * n) / want
    assert pair_share > 0.6, (f"на пары приходится лишь {pair_share:.0%} отдачи — "
                              f"игра снова превращается в лотерею на джекпот")


def test_slot_best_win_is_a_record(tmp_path):
    br, _ = slot_bridge(tmp_path, bet=5)
    br._points_loaded = True
    for _ in range(200):
        br.points = 100
        br.spin_slot()
    assert br.pts_best == round(5 * b.SLOT_PAY_TRIPLE), "рекорд должен дойти до тройки"


def test_slot_snapshot_shape(tmp_path):
    br, _ = slot_bridge(tmp_path, bet=5)
    br.points = 42
    br._points_loaded = True
    br.screen = 3
    snap = br.build_snapshot()
    assert snap["scr"] == 3
    slot = snap["slot"]
    assert slot["pts"] == 42 and slot["bet"] == 5
    assert len(slot["r"]) == 3 and all(0 <= i < b.SLOT_SYMS for i in slot["r"])
    assert 0 <= slot["prg"] <= 99
    assert len(br.snapshot_line().encode("utf-8")) < 1024


def test_five_screens_cycle(tmp_path):
    br, _ = slot_bridge(tmp_path)
    assert b.Bridge.SCREENS == 5
    seen = []
    for _ in range(6):
        br.handle_encoder("cw", held=True)
        seen.append(br.screen)
    assert seen == [1, 2, 3, 4, 0, 1]


def test_slot_event_from_firmware_spins(tmp_path):
    br, _ = slot_bridge(tmp_path, bet=5)
    br.points = 50
    br._points_loaded = True
    br.screen = 3
    assert br.handle_encoder("slot") is True
    assert br.slot_sp == 1 and br.points != 50


# ------------------------------------------------------------------ краш
# Точку взрыва бросает мост при пуске, множитель растит плата; «забрал» приезжает
# с множителем, который плата показывала в миг нажатия.
def crash_bridge(tmp_path, points=1000, seed=3):
    br, clock = slot_bridge(tmp_path, seed=seed)
    br._points_loaded = True
    br.points = points
    br.screen = 4
    return br


def test_crash_point_bounds():
    assert b.crash_point(0.0) == 100, "u=0 — взрыв на старте, ниже x1.00 не бывает"
    assert b.crash_point(b.CRASH_DUD) == 114, "сразу за «не взлетела» — x1.1/0.96"
    assert b.crash_point(0.5) == 220
    assert b.crash_point(0.999) == b.CRASH_CAP
    assert b.crash_point(0.9999) == b.CRASH_CAP, "выше Луны не летаем"
    assert b.crash_point(1.0) == b.CRASH_CAP


def test_crash_every_target_returns_the_same(tmp_path):
    """P(взрыв не раньше m) = EDGE/m: стратегия «ждать x2» и «ждать x20» обязаны
    давать одну отдачу — иначе одна из них просто правильная, и играть неинтересно."""
    n = 200_000
    us = [(i + 0.5) / n for i in range(n)]            # ровная сетка вместо случайности
    xs = [b.crash_point(u) for u in us]
    edge = b.CRASH_EDGE / 100
    for target in (120, 200, 500, 2000):
        ev = sum(target / 100 for x in xs if x > target) / n
        assert edge - 0.02 < ev < edge + 0.005, f"цель x{target / 100}: отдача {ev:.3f}"
    instant = sum(1 for x in xs if x == 100) / n
    assert abs(instant - b.CRASH_DUD) < 0.001, f"взрыв на старте: {instant:.3f}"
    assert not any(100 < x < 114 for x in xs), "сразу после старта не взрывается"


def test_crash_go_takes_bet_and_opens_round(tmp_path):
    br = crash_bridge(tmp_path, points=1000)
    assert br.handle_encoder("go", arg={"b": 50}) is True
    assert br.points == 950 and br.crash_bet == 50 and br.crash_st == b.CR_FLY
    assert 100 <= br.crash_x <= b.CRASH_CAP
    snap = br.build_snapshot()
    assert snap["scr"] == 4
    c = snap["crash"]
    assert c["sp"] == 1 and c["st"] == b.CR_FLY and c["x"] == br.crash_x
    assert c["pts"] == 950 and c["bet"] == 50
    assert c["h"] == "", "открытый раунд в историю не попадает — это был бы спойлер"


def test_crash_cash_below_crash_point_pays(tmp_path):
    br = crash_bridge(tmp_path, points=1000)
    br.crash_go(50)
    br.crash_x = 500
    assert br.handle_encoder("cash", arg={"sp": br.crash_sp, "m": 237}) is True
    assert br.points == 950 + 50 * 237 // 100
    assert br.crash_st == b.CR_CASHED and br.crash_cm == 237 and br.crash_win == 118
    assert br.crash_hist == [500], "после выплаты точка взрыва уходит в историю"
    assert br.crash_best_m == 237 and br.crash_best_win == 118
    # второй «забрал» за тот же раунд — не платится
    assert br.crash_cash(br.crash_sp, 300) is False
    assert br.points == 950 + 118


def test_crash_cash_too_late_is_a_bust(tmp_path):
    br = crash_bridge(tmp_path, points=1000)
    br.crash_go(100)
    br.crash_x = 187
    assert br.crash_cash(br.crash_sp, 187) is True, "на самой точке ракета уже взорвалась"
    assert br.points == 910 and br.crash_st == b.CR_BUST and br.crash_win == 0, "слив со страховкой"


def test_crash_cash_for_other_round_ignored(tmp_path):
    br = crash_bridge(tmp_path)
    br.crash_go(10)
    br.crash_x = 900
    assert br.crash_cash(br.crash_sp - 1, 150) is False
    assert br.crash_cash("мусор", 150) is False
    assert br.crash_st == b.CR_FLY


def test_crash_bust_closes_round(tmp_path):
    br = crash_bridge(tmp_path, points=2000)
    br.crash_go(100)
    x = br.crash_x
    assert br.handle_encoder("bust", arg={"sp": br.crash_sp}) is True
    assert br.crash_st == b.CR_BUST and br.points == 1910, "страховка вернула 10 из 100" and br.crash_hist == [x]
    assert br.crash_bust(br.crash_sp) is False, "закрытый раунд второй раз не закрывается"
    assert br.crash_bust(None) is False


def test_crash_unclosed_round_is_lost_on_next_go(tmp_path):
    """Взрыв потерялся (плата перезагрузилась в полёте) — раунд проигран, а не вечен."""
    br = crash_bridge(tmp_path, points=100)
    br.crash_go(10)
    first = br.crash_x
    br.crash_go(10)
    assert br.crash_hist == [first] and br.points == 81 and br.crash_sp == 2, "страховка +1"


def test_crash_refuses_without_points(tmp_path):
    br = crash_bridge(tmp_path, points=0)
    assert br.crash_go(50) is False
    assert br.points == 0 and br.crash_st == b.CR_REFUSED
    assert br.crash_sp == 1, "отказ — тоже новый номер, иначе плата ждёт ответа вечно"


def test_crash_insurance_keeps_every_target_fair_and_nonnegative():
    """Отдача раунда со страховкой 1 + c·(1 − 1/t): не ниже 1 и без риска-нуля.

    Ракета обязана уметь взорваться сразу — иначе «жать на старте» дало бы баллы
    без всякого риска, и правильная стратегия была бы одна."""
    n = 100_000
    xs = [b.crash_point((i + 0.5) / n) for i in range(n)]
    c = b.CRASH_INS_PCT / 100
    evs = {}
    for t in (105, 150, 200, 500, 2000):
        evs[t] = sum(t / 100 if x > t else c for x in xs) / n
        assert evs[t] >= 0.995, f"цель x{t / 100}: {evs[t]:.3f}"
    assert evs[105] < 1.015, "забирать сразу после старта не должно быть выгодно"
    assert evs[105] < evs[200] < evs[2000], "смелость доплачивается"
    assert min(xs) == 100, "взрыв на старте возможен"


def test_crash_cap_is_a_share_of_points():
    assert b.crash_cap(3368) == 336
    assert b.crash_cap(40) == 10, "с маленьким счётом всё равно есть на что играть"
    assert b.crash_cap(7) == 7, "пол не даёт ставить больше, чем есть"
    assert b.crash_cap(0) == 0


def test_crash_max_bets_the_cap(tmp_path):
    br = crash_bridge(tmp_path, points=7770)
    assert br.crash_go(b.CRASH_MAXBET) is True
    assert br.points == 7770 - 777 and br.crash_bet == 777
    assert br.build_crash()["bet"] == b.CRASH_MAXBET, "ручка должна вернуться на «макс»"
    assert br.build_crash()["cap"] == b.crash_cap(br.points)
    br.crash_bust(br.crash_sp)
    br.points = 0
    assert br.crash_go(b.CRASH_MAXBET) is False, "«макс» с нуля — это отказ, а не ставка 0"


def test_crash_bet_over_cap_is_cut_not_refused(tmp_path):
    """Живой вечер 21.10: 1000 при 1623 на счету. Теперь это срез до 10%."""
    br = crash_bridge(tmp_path, points=1623)
    assert br.crash_go(1000) is True
    assert br.crash_bet == 162 and br.points == 1623 - 162
    assert br.crash_pick == 1000, "выбор ручки не переписываем"


def test_crash_bet_is_clamped(tmp_path):
    br = crash_bridge(tmp_path, points=10 ** 6)
    br.crash_go(10 ** 9)
    assert br.crash_bet == b.CRASH_BETS[-1]
    br.crash_go(0)
    assert br.crash_bet == 1
    br.crash_go("x")                                  # мусор — та же ставка, что прошлая
    assert br.crash_bet == 1


def test_crash_moon_pays_without_press(tmp_path):
    br = crash_bridge(tmp_path, points=100)
    br.crash_go(10)
    br.crash_x = b.CRASH_CAP
    assert br.crash_cash(br.crash_sp, b.CRASH_CAP) is True
    assert br.crash_st == b.CR_CASHED and br.points == 90 + 10 * 100


def test_crash_round_survives_restart(tmp_path):
    """Ставка списана при пуске: перезапуск моста посреди полёта не вправе ни вернуть
    её, ни потерять выигрыш."""
    br = crash_bridge(tmp_path, points=500)
    br.crash_go(b.CRASH_MAXBET)
    br.crash_x = 300
    br.save_points()
    sp = br.crash_sp

    again, _ = slot_bridge(tmp_path)
    again.load_points()
    assert again.points == 450 and again.crash_st == b.CR_FLY and again.crash_x == 300
    assert again.crash_pick == b.CRASH_MAXBET
    assert again.crash_cash(sp, 200) is True and again.points == 550


def test_crash_history_is_capped(tmp_path):
    br = crash_bridge(tmp_path, points=10 ** 5)
    for _ in range(b.CRASH_HIST + 3):
        br.crash_go(1)
        br.crash_bust(br.crash_sp)
    assert len(br.crash_hist) == b.CRASH_HIST
    assert br.build_crash()["h"].count(",") == b.CRASH_HIST - 1
    assert len(br.snapshot_line().encode("utf-8")) < 1024


def test_crash_broken_state_block_ignored(tmp_path):
    (tmp_path / "points.json").write_text(json.dumps({"points": 5, "crash": {"x": "ой"}}),
                                          encoding="utf-8")
    br, _ = slot_bridge(tmp_path)
    br.load_points()
    assert br.points == 5 and br.crash_st == b.CR_NONE


def test_crash_args_come_through_the_serial_line():
    assert b.parse_esp_line('{"enc":"cash","sp":4,"m":237}') == {
        "enc": "cash", "held": False, "arg": {"sp": 4, "m": 237}}
    assert b.parse_esp_line('{"enc":"go","b":-1}')["arg"] == {"b": -1}
    # нецелые и логические значения — не числа краша
    assert "arg" not in b.parse_esp_line('{"enc":"cash","m":2.5,"sp":true}')


def test_http_enc_plays_crash_round():
    server, port = _serve()
    try:
        br = server.bridge
        br._points_loaded = True
        br.points = 100
        with _post(port, "/enc", json.dumps({"enc": "go", "b": 10}).encode()) as r:
            assert json.loads(r.read())["ok"] is True
        assert br.points == 90 and br.crash_st == b.CR_FLY
        br.crash_x = 500
        with _post(port, "/enc", json.dumps({"enc": "cash", "sp": br.crash_sp,
                                             "m": 300}).encode()):
            pass
        assert br.points == 120
    finally:
        server.shutdown()
        server.server_close()


def test_record_is_peak_balance_not_best_win(tmp_path):
    """Лучший выигрыш упирается в bet*8 и замирает — рекордом служит пиковый счёт."""
    br, _ = slot_bridge(tmp_path, bet=5)
    br._points_loaded = True
    br.points = 100
    br.spin_slot()
    assert br.pts_peak >= 100, "пик должен учитывать счёт до спина"
    br.points = 500
    br.spin_slot()
    assert br.pts_peak >= 500, "пик обязан расти вместе со счётом"
    assert br.build_slot()["rec"] == br.pts_peak


def test_peak_grows_with_work_too(tmp_path):
    br, clock = slot_bridge(tmp_path, point_min=1)
    br.handle_event({"event": "start", "session_id": "s", "cwd": "/w/p"})
    br.handle_event({"event": "working", "session_id": "s"})
    br._work_mark = clock()
    clock.advance(300)
    br.accrue_points()
    assert br.points == 5 and br.pts_peak == 5


def test_peak_survives_restart(tmp_path):
    br, _ = slot_bridge(tmp_path)
    br._points_loaded = True
    br.points = 77
    br.pts_peak = 77
    br.save_points()
    again, _ = slot_bridge(tmp_path)
    again.load_points()
    assert again.pts_peak == 77


def test_points_scale_with_parallel_sessions(tmp_path):
    """Пять сессий параллельно дают пять баллов за то же время: работы впятеро больше."""
    br, clock = slot_bridge(tmp_path, point_min=1)     # балл за минуту работы одной сессии
    for i in range(5):
        br.handle_event({"event": "start", "session_id": f"s{i}", "cwd": f"/w/p{i}"})
        br.handle_event({"event": "working", "session_id": f"s{i}"})
    br._work_mark = clock()
    clock.advance(60)
    assert br.accrue_points() is True
    assert br.points == 5, "пять работающих сессий за минуту должны дать пять баллов"


def test_answer_counters_survive_restart(tmp_path):
    """Номер ответа не должен обнуляться при перезапуске моста.

    По нему прошивка отличает НОВЫЙ ответ от уже показанного. Обнулившийся счётчик
    однажды совпал с тем, что плата уже видела: она сочла ответ повторным, целей не
    взяла, барабаны докатились до нуля и повисли с вечным «крутится» — при том что
    баллы мост начислил. Ошибка не воспроизводится, пока мост не перезапустят,
    поэтому проверять её надо тестом, а не руками.
    """
    br, clock = slot_bridge(tmp_path, point_min=1)
    br._points_loaded = True
    br.points = 100
    for _ in range(3):
        br.spin_slot()
    br.spin_roulette()
    assert br.slot_sp == 3 and br.roul_spin == 1

    again, _ = slot_bridge(tmp_path, point_min=1)      # тот же файл состояния
    again.load_points()
    assert again.slot_sp == 3, "счётчик спинов автомата обнулился при перезапуске"
    assert again.roul_spin == 1, "счётчик запусков рулетки обнулился при перезапуске"

    again.points = 100
    again.spin_slot()
    assert again.slot_sp == 4, "после перезапуска номер обязан идти дальше, а не с нуля"


def test_slot_eta_shrinks_with_parallel_sessions(tmp_path):
    """eta — минуты РЕАЛЬНОГО времени до балла: вдвое больше сессий → вдвое меньше ждать.

    Надпись на экране берётся отсюда. Если eta не делить на число работающих, она
    покажет двадцать минут и при одной сессии, и при пяти — а балл придёт за четыре.
    """
    br, clock = slot_bridge(tmp_path, point_min=20)
    br._points_loaded = True
    assert br.build_slot()["eta"] == -1, "никто не работает — счётчик стоит"

    br.handle_event({"event": "start", "session_id": "a", "cwd": "/w/a"})
    br.handle_event({"event": "working", "session_id": "a"})
    assert br.build_slot()["eta"] == 20

    for i in range(3):
        br.handle_event({"event": "start", "session_id": f"b{i}", "cwd": f"/w/b{i}"})
        br.handle_event({"event": "working", "session_id": f"b{i}"})
    assert br.build_slot()["eta"] == 5, "четыре сессии — балл вчетверо быстрее"

    br._work_sec = 20 * 60 - 1                        # балл вот-вот
    assert br.build_slot()["eta"] == 1, "остаток меньше минуты округляется вверх, не в ноль"


def test_points_count_only_working_sessions(tmp_path):
    """Простаивающие сессии в счёт не идут, сколько бы их ни было."""
    br, clock = slot_bridge(tmp_path, point_min=1)
    for i in range(4):
        br.handle_event({"event": "start", "session_id": f"s{i}", "cwd": f"/w/p{i}"})
        br.handle_event({"event": "idle", "session_id": f"s{i}"})
    br.handle_event({"event": "start", "session_id": "live", "cwd": "/w/live"})
    br.handle_event({"event": "working", "session_id": "live"})
    br._work_mark = clock()
    clock.advance(60)
    br.accrue_points()
    assert br.points == 1, "считаться должна только работающая сессия"


# --- журнал обедов: круг по всем местам ---------------------------------------
# Механика долгая (недели), поэтому проверяется на подменённых сутках: у моста
# берётся дата из _wall, её и двигаем.

def set_day(br, day):
    """Сдвигает часы моста на сутки вперёд от базовой даты тестов."""
    br._wall = lambda: 1_700_000_000.0 + day * 86400


def test_roulette_walks_every_place_before_repeating(tmp_path):
    br = roulette_bridge(tmp_path, names=["Наполи", "Сказка", "Ростикс"])
    seen = []
    for day in range(3):
        set_day(br, day)
        assert br.spin_roulette() is True
        seen.append(br.places[br.roul_win])
    assert sorted(seen) == sorted(br.places), "круг обязан обойти все места без повторов"
    set_day(br, 3)
    assert br.spin_roulette() is True
    assert br.visit_log == [], "круг закрыт — журнал начинается заново"


def test_reroll_same_day_replaces_choice_and_burns_one_place(tmp_path):
    br = roulette_bridge(tmp_path, names=[f"Место {i}" for i in range(5)])
    set_day(br, 0)
    br.spin_roulette()
    first = br.places[br.roul_win]
    br.spin_roulette()
    second = br.places[br.roul_win]
    assert second != first, "перекрутка не должна возвращать то же самое"
    assert br.visit_log == [], "журнал пополняется только со сменой дня"
    assert br.visited_names() == {second}, "за обед сгорает одно место, а не три"
    set_day(br, 1)
    br.spin_roulette()
    assert br.visit_log == [second], "вчерашний выбор ушёл в журнал, позавчерашний — нет"


def test_journal_keyed_by_name_survives_places_edit(tmp_path):
    br = roulette_bridge(tmp_path, names=["Наполи", "Сказка", "Ростикс"])
    set_day(br, 0)
    br.spin_roulette()
    picked = br.places[br.roul_win]
    # человек дописал место в НАЧАЛО файла — все индексы уехали на единицу
    br._places_mtime = None
    write_places(tmp_path, ["Пельменная", "Наполи", "Сказка", "Ростикс"])
    br.refresh_places()
    assert picked in br.visited_names()
    assert picked not in [br.places[i] for i in br.roul_alive()], \
        "журнал по индексам после правки списка вычеркнул бы не то место"


def test_cull_champion_enters_journal_and_stays_out_next_round(tmp_path):
    br = roulette_bridge(tmp_path, names=[f"Место {i}" for i in range(4)])
    br.set_roul_mode(1)
    set_day(br, 0)
    while br.roul_champ < 0:
        assert br.cull_round() is True
    champ = br.places[br.roul_champ]
    assert champ in br.visited_names()
    br.reset_round()
    assert champ not in [br.places[i] for i in br.roul_alive()], \
        "победитель прошлой партии уже посещён — в новую он не выходит"


def test_cull_declares_last_unvisited_without_a_round(tmp_path):
    br = roulette_bridge(tmp_path, names=["Наполи", "Сказка", "Ростикс"])
    br.set_roul_mode(1)
    br.visit_log = ["НАПОЛИ", "СКАЗКА"]
    assert br.cull_round() is True
    assert br.places[br.roul_champ] == "РОСТИКС"
    assert br.roul_seq == [], "отсеивать некого: плата просто показывает чемпиона"
    assert br.cull_round() is False, "круг сыгран, дальше только сброс"


def test_cull_closes_circle_when_everything_visited(tmp_path):
    br = roulette_bridge(tmp_path, names=[f"Место {i}" for i in range(6)])
    br.set_roul_mode(1)
    br.visit_log = list(br.places)
    assert br.cull_round() is True
    assert br.visit_log == [], "все места пройдены — круг начинается заново"
    assert len(br.roul_alive()) == 5, "первая раскрутка режет поле до пяти финалистов"


def test_snapshot_carries_mask_and_denominator_in_both_modes(tmp_path):
    br = roulette_bridge(tmp_path, names=[f"Место {i}" for i in range(6)])
    set_day(br, 0)
    br.spin_roulette()
    set_day(br, 1)
    br.spin_roulette()
    roul = br.build_roulette()
    mask = int(roul["out"], 16)
    assert roul["k"] == 6, "в рулетке знаменатель — весь список"
    assert mask, "посещённое обязано вычёркиваться и в рулетке"
    assert not mask >> br.roul_win & 1, "сегодняшний победитель на барабане не гаснет"
    assert bin(mask).count("1") == 1, "вычеркнут ровно вчерашний"
    br.set_roul_mode(1)
    br.cull_round()
    roul = br.build_roulette()
    assert roul["k"] == len(br.roul_alive()) + len(roul["seq"]), \
        "в выбывании знаменатель — сколько мест вышло на партию"


def test_lunch_reset_and_undo(tmp_path):
    br = roulette_bridge(tmp_path, names=["Наполи", "Сказка", "Ростикс"])
    set_day(br, 0)
    br.spin_roulette()
    picked = br.places[br.roul_win]
    sp = br.roul_spin
    assert br.undo_visit() == picked, "передумали — место возвращается в круг"
    assert br.visited_names() == set()
    assert br.roul_spin > sp, "номер ответа обязан вырасти: плата увидит новую маску"
    set_day(br, 1)
    br.spin_roulette()
    set_day(br, 2)
    br.spin_roulette()
    assert br.reset_visits() == 2
    assert br.visited_names() == set() and br.visit_log == []
    assert br.undo_visit() is None, "отменять больше нечего"


def test_journal_survives_restart_through_points_file(tmp_path):
    br = roulette_bridge(tmp_path, names=["Наполи", "Сказка", "Ростикс"])
    set_day(br, 0)
    br.spin_roulette()
    picked = br.places[br.roul_win]
    fresh = roulette_bridge(tmp_path, names=["Наполи", "Сказка", "Ростикс"])
    fresh.load_points()
    assert fresh.visit_pending == picked and fresh.visit_day == br.visit_day
    set_day(fresh, 1)
    fresh.spin_roulette()
    assert fresh.visit_log == [picked], "журнал обязан пережить перезапуск моста"


def test_manual_lunch_actions_do_not_wipe_points(tmp_path):
    """Журнал и баллы лежат в ОДНОМ файле состояния. Ручные действия пишут его, и
    если написать раньше, чем прочитать, счёт затрётся нулями — ровно это и вышло на
    живом мосту при первом же `octoctl lunch reset` после рестарта."""
    for action in (lambda br: br.reset_visits(), lambda br: br.undo_visit()):
        br = roulette_bridge(tmp_path, names=["Наполи", "Сказка"])
        br.points = 133
        br.pts_earned = 132
        br.save_points()
        cold = roulette_bridge(tmp_path, names=["Наполи", "Сказка"])
        assert cold._points_loaded is False, "тест проверяет именно нечитанное состояние"
        action(cold)
        again = roulette_bridge(tmp_path, names=["Наполи", "Сказка"])
        again.load_points()
        assert again.points == 133 and again.pts_earned == 132, \
            "ручное действие с журналом обнулило баллы"


# --- мета-оркестрация: роли и свита -------------------------------------------
# Агенты MetaJetCore — это обычные сессии Claude Code, поэтому мост видит их хуками
# как все остальные. Вся разница в двух вещах: знать роль и знать, чья это команда.

def test_role_from_registry_label_and_from_name():
    assert b.role_of("implementer", None) == b.ROLE_IMPL
    assert b.role_of("REVIEWER", None) == b.ROLE_REV
    # у оркестратора метки в реестре НЕТ (/orchestrate — скилл, а не --agent),
    # опознаётся только по имени, которое даёт плагин
    assert b.role_of(None, "mjc-orc") == b.ROLE_ORC
    assert b.role_of(None, "mjc-rev-sec") == b.ROLE_REV
    assert b.role_of(None, "mjc-impl-be") == b.ROLE_IMPL
    # префикс проекта ролью не считается, иначе проект «rev-tools» стал бы ревьювером
    assert b.role_of(None, "rev-tools") == b.ROLE_NONE
    assert b.role_of(None, "octodash") == b.ROLE_NONE


def test_role_label_with_plugin_prefix_and_planner():
    # в реестр Claude Code попадает имя файла агента — с префиксом плагина
    assert b.role_of("mjc-implementer", None) == b.ROLE_IMPL
    assert b.role_of("mjc-planner", "modu-plan") == b.ROLE_PLAN
    assert b.role_of("planner", None) == b.ROLE_PLAN
    assert b.role_of(None, "modu-plan-p1-2") == b.ROLE_PLAN
    assert b.role_of(None, "modu-rev-review-codex-2") == b.ROLE_REV
    assert b.role_of("mjc-whatever", None) == b.ROLE_NONE


def test_crew_field_groups_by_role_in_pipeline_order(bridge):
    br = bridge
    br.handle_event({"event": "waiting", "session_id": "orc", "cwd": "/w/mjc",
                     "sess_name": "mjc-orc"})
    crew = (("r1", "mjc-rev-tests", "reviewer", "working"),
            ("r2", "mjc-rev-sec", "reviewer", "error"),
            ("r3", "mjc-rev-a11y", "reviewer", "waiting"),
            ("i1", "mjc-impl-p1", "implementer", "idle"),
            ("i2", "mjc-impl-p2", "implementer", "working"),
            ("p1", "mjc-plan", "planner", "idle"))
    for sid, name, agent, ev in crew:
        br.handle_event({"event": ev, "session_id": sid, "cwd": "/w/mjc",
                         "sess_name": name, "agent": agent})
    card = br.build_snapshot()["sessions"][0]
    # план → код → проверка; у ревьюверов упавший важнее ждущего
    assert card["ag"] == "pc12ic20vc33"


def test_team_collapses_into_one_card(bridge):
    br = bridge
    br.handle_event({"event": "waiting", "session_id": "orc", "cwd": "/w/mjc",
                     "sess_name": "mjc-orc"})
    for sid, name, agent, ev in (("a1", "mjc-impl-be", "implementer", "working"),
                                 ("a2", "mjc-rsrch", "researcher", "working"),
                                 ("a3", "mjc-rev-sec", "reviewer", "waiting")):
        br.handle_event({"event": ev, "session_id": sid, "cwd": "/w/mjc",
                         "sess_name": name, "agent": agent})
    cards = br.build_snapshot()["sessions"]
    assert len(cards) == 1, "агенты обязаны свернуться в карточку оркестратора"
    card = cards[0]
    assert card["r"] == b.ROLE_ORC
    assert card["ag"] == "ic10rc10vc11", "свита: роль + харнес + сколько их + худшее состояние"
    # имя вставшего агента ВМЕСТО имени оркестратора — иначе непонятно, куда идти
    assert card["name"].startswith("mjc-rev-sec") and card["name"].endswith("?")


def test_team_without_orchestrator_stays_separate_cards(bridge):
    br = bridge
    for sid, name, agent in (("a1", "mjc-impl-be", "implementer"),
                             ("a2", "mjc-rsrch", "researcher")):
        br.handle_event({"event": "working", "session_id": sid, "cwd": "/w/mjc",
                         "sess_name": name, "agent": agent})
    cards = br.build_snapshot()["sessions"]
    assert len(cards) == 2, "прятать агентов некуда: оркестратора на экране нет"
    assert all("ag" not in c for c in cards)


def test_team_priority_follows_worst_agent(clock, liveness, sink):
    """Оркестратор сам почти всегда в WAITING (он ждёт агентов), а WAITING в отборе
    третий. Без учёта команды карточка с УПАВШИМ агентом стоит наравне с любой другой
    ждущей и уезжает ниже той, что просто свежее.

    Проверяем именно ОТБОР, а не раскладку: внутри страницы карточки всё равно
    сортируются по времени старта, поэтому порядок на странице тут ничего не докажет.
    Слот один — кто в него попал, тот и выиграл отбор."""
    br = make_bridge(b.Config(max_sessions=1), clock, liveness, sink)
    br.handle_event({"event": "waiting", "session_id": "orc", "cwd": "/w/mjc",
                     "sess_name": "mjc-orc"})
    br.handle_event({"event": "error", "session_id": "a1", "cwd": "/w/mjc",
                     "sess_name": "mjc-impl-be", "agent": "implementer"})
    clock.advance(60)                     # чужая ждущая сессия СВЕЖЕЕ оркестратора
    br.handle_event({"event": "waiting", "session_id": "other", "cwd": "/w/other"})
    shown = [c["name"] for c in br.build_snapshot()["sessions"]]
    assert shown == ["mjc-impl-be !"],         f"в единственный слот попала не команда с упавшим агентом, а {shown}"


def test_crew_field_is_capped_for_firmware_buffer(bridge):
    br = bridge
    br.handle_event({"event": "waiting", "session_id": "orc", "cwd": "/w/mjc",
                     "sess_name": "mjc-orc"})
    for i in range(14):
        br.handle_event({"event": "working", "session_id": f"a{i}", "cwd": "/w/mjc",
                         "sess_name": f"mjc-rev-{i}", "agent": "reviewer"})
    ag = br.build_snapshot()["sessions"][0]["ag"]
    assert ag == "vc90", "длина свиты не зависит от размера команды: счётчик режется до цифры"


def test_alarm_name_counts_the_rest(bridge):
    br = bridge
    br.handle_event({"event": "waiting", "session_id": "orc", "cwd": "/w/mjc",
                     "sess_name": "mjc-orc"})
    for sid, name in (("a1", "mjc-rev-sec"), ("a2", "mjc-rev-arch")):
        br.handle_event({"event": "waiting", "session_id": sid, "cwd": "/w/mjc",
                         "sess_name": name, "agent": "reviewer"})
    name = br.build_snapshot()["sessions"][0]["name"]
    assert "+1" in name and name.endswith("?"), "встали двое — счётчик обязан это сказать"


def test_parent_env_beats_prefix_guess(bridge):
    """`MJC_PARENT` — точная связь, и она сильнее эвристики по префиксу.

    Две команды с одним префиксом в одном каталоге эвристика склеивает в одну: имена
    `mjc-orc` и `mjc-orc-2` дают одинаковый ключ `mjc`. Плагин же знает родителя точно —
    он его сам и передал в spawn_agent."""
    br = bridge
    for sid, name in (("o1", "mjc-orc"), ("o2", "mjc-orc-2")):
        br.handle_event({"event": "waiting", "session_id": sid, "cwd": "/w/mjc",
                         "sess_name": name})
    br.handle_event({"event": "working", "session_id": "a1", "cwd": "/w/mjc",
                     "sess_name": "mjc-impl-be", "agent": "implementer",
                     "parent": "mjc-orc-2"})
    teams = br.teams(list(br.sessions.values()))
    assert [a.reg_name for a in teams["o2"]] == ["mjc-impl-be"], "агент ушёл не к тому оркестратору"
    assert teams["o1"] == [], "первой команде агент не принадлежит"


def test_agent_with_unknown_parent_is_not_adopted(bridge):
    """Родитель назван, но его на экране нет — агент НЕ прилипает к чужой команде.

    Иначе агент из соседнего окна IDE (тот же проект, тот же префикс) свернулся бы в
    чужую карточку и пропал с глаз."""
    br = bridge
    br.handle_event({"event": "waiting", "session_id": "orc", "cwd": "/w/mjc",
                     "sess_name": "mjc-orc"})
    br.handle_event({"event": "working", "session_id": "a1", "cwd": "/w/mjc",
                     "sess_name": "mjc-impl-be", "agent": "implementer",
                     "parent": "mjc-orc-где-то-ещё"})
    teams = br.teams(list(br.sessions.values()))
    assert teams["orc"] == []
    names = [c["name"] for c in br.build_snapshot()["sessions"]]
    assert "mjc-impl-be" in names, "агент чужой команды обязан остаться своей карточкой"


def test_prefix_guess_still_works_without_parent(bridge):
    """Агент без `MJC_PARENT` (запущен руками, старая сборка плагина) собирается
    эвристикой — иначе обновление плагина стало бы обязательным."""
    br = bridge
    br.handle_event({"event": "waiting", "session_id": "orc", "cwd": "/w/mjc",
                     "sess_name": "mjc-orc"})
    br.handle_event({"event": "working", "session_id": "a1", "cwd": "/w/mjc",
                     "sess_name": "mjc-rsrch", "agent": "researcher"})
    teams = br.teams(list(br.sessions.values()))
    assert [a.reg_name for a in teams["orc"]] == ["mjc-rsrch"]


def test_plain_session_becomes_orchestrator_when_its_agent_appears(bridge):
    """`/orchestrate` — это скилл: он не меняет ни имени сессии, ни окружения, ни
    реестра. Метки «я оркестратор» у такой сессии нет и взяться ей неоткуда.

    Зато её узнаёт первый же собственный агент: он привозит `MJC_PARENT` с её именем.
    Показание агента сильнее эвристики по имени — и карточка становится командной ровно
    тогда, когда команда появляется, а не когда человек нажал скилл."""
    br = bridge
    br.handle_event({"event": "working", "session_id": "s1", "cwd": "/w/proj",
                     "sess_name": "какая-то-сессия"})
    card = br.build_snapshot()["sessions"][0]
    assert "r" not in card and "ag" not in card, "команды ещё нет — и показывать нечего"

    br.handle_event({"event": "working", "session_id": "a1", "cwd": "/w/proj",
                     "sess_name": "mjc-impl-be", "agent": "implementer",
                     "parent": "какая-то-сессия"})
    cards = br.build_snapshot()["sessions"]
    assert len(cards) == 1, "агент обязан свернуться в карточку своего оркестратора"
    assert cards[0]["r"] == b.ROLE_ORC and cards[0]["ag"] == "ic10"


def test_agent_named_as_parent_does_not_become_orchestrator(bridge):
    """Имя, названное родителем, оркестратором делает НЕ всегда: у самого носителя не
    должно быть агентской роли.

    Имена сессий глобальны на машину и переиспользуются: оркестратор умер, имя занял
    новый имплементер — и протухший `MJC_PARENT` указывает уже на него. Без проверки
    имплементер стал бы командной карточкой и проглотил бы чужого агента."""
    br = bridge
    br.handle_event({"event": "working", "session_id": "a1", "cwd": "/w/mjc",
                     "sess_name": "mjc-impl-be", "agent": "implementer"})
    br.handle_event({"event": "working", "session_id": "a2", "cwd": "/w/mjc",
                     "sess_name": "mjc-rev-sec", "agent": "reviewer",
                     "parent": "mjc-impl-be"})
    teams = br.teams(list(br.sessions.values()))
    assert teams == {}, "имплементер не может быть чьим-то оркестратором"
    names = sorted(c["name"] for c in br.build_snapshot()["sessions"])
    assert names == ["mjc-impl-be", "mjc-rev-sec"], "обе сессии остаются своими карточками"


def test_parent_sid_beats_name(bridge):
    """Тёзки-оркестраторы: агент уходит к тому, чей `sessionId` ему назвали.

    Имя ключом быть не может — его задаёт человек, и ничто не мешает двум разным
    оркестраторам называться одинаково (на живом стенде видели три записи реестра
    «слитие мастера»). `sessionId` уникален, и мост знает его без всякого поиска:
    это ключ его же словаря сессий."""
    br = bridge
    for sid in ("o1", "o2"):
        br.handle_event({"event": "waiting", "session_id": sid, "cwd": "/w/mjc",
                         "sess_name": "слитие мастера"})
    br.handle_event({"event": "working", "session_id": "a1", "cwd": "/w/mjc",
                     "sess_name": "mjc-impl-be", "agent": "implementer",
                     "parent": "слитие мастера", "parent_sid": "o2"})
    teams = br.teams(list(br.sessions.values()))
    assert [a.reg_name for a in teams["o2"]] == ["mjc-impl-be"], "агент ушёл не к тому тёзке"
    assert teams["o1"] == [], "первому тёзке агент не принадлежит"


def test_parent_sid_survives_rename(bridge):
    """`/rename` посреди работы не должен разгонять команду.

    По имени связь рвётся мгновенно: реестр отдаёт уже новое имя, а у агента в
    окружении навсегда осталось старое. `sessionId` переименование не трогает."""
    br = bridge
    br.handle_event({"event": "waiting", "session_id": "orc", "cwd": "/w/mjc",
                     "sess_name": "mjc-orc"})
    br.handle_event({"event": "working", "session_id": "a1", "cwd": "/w/mjc",
                     "sess_name": "mjc-impl-be", "agent": "implementer",
                     "parent": "mjc-orc", "parent_sid": "orc"})
    br.sessions["orc"].reg_name = "слитие мастера"      # человек переименовал сессию
    teams = br.teams(list(br.sessions.values()))
    assert [a.reg_name for a in teams["orc"]] == ["mjc-impl-be"], \
        "переименование оркестратора не должно ронять свиту"


def test_parent_sid_pointing_nowhere_is_not_adopted(bridge):
    """Родитель назван точно, но его на экране нет — агент остаётся своей карточкой.

    Скатываться к эвристике по префиксу тут нельзя: агент из соседнего окна IDE (тот
    же проект, тот же префикс) свернулся бы в чужую команду и пропал бы с глаз."""
    br = bridge
    br.handle_event({"event": "waiting", "session_id": "orc", "cwd": "/w/mjc",
                     "sess_name": "mjc-orc"})
    br.handle_event({"event": "working", "session_id": "a1", "cwd": "/w/mjc",
                     "sess_name": "mjc-impl-be", "agent": "implementer",
                     "parent_sid": "оркестратор-в-другом-окне"})
    teams = br.teams(list(br.sessions.values()))
    assert teams["orc"] == [], "чужого агента команда не усыновляет"
    names = sorted(c["name"] for c in br.build_snapshot()["sessions"])
    assert names == ["mjc-impl-be", "mjc-orc"], "агент обязан остаться своей карточкой"


def test_session_referenced_by_sid_becomes_orchestrator(bridge):
    """`/orchestrate` — это скилл: ни имени, ни окружения, ни реестра он не меняет,
    метки «я оркестратор» у такой сессии нет и взяться ей неоткуда.

    Зато её узнаёт первый же собственный агент — он привозит её `sessionId`. Карточка
    становится командной ровно тогда, когда появляется команда."""
    br = bridge
    br.handle_event({"event": "working", "session_id": "s1", "cwd": "/w/proj",
                     "sess_name": "какая-то-сессия"})
    card = br.build_snapshot()["sessions"][0]
    assert "r" not in card and "ag" not in card, "команды ещё нет — и показывать нечего"

    br.handle_event({"event": "working", "session_id": "a1", "cwd": "/w/proj",
                     "sess_name": "mjc-impl-be", "agent": "implementer",
                     "parent_sid": "s1"})
    cards = br.build_snapshot()["sessions"]
    assert len(cards) == 1, "агент обязан свернуться в карточку своего оркестратора"
    assert cards[0]["r"] == b.ROLE_ORC and cards[0]["ag"] == "ic10"


def test_name_path_still_works_without_sid(bridge):
    """Агент от плагина ПРОШЛОЙ версии `parent_sid` не привозит — собираемся по имени.

    Правка аддитивная: обновлять плагин и мост можно в любом порядке, а уже
    запущенные агенты новую переменную не получат никогда."""
    br = bridge
    for sid, name in (("o1", "mjc-orc"), ("o2", "mjc-orc-2")):
        br.handle_event({"event": "waiting", "session_id": sid, "cwd": "/w/mjc",
                         "sess_name": name})
    br.handle_event({"event": "working", "session_id": "a1", "cwd": "/w/mjc",
                     "sess_name": "mjc-impl-be", "agent": "implementer",
                     "parent": "mjc-orc-2"})
    teams = br.teams(list(br.sessions.values()))
    assert [a.reg_name for a in teams["o2"]] == ["mjc-impl-be"]
    assert teams["o1"] == []


def test_two_teams_with_the_same_orchestrator_name(bridge):
    """Ради чего всё и затевалось: две команды с ОДНОИМЁННЫМИ оркестраторами.

    По имени такие команды склеиваются в одну (и вторая карточка вовсе исчезает с
    экрана), по `sessionId` — расходятся."""
    br = bridge
    for sid in ("o1", "o2"):
        br.handle_event({"event": "waiting", "session_id": sid, "cwd": "/w/mjc",
                         "sess_name": "слитие мастера"})
    for sid, name, orc in (("a1", "mjc-impl-be", "o1"), ("a2", "mjc-rev-sec", "o1"),
                           ("a3", "mjc-impl-ui", "o2")):
        role = "reviewer" if "rev" in name else "implementer"
        br.handle_event({"event": "working", "session_id": sid, "cwd": "/w/mjc",
                         "sess_name": name, "agent": role,
                         "parent": "слитие мастера", "parent_sid": orc})
    teams = br.teams(list(br.sessions.values()))
    assert sorted(a.reg_name for a in teams["o1"]) == ["mjc-impl-be", "mjc-rev-sec"]
    assert [a.reg_name for a in teams["o2"]] == ["mjc-impl-ui"]
    cards = br.build_snapshot()["sessions"]
    assert len(cards) == 2, "две команды — две карточки, а не одна на всех"


def test_agent_referenced_by_sid_stays_its_own_card(bridge):
    """На агента сослались как на родителя — своей свиты он всё равно не собирает.

    Свернуть карточку в карточку прошивка не умеет: агент, который одновременно и
    чья-то свита, и чей-то оркестратор, пропал бы с экрана целиком вместе с
    подчинённым. Ссылка делает его командной карточкой, но сам он в чужую свиту
    больше не уезжает."""
    br = bridge
    br.handle_event({"event": "waiting", "session_id": "orc", "cwd": "/w/mjc",
                     "sess_name": "mjc-orc"})
    br.handle_event({"event": "working", "session_id": "a1", "cwd": "/w/mjc",
                     "sess_name": "mjc-impl-be", "agent": "implementer",
                     "parent_sid": "orc"})
    br.handle_event({"event": "working", "session_id": "a2", "cwd": "/w/mjc",
                     "sess_name": "mjc-rev-sec", "agent": "reviewer",
                     "parent_sid": "a1"})
    teams = br.teams(list(br.sessions.values()))
    assert teams["orc"] == [], "имплементер стал карточкой — в свиту он не идёт"
    assert [a.reg_name for a in teams["a1"]] == ["mjc-rev-sec"]


# --- агенты не-Claude (Codex, b24) ---------------------------------------------
# Хуков и записи в реестре Claude Code у них нет; мост находит их по окружению
# процесса, а статус считает по ленте событий харнеса.

def _lines(*events):
    return [json.dumps(e) for e in events]


def test_codex_feed_turns():
    st = b.new_feed_state()
    b.parse_feed("codex", _lines({"type": "event_msg", "payload": {"type": "task_started"}}), st)
    assert b.feed_status(st) == "busy"
    b.parse_feed("codex", _lines({"type": "response_item", "payload": {"type": "message"}},
                                 {"type": "event_msg", "payload": {"type": "task_complete"}}), st)
    assert b.feed_status(st) == "idle"
    b.parse_feed("codex", _lines({"type": "event_msg", "payload": {"type": "task_started"}},
                                 {"type": "event_msg", "payload": {"type": "turn_aborted"}}), st)
    assert b.feed_status(st) == "idle"


def test_b24_feed_turn_ends_only_without_tool_use_and_waits_on_permission():
    st = b.new_feed_state()
    start = {"type": "stream_event", "event": {"type": "message_start"}}
    stop = {"type": "stream_event", "event": {"type": "message_stop"}}
    b.parse_feed("b24", ["не json", "[]"] + _lines(
        {"type": "system", "subtype": "session_start"},
        {"type": "user", "message": {"content": [{"type": "text", "text": "сделай"}]}},
        start,
        {"type": "assistant", "message": {"content": [{"type": "tool_use"}]}},
        stop), st)
    assert b.feed_status(st) == "busy", "message_stop с tool_use ход не заканчивает"
    b.parse_feed("b24", _lines({"type": "control_request", "request_id": "q1",
                                "request": {"tool_name": "write_file"}}), st)
    assert b.feed_status(st) == "waiting", "вопрос о правах — агент ждёт человека"
    b.parse_feed("b24", _lines({"type": "control_response", "response": {"request_id": "q1"}},
                               {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
                               start,
                               {"type": "assistant", "message": {"content": [{"type": "text"}]}},
                               stop), st)
    assert b.feed_status(st) == "idle"


def test_b24_permission_without_response_clears_once_the_turn_moves_on():
    # разрешили в самом TUI — control_response в ленту не попал, а ход пошёл дальше
    start = {"type": "stream_event", "event": {"type": "message_start"}}
    stop = {"type": "stream_event", "event": {"type": "message_stop"}}
    ask = {"type": "control_request", "request_id": "q1",
           "request": {"subtype": "can_use_tool", "tool_use_id": "t1"}}
    st = b.parse_feed("b24", _lines(start, {"type": "assistant", "message": {"content": [{"type": "tool_use"}]}},
                                    stop, ask), b.new_feed_state())
    assert b.feed_status(st) == "waiting"
    b.parse_feed("b24", _lines({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "other"}]}}), st)
    assert b.feed_status(st) == "waiting", "чужой результат вопрос не снимает"
    b.parse_feed("b24", _lines({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1"}]}}), st)
    assert b.feed_status(st) == "busy"
    st = b.parse_feed("b24", _lines(ask, start, {"type": "assistant", "message": {"content": [
        {"type": "text"}]}}, stop), b.new_feed_state())
    assert b.feed_status(st) == "idle", "новое сообщение модели — вопрос уже отвечен"


def test_feed_tail_reads_only_complete_lines_and_increments(tmp_path):
    path = tmp_path / "rollout-x.jsonl"
    started = json.dumps({"type": "event_msg", "payload": {"type": "task_started"}})
    done = json.dumps({"type": "event_msg", "payload": {"type": "task_complete"}})
    path.write_text(started + "\n" + done[:10])
    tail = b.FeedTail()
    status, mtime = tail.status("codex", str(path))
    assert status == "busy" and mtime > 0
    path.write_text(started + "\n" + done + "\n")
    assert tail.status("codex", str(path))[0] == "idle", "дописанная строка дочитана"
    path.write_text(started + "\n")            # файл пересоздан короче — читаем заново
    assert tail.status("codex", str(path))[0] == "busy"
    assert tail.status("codex", str(tmp_path / "нет.jsonl")) == ("idle", 0.0)
    tail.forget_except(set())
    assert tail._files == {}


def _codex_proc(tmp_path, *, pid=41544, name="codex", events=("task_started",)):
    sid = "01a1ca09-21a5-7753-ab94-b149e75e3ef0"
    feed = tmp_path / f"rollout-2026-11-11T11-55-58-{sid}.jsonl"
    feed.write_text("".join(json.dumps({"type": "event_msg", "payload": {"type": e}}) + "\n"
                            for e in events))
    env = {"MJC_AGENT_NAME": "modu-rev-sec-codex", "MJC_ROLE": "reviewer",
           "MJC_PARENT": "оркестратор", "MJC_PARENT_SESSION": "orc", "MJC_CODEX_TRUST": "x"}
    return {"pid": pid, "name": name, "env": env, "cwd": "/w/modules", "started_ms": 1000.0,
            "files": lambda: ["/tmp/.lock", str(feed)]}, sid


def test_foreign_entry_codex_and_its_helper_process(tmp_path):
    proc, sid = _codex_proc(tmp_path)
    tail = b.FeedTail()
    e = b.foreign_entry(proc, tail)
    assert (e["session_id"], e["name"], e["agent"], e["status"]) == (sid, "modu-rev-sec-codex",
                                                                     "reviewer", "busy")
    assert (e["harness"], e["parent_sid"], e["pid"]) == ("codex", "orc", 41544)
    helper = dict(proc, name="codex-code-mode-host")
    assert b.foreign_entry(helper, tail) is None, "дочерний процесс Codex — не второй агент"
    assert b.foreign_entry(dict(proc, env={"MJC_ROLE": "reviewer"}), tail) is None
    blind = dict(proc, files=lambda: [])
    assert b.foreign_entry(blind, tail)["session_id"] == "codex-41544"


def test_foreign_entry_b24(tmp_path):
    feed = tmp_path / "5f0e" / "events.jsonl"
    feed.parent.mkdir()
    feed.write_text(json.dumps({"type": "control_request", "request_id": "q"}) + "\n")
    proc = {"pid": 7, "name": "node", "cwd": "/w", "started_ms": None,
            "cmdline": ["/n/bin/node", "/u/.b24-cowork-code/app/b24/bin/b24-entry.js"],
            "env": {"MJC_AGENT_NAME": "modu-impl-p1", "MJC_ROLE": "implementer",
                    "MJC_B24_EVENTS": str(feed), "MJC_PARENT_SESSION": "orc"}}
    e = b.foreign_entry(proc, b.FeedTail())
    assert (e["session_id"], e["harness"], e["status"]) == ("5f0e", "b24", "waiting")
    # демон playwright-cli, запущенный агентом, несёт его окружение и переживает его
    daemon = {**proc, "pid": 9, "cmdline": ["/n/bin/node", "/p/playwright-core/lib/entry/cliDaemon.js"]}
    assert b.foreign_entry(daemon, b.FeedTail()) is None
    windows = {**proc, "cmdline": ["node.exe", r"C:\u\.b24-cowork-code\app\b24\bin\b24-entry.js"]}
    assert b.foreign_entry(windows, b.FeedTail())["harness"] == "b24"
    plain_node = {"pid": 8, "name": "node", "env": {"MJC_AGENT_NAME": "x", "MJC_ROLE": "planner"}}
    assert b.foreign_entry(plain_node, b.FeedTail()) is None


def test_scan_foreign_survives_lister_failure(tmp_path):
    def boom():
        raise RuntimeError("нет прав")
    assert b.scan_foreign_agents(b.FeedTail(), boom) == []
    proc, _ = _codex_proc(tmp_path)
    tail = b.FeedTail()
    assert len(b.scan_foreign_agents(tail, lambda: [proc, {"pid": 1, "name": "node", "env": {}}])) == 1
    assert list(tail._files)


def test_merge_registry_never_turns_missing_registry_into_partial_one():
    foreign = [{"session_id": "x"}]
    assert b.merge_registry(None, foreign) is None, "иначе сверка удалила бы все сессии Claude"
    assert b.merge_registry([{"session_id": "c"}], foreign) == [{"session_id": "c"}, *foreign]


def test_codex_agent_joins_its_team_through_reconcile(tmp_path, clock):
    proc, sid = _codex_proc(tmp_path)
    tail = b.FeedTail()
    orc = b._entry("orc", pid=None, cwd="/w/modules", name="оркестратор", status="idle",
                   status_ms=clock.wall() * 1000)
    proc["started_ms"] = clock.wall() * 1000
    br = make_bridge(b.Config(reconcile_grace_sec=0), clock, FakeLiveness({41544}),
                     CollectingSink(),
                     probe=lambda: b.merge_registry([orc], b.scan_foreign_agents(
                         tail, lambda: [proc])))
    assert br.reconcile()
    cards = br.build_snapshot()["sessions"]
    assert len(cards) == 1, "агент Codex обязан свернуться в карточку оркестратора"
    assert cards[0]["ag"] == "vx10", "ревьювер Codex — свой зверь"
    dbg = {s["id"]: s for s in br.build_debug()["sessions"]}
    assert dbg[sid]["harness"] == "codex" and dbg[sid]["parent_sid"] == "orc"
    # связь могла приехать позже первой сверки — дополняется на следующей
    br.sessions[sid].parent_sid = ""
    assert br.reconcile()
    assert br.sessions[sid].parent_sid == "orc"


def test_claude_agent_link_comes_from_process_env_after_restart(clock):
    """Спящий агент после рестарта моста хуков не шлёт — связь берётся из окружения."""
    envs = {23: {"MJC_PARENT_SESSION": "orc", "MJC_PARENT": "оркестратор",
                 "CLAUDE_CODE_AGENT": "implementer"}}
    entries = [b._entry("orc", pid=None, cwd="/w", name="оркестратор", status="idle",
                        status_ms=clock.wall() * 1000),
               b._entry("fe", pid=23, cwd="/w", name="modu-impl-fe", status="idle",
                        status_ms=clock.wall() * 1000, agent="mjc-implementer"),
               b._entry("solo", pid=24, cwd="/w", name="просто сессия", status="idle",
                        status_ms=clock.wall() * 1000)]
    asked = []
    def env_of(pid):
        asked.append(pid)
        return envs.get(pid)
    linked = b.link_claude_agents(entries, env_of)
    assert asked == [23], "окружение читается только у агентов, а не у всех сессий"
    assert linked[1]["parent_sid"] == "orc"
    assert b.link_claude_agents(None, env_of) is None
    br = make_bridge(b.Config(reconcile_grace_sec=0), clock, FakeLiveness({23, 24}),
                     CollectingSink(), probe=lambda: entries)
    br.reconcile()
    cards = br.build_snapshot()["sessions"]
    assert [c.get("ag") for c in cards if c.get("ag")] == ["ic12"]


def _crew(br, members):
    br.handle_event({"event": "waiting", "session_id": "orc", "cwd": "/w/mjc",
                     "sess_name": "mjc-orc"})
    for i, (agent, harness, ev) in enumerate(members):
        sid = f"a{i}"
        br.handle_event({"event": ev, "session_id": sid, "cwd": "/w/mjc",
                         "sess_name": f"mjc-{i}", "agent": agent})
        br.sessions[sid].harness = harness
    return br.build_snapshot()["sessions"][0]["ag"]


def test_crew_splits_role_by_harness(bridge):
    ag = _crew(bridge, [("reviewer", "", "working"), ("reviewer", "codex", "waiting"),
                        ("reviewer", "b24", "error"), ("implementer", "", "working")])
    assert ag == "ic10vc10vx11vb13", "каждый харнес — свой зверь, порядок Claude/Codex/b24"


def test_crew_folds_harnesses_when_slots_run_out(bridge):
    members = [(r, h, "working") for r in ("planner", "implementer")
               for h in ("", "codex")] + [("reviewer", h, "working") for h in ("", "codex", "b24")]
    members[-1] = ("reviewer", "b24", "waiting")
    ag = _crew(bridge, members)
    # 7 групп > 6 мест: харнесы внутри роли сворачиваются, зверь — у самого тревожного
    assert ag == "pc20ic20vb31"
    assert len(ag) == len(b.AGENT_ROLES * 4) - 4


def test_crash_point_floor_keeps_the_tail_fair():
    assert b.crash_point(0.0, 150) == 150, "пол — нижняя граница"
    assert b.crash_point(0.5, 150) == 300, "выше пола та же кривая, только условная"
    assert b.crash_point(1.0, 150) == b.CRASH_CAP
    n = 20000
    xs = [b.crash_point((i + 0.5) / n, 150) for i in range(n)]
    assert abs(sum(x >= 300 for x in xs) / n - 0.5) < 0.01


def crash_round(br, bet, x):
    """Раунд со взрывом ровно на x."""
    br.crash_go(bet)
    br.crash_x = x
    br.crash_bust(br.crash_sp)


def test_crash_streak_of_low_busts_guarantees_next(tmp_path):
    br = crash_bridge(tmp_path, points=100000)
    br._rng = random.Random(0)
    for _ in range(b.CRASH_PITY_RUN):
        crash_round(br, 50, 110)
    br._rng.random = lambda: 0.0           # без защиты это взрыв на x1.00
    br.crash_go(50)
    assert br.crash_x == b.CRASH_PITY_X
    br.crash_cash(br.crash_sp, 140)
    assert br.crash_low == 0, "серия оборвалась, гарантия разовая"
    br.crash_go(50)
    assert br.crash_x == 100


def test_crash_streak_guarantee_not_for_bigger_bet(tmp_path):
    """Серию ставками по 1 баллу не выменять на гарантию под максимальную ставку."""
    br = crash_bridge(tmp_path, points=100000)
    crash_round(br, 50, 120)
    for _ in range(b.CRASH_PITY_RUN - 1):
        crash_round(br, 1, 120)
    br._rng.random = lambda: 0.0
    br.crash_go(2)
    assert br.crash_x == 100


def test_crash_high_bust_breaks_streak_and_streak_survives_restart(tmp_path):
    br = crash_bridge(tmp_path, points=100000)
    crash_round(br, 10, 110)
    crash_round(br, 10, 500)
    assert br.crash_low == 0
    crash_round(br, 10, 110)
    crash_round(br, 7, 149)
    br.save_points()
    again, _ = slot_bridge(tmp_path)
    again.load_points()
    assert (again.crash_low, again.crash_low_bet) == (2, 7)
