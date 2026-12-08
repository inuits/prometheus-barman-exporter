import importlib
import os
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

    def list_backups(self, server_name):
        return []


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


STATUS = {
    "active": "True", "backups_number": "1", "current_size": "223.2 GiB",
    "current_xlog": "0000003E00006D8000000075", "disabled": "False",
    "first_backup": "20261207T030023", "is_in_recovery": "in production",
    "last_backup": "20261207T030023", "minimum_redundancy": "satisfied (1/1)",
    "passive_node": "False", "pg_version": "17.5",
    "retention_policies": "enforced (mode: auto, retention: REDUNDANCY 1, WAL retention: MAIN)",
}

SHOW_BACKUP = {
    "backup_id": "20261207T030023", "backup_type": "full",
    "base_backup_information": {
        "begin_time_timestamp": "1796612424", "end_time_timestamp": "1796612940",
        "copy_time_seconds": 516.260557, "throughput_bytes": 91368179,
    },
    "status": "DONE",
    "wal_information": {"last_available": "0000003E00006D8000000074"},
}

LIST_BACKUP = [
    {"backup_id": "20261208T030000", "status": "WAITING_FOR_WALS",
     "size_bytes": 0, "wal_size_bytes": 0},
    {"backup_id": "20261207T030023", "status": "DONE",
     "size_bytes": 47169787295, "wal_size_bytes": 54822222},
    {"backup_id": "20261205T030000", "status": "FAILED"},
    {"backup_id": "20261201T030000", "status": "FAILED"},
]


class RealisticBarman(DummyBarman):
    def __init__(self, wals_directory):
        super().__init__()
        self._diagnose["servers"] = {
            "pg-test": {"config": {"wals_directory": wals_directory}}}

    def servers(self):
        return ["pg-test"]

    def server_status(self, server_name):
        return dict(STATUS)

    def server_check(self, server_name):
        return {"ssh": 1, "postgresql": 0}

    def list_backups(self, server_name):
        return [dict(b) for b in LIST_BACKUP]

    def show_backup(self, server_name, backup_id):
        return SHOW_BACKUP


def collect_realistic(tmp_path, monkeypatch):
    wal = tmp_path / "0000003E00006D80" / "0000003E00006D8000000074"
    wal.parent.mkdir()
    wal.write_bytes(b"")
    os.utime(wal, (1796700000, 1796700000))
    monkeypatch.setattr(exporter.os, "statvfs", lambda path: (_ for _ in ()).throw(OSError()))
    collector = exporter.BarmanCollector(RealisticBarman(str(tmp_path)), ["all"])
    families = {f.name: f for f in collector.collect()}
    assert collector.collect_errors == 0
    return families


def values(family):
    return {tuple(sorted(s.labels.items())): s.value for s in family.samples}


def test_backup_metrics_use_backup_id_label(tmp_path, monkeypatch):
    f = collect_realistic(tmp_path, monkeypatch)
    assert values(f["barman_backup_size"]) == {
        (("backup_id", "20261207T030023"), ("backup_type", "full"),
         ("server", "pg-test")): 47169787295}
    assert values(f["barman_last_backup_size_bytes"]) == {
        (("backup_type", "full"), ("server", "pg-test")): 47169787295}
    assert values(f["barman_last_backup_wal_size_bytes"]) == {
        (("backup_type", "full"), ("server", "pg-test")): 54822222}


def test_backups_by_status_and_last_failed(tmp_path, monkeypatch):
    f = collect_realistic(tmp_path, monkeypatch)
    by_status = {s.labels["status"]: s.value for s in f["barman_backups_by_status"].samples}
    assert by_status == {"DONE": 1, "FAILED": 2, "WAITING_FOR_WALS": 1}
    assert f["barman_last_failed_backup"].samples[0].value == \
        exporter.parse_backup_id("20261205T030000")


def test_check_ok_and_last_backup_details(tmp_path, monkeypatch):
    f = collect_realistic(tmp_path, monkeypatch)
    assert f["barman_check_ok"].samples[0].value == 0
    assert f["barman_last_backup_duration_seconds"].samples[0].value == 516
    assert f["barman_last_backup_throughput_bytes"].samples[0].value == 91368179
    assert f["barman_last_backup_copy_time"].samples[0].value == 516.260557


def test_wal_archive_freshness_and_lag(tmp_path, monkeypatch):
    f = collect_realistic(tmp_path, monkeypatch)
    assert f["barman_wal_last_archived_timestamp"].samples[0].value == 1796700000
    assert f["barman_wal_archive_lag_segments"].samples[0].value == 1


def test_wal_segment_number_crosses_log_boundary():
    _, a = exporter.wal_segment_number("000000010000000100000000")
    _, b = exporter.wal_segment_number("0000000100000000000000FF")
    assert a - b == 1


def test_file_mode_exits_non_zero_on_server_error(tmp_path, monkeypatch):
    monkeypatch.setattr(exporter, "Barman", lambda timeout: FailingServerBarman())
    monkeypatch.setattr(exporter.shutil, "chown", lambda *a, **k: None)
    monkeypatch.setattr(exporter.os, "statvfs", lambda path: (_ for _ in ()).throw(OSError()))
    args = types.SimpleNamespace(
        timeout=0, servers=["all"], file=str(tmp_path / "barman.prom"),
        user="x", group="x", mode="0644")
    try:
        exporter.write_metrics_to_file(args)
        raise AssertionError("expected SystemExit")
    except SystemExit as e:
        assert e.code == 1
    assert 'server="good"' in (tmp_path / "barman.prom").read_text()
