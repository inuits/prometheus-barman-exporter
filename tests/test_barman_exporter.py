import importlib
import sys
import types


class FakeBarmanCli:
    def __call__(self, *args, **kwargs):
        if '-v' in args:
            return '3.19.1\n'
        if 'diagnose' in args:
            return '{"global": {"config": {"barman_home": "/var/lib/barman"}, "system_info": {"barman_ver": "3.19.1"}}}'
        return '{"pgsql-test": {}}'


fake_sh = types.ModuleType('sh')
fake_sh.barman = FakeBarmanCli()
sys.modules.setdefault('sh', fake_sh)

exporter = importlib.import_module('barman_exporter.barman_exporter')


class DummyBarman(exporter.Barman):
    def __init__(self):
        self._diagnose = {
            "global": {
                "config": {"barman_home": "/var/lib/barman"},
                "system_info": {"barman_ver": "3.19.1"},
            }
        }

    def diagnose(self):
        return self._diagnose


def test_barman_version_and_home_are_read_from_diagnose():
    barman = DummyBarman()

    assert barman.version_value() == "3.19.1"
    assert barman.home_directory() == "/var/lib/barman"


def test_collect_adds_barman_home_filesystem_metrics(monkeypatch):
    class FakeStatvfs(types.SimpleNamespace):
        f_frsize = 4096
        f_blocks = 1000
        f_bavail = 200
        f_bfree = 300
        f_bsize = 4096
        f_files = 5000
        f_ffree = 4000

    collector = exporter.BarmanCollector(DummyBarman(), ["all"])

    monkeypatch.setattr(exporter.os, "statvfs", lambda path: FakeStatvfs())

    collector.collect_barman_home_filesystem_metrics("/var/lib/barman")

    family = collector.collectors["barman_home_filesystem_size_bytes"]
    assert family.samples
    assert family.samples[0].value == 1000 * 4096

    family = collector.collectors["barman_home_free_bytes"]
    assert family.samples[0].value == 300 * 4096

    family = collector.collectors["barman_home_avail_bytes"]
    assert family.samples[0].value == 200 * 4096

    family = collector.collectors["barman_home_files"]
    assert family.samples[0].value == 5000

    family = collector.collectors["barman_home_free"]
    assert family.samples[0].value == 4000


class FailingServerBarman(DummyBarman):
    """Barman where one server's status call blows up."""

    def servers(self):
        return ["good", "broken"]

    def server_status(self, server_name):
        if server_name == "broken":
            raise RuntimeError("ssh: not found")
        return {"first_backup": None, "last_backup": None}

    def server_check(self, server_name):
        return {"ssh": 1}

    def list_backup(self, server_name):
        return [], []


def test_one_failing_server_does_not_block_others(monkeypatch):
    monkeypatch.setattr(exporter.os, "statvfs",
                        lambda path: (_ for _ in ()).throw(OSError("nope")))
    collector = exporter.BarmanCollector(FailingServerBarman(), ["all"])

    families = {f.name: f for f in collector.collect()}

    updated = {s.labels["server"] for s in families["barman_metrics_update"].samples}
    assert updated == {"good"}
    assert collector.collect_errors == 1


def test_cache_loop_survives_exceptions(monkeypatch):
    calls = []

    class ExplodingCollector:
        def __init__(self, *a):
            pass

        def collect(self):
            calls.append(1)
            raise RuntimeError("boom")

    monkeypatch.setattr(exporter, "BarmanCollector", ExplodingCollector)
    monkeypatch.setattr(exporter.BarmanCollectorCache,
                        "start_collect_thread", lambda self: None)
    cache = exporter.BarmanCollectorCache(DummyBarman(), ["all"], 0)

    def stop_after_two(_):
        if len(calls) >= 2:
            raise SystemExit

    monkeypatch.setattr(exporter.time, "sleep", stop_after_two)
    try:
        cache.collect_loop()
    except SystemExit:
        pass

    assert len(calls) == 2
    metrics = {f.name: f for f in cache.collect()}
    assert metrics["barman_exporter_last_collect_success"].samples[0].value == 0
    assert metrics["barman_exporter_collect_errors"].samples[0].value == 2
