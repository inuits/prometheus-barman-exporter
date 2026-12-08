import os
import sys
import argparse
import time
import json
import shutil
import logging
import threading
import prometheus_client
from prometheus_client import core
from datetime import datetime

BARMAN_EXPORTER_VERSION = '1.1.0'
sys.tracebacklimit = 0

log = logging.getLogger('barman_exporter')

try:
    from sh import barman as barman_cli
except ImportError as e:
    raise ImportError('ERROR: Barman binary not found!') from e


class Barman:
    def __init__(self, timeout=None):
        self.timeout = timeout
        self.check_barman_version()

    def diagnose(self):
        return self.cli('diagnose')

    def home_directory(self, diagnose=None):
        try:
            if diagnose is None:
                diagnose = self.diagnose()
            return diagnose['global']['config']['barman_home']
        except Exception:
            return '/var/lib/barman'

    def version_value(self, diagnose=None):
        try:
            if diagnose is None:
                diagnose = self.diagnose()
            return diagnose['global']['system_info']['barman_ver']
        except Exception:
            return self.version()

    def check_barman_version(self):
        barman_version = tuple(int(v) for v in self.version().split('.'))
        if barman_version < (2, 9):
            raise ValueError("Barman version 2.9+ required")

    def cli(self, *args, **kwargs):
        if self.timeout:
            kwargs.setdefault('_timeout', self.timeout)
        output = barman_cli('-f', 'json', *args, **kwargs)
        output = json.loads(str(output))
        return output

    def version(self):
        kwargs = {'_err_to_out': True}
        if getattr(self, 'timeout', None):
            kwargs['_timeout'] = self.timeout
        version = str(barman_cli('-v', **kwargs)).split()
        return version[0]

    def servers(self):
        servers = self.cli('list-server')
        return list(servers.keys())

    def server_status(self, server_name):
        status = self.cli('status', server_name)
        status = {k: v['message'] for k, v in status[server_name].items()}
        return status

    def server_check(self, server_name):
        check = self.cli('check', server_name, _ok_code=[0, 1])
        check = {k: 1 if v['status'] == "OK" else 0 for k,
                 v in check[server_name].items()}
        return check

    def list_backups(self, server_name):
        """All backups of a server (any status), as returned by barman."""
        return self.cli('list-backup', server_name)[server_name]

    def list_backup(self, server_name):
        backups = self.list_backups(server_name)
        backups_done = [backup for backup in backups
                        if backup['status'] == 'DONE']
        backups_failed = [
            backup for backup in backups if backup['status'] == 'FAILED']
        return backups_done, backups_failed

    def show_backup(self, server_name, backup_id):
        backup = self.cli('show-backup', server_name, backup_id)
        return backup[server_name]


class BarmanServer:

    def __init__(self, barman, server_name):
        self.barman = barman
        self.name = server_name
        self.status = barman.server_status(server_name)
        self.checks = barman.server_check(server_name)
        self.backups = barman.list_backups(server_name)
        # barman lists backups newest first; sort explicitly to be safe
        # (backup ids are timestamps, so they sort chronologically).
        self.backups.sort(key=lambda b: b.get('backup_id', ''), reverse=True)
        self.backups_done = [b for b in self.backups if b['status'] == 'DONE']
        self.backups_failed = [b for b in self.backups if b['status'] == 'FAILED']

    def backup(self, backup_id):
        return self.barman.show_backup(self.name, backup_id)


def parse_backup_id(value):
    """Convert a barman backup id (YYYYMMDDTHHMMSS, local time) to epoch."""
    if not value or value == 'None':
        return None
    try:
        return int(datetime.strptime(value, "%Y%m%dT%H%M%S").timestamp())
    except ValueError:
        return None


def wal_segment_number(wal_name, segment_size=16 * 1024 * 1024):
    """Return (timeline, absolute segment number) of a WAL file name."""
    if not wal_name or len(wal_name) < 24:
        return None
    try:
        timeline = int(wal_name[0:8], 16)
        log_id = int(wal_name[8:16], 16)
        seg_id = int(wal_name[16:24], 16)
    except ValueError:
        return None
    segments_per_log = 0x100000000 // segment_size
    return timeline, log_id * segments_per_log + seg_id


class BarmanCollector:

    def __init__(self, barman, servers):
        self.barman = barman
        self.servers = servers
        self.collect_errors = 0
        self.collectors = dict(
            barman_version_info=core.GaugeMetricFamily(
                'barman_version_info', "Barman version information",
                labels=['version']),
            barman_home_filesystem_size_bytes=core.GaugeMetricFamily(
                'barman_home_filesystem_size_bytes',
                "Total size of the filesystem for the Barman home directory"),
            barman_home_free_bytes=core.GaugeMetricFamily(
                'barman_home_free_bytes',
                "Free space available to non-root users on the Barman home filesystem"),
            barman_home_avail_bytes=core.GaugeMetricFamily(
                'barman_home_avail_bytes',
                "Free space available on the Barman home filesystem"),
            barman_home_files=core.GaugeMetricFamily(
                'barman_home_files',
                "Total number of inodes on the Barman home filesystem"),
            barman_home_free=core.GaugeMetricFamily(
                'barman_home_free',
                "Free inodes on the Barman home filesystem"),
            barman_backup_size=core.GaugeMetricFamily(
                'barman_backup_size', "Size of available backups",
                labels=['server', 'backup_id', 'backup_type']),
            barman_backup_wal_size=core.GaugeMetricFamily(
                'barman_backup_wal_size', "WAL size of available backups",
                labels=['server', 'backup_id', 'backup_type']),
            barman_last_backup_size_bytes=core.GaugeMetricFamily(
                'barman_last_backup_size_bytes',
                "Size of the latest successful backup",
                labels=['server', 'backup_type']),
            barman_last_backup_wal_size_bytes=core.GaugeMetricFamily(
                'barman_last_backup_wal_size_bytes',
                "WAL size of the latest successful backup",
                labels=['server', 'backup_type']),
            barman_last_backup_duration_seconds=core.GaugeMetricFamily(
                'barman_last_backup_duration_seconds',
                "Wall-clock duration (end - begin) of the latest successful backup",
                labels=['server']),
            barman_last_backup_throughput_bytes=core.GaugeMetricFamily(
                'barman_last_backup_throughput_bytes',
                "Copy throughput of the latest successful backup in bytes per second",
                labels=['server']),
            barman_backups_by_status=core.GaugeMetricFamily(
                'barman_backups_by_status',
                "Number of backups by status (DONE, FAILED, STARTED, WAITING_FOR_WALS, ...)",
                labels=['server', 'status']),
            barman_last_failed_backup=core.GaugeMetricFamily(
                'barman_last_failed_backup',
                "Start timestamp of the most recent failed backup",
                labels=['server']),
            barman_check_ok=core.GaugeMetricFamily(
                'barman_check_ok',
                "1 if all `barman check` checks are OK for the server, else 0",
                labels=['server']),
            barman_wal_last_archived_timestamp=core.GaugeMetricFamily(
                'barman_wal_last_archived_timestamp',
                "Modification time of the newest WAL file in the barman archive",
                labels=['server']),
            barman_wal_archive_lag_segments=core.GaugeMetricFamily(
                'barman_wal_archive_lag_segments',
                "WAL segments between PostgreSQL's current WAL and the newest "
                "archived WAL (1 is normal)",
                labels=['server']),
            barman_backups_total=core.GaugeMetricFamily(
                "barman_backups_total", "Total number of backups",
                labels=["server"]),
            barman_backups_failed=core.GaugeMetricFamily(
                "barman_backups_failed", "Number of failed backups",
                labels=["server"]),
            barman_backups_by_type_total=core.GaugeMetricFamily(
                "barman_backups_by_type_total", "Number of backups by type",
                labels=["server", "backup_type"]),
            barman_server_active=core.GaugeMetricFamily(
                "barman_server_active", "Whether the Barman server is active",
                labels=["server"]),
            barman_server_disabled=core.GaugeMetricFamily(
                "barman_server_disabled", "Whether the Barman server is disabled",
                labels=["server"]),
            barman_server_in_recovery=core.GaugeMetricFamily(
                "barman_server_in_recovery", "Whether the Barman server is in recovery",
                labels=["server"]),
            barman_minimum_redundancy_satisfied=core.GaugeMetricFamily(
                "barman_minimum_redundancy_satisfied", "Whether minimum redundancy is satisfied",
                labels=["server"]),
            barman_retention_policy_enforced=core.GaugeMetricFamily(
                "barman_retention_policy_enforced", "Whether retention policy is enforced",
                labels=["server"]),
            barman_last_backup=core.GaugeMetricFamily(
                "barman_last_backup", "Last successful backup timestamp",
                labels=["server"]),
            barman_last_backup_copy_time=core.GaugeMetricFamily(
                "barman_last_backup_copy_time", "Last successful backup copy time",
                labels=["server"]),
            barman_first_backup=core.GaugeMetricFamily(
                "barman_first_backup", "First successful backup timestamp",
                labels=["server"]),
            barman_up=core.GaugeMetricFamily(
                "barman_up", "Barman status checks",
                labels=["server", "check"]),
            barman_metrics_update=core.GaugeMetricFamily(
                "barman_metrics_update", "Barman metrics update timestamp",
                labels=["server"])
        )

    def collect(self):
        # `barman diagnose` is expensive (it also shells out to lsb_release,
        # ssh -V, ... and inspects every server), so run it once per cycle.
        try:
            diagnose = self.barman.diagnose()
        except Exception as e:
            log.warning("barman diagnose failed: %s", e)
            diagnose = {}

        self.collect_barman_version_info(diagnose)
        barman_home = self.barman.home_directory(diagnose)
        try:
            self.collect_barman_home_filesystem_metrics(barman_home)
        except Exception as e:
            log.warning("Unable to stat barman home: %s", e)

        for server_name in self.barman_servers():
            try:
                self.collect_server(server_name, diagnose, barman_home)
            except Exception as e:
                # One broken server must not prevent the others from updating.
                # Its barman_metrics_update is not refreshed, so it goes stale.
                self.collect_errors += 1
                log.error("Collecting metrics for server %s failed: %r",
                          server_name, e)

        for collector in self.collectors.values():
            yield collector

    def collect_server(self, server_name, diagnose=None, barman_home='/var/lib/barman'):
        barman_server = BarmanServer(self.barman, server_name)
        backup_details = self.backup_details(barman_server)
        self.collect_first_backup(barman_server)
        self.collect_last_backup(barman_server)
        self.collect_backups_total(barman_server)
        self.collect_backups_failed(barman_server)
        self.collect_backups_by_type_total(barman_server)
        self.collect_backups_by_status(barman_server)
        self.collect_last_failed_backup(barman_server)
        self.collect_server_status_flags(barman_server)
        self.collect_last_backup_copy_time(barman_server, backup_details)
        self.collect_last_backup_details(barman_server, backup_details)
        self.collect_barman_backup_size(barman_server, backup_details)
        self.collect_barman_backup_wal_size(barman_server, backup_details)
        self.collect_wal_archive(barman_server, backup_details,
                                 self.server_config(diagnose, server_name),
                                 barman_home)
        self.collect_barman_up(barman_server)
        self.collect_barman_metrics_update(barman_server)

    @staticmethod
    def server_config(diagnose, server_name):
        try:
            return diagnose['servers'][server_name].get('config', {}) or {}
        except (KeyError, TypeError, AttributeError):
            return {}

    def barman_servers(self):
        if self.servers[0] == "all":
            return self.barman.servers()
        else:
            return self.servers

    def collect_barman_version_info(self, diagnose=None):
        try:
            version = self.barman.version_value(diagnose)
        except Exception as e:
            log.warning("Unable to determine barman version: %s", e)
            return
        self.collectors['barman_version_info'].add_metric([version], 1)

    def collect_barman_home_filesystem_metrics(self, path):
        stats = os.statvfs(path)
        block_size = stats.f_frsize if hasattr(stats, 'f_frsize') else stats.f_bsize
        total_bytes = stats.f_blocks * block_size
        free_bytes = stats.f_bfree * block_size
        avail_bytes = stats.f_bavail * block_size
        total_files = stats.f_files
        free_files = stats.f_ffree

        self.collectors['barman_home_filesystem_size_bytes'].add_metric([], total_bytes)
        self.collectors['barman_home_free_bytes'].add_metric([], free_bytes)
        self.collectors['barman_home_avail_bytes'].add_metric([], avail_bytes)
        self.collectors['barman_home_files'].add_metric([], total_files)
        self.collectors['barman_home_free'].add_metric([], free_files)

    def collect_first_backup(self, barman_server):
        first_backup = parse_backup_id(barman_server.status.get('first_backup'))
        if first_backup is not None:
            self.collectors['barman_first_backup'].add_metric(
                [barman_server.name], first_backup)

    def collect_last_backup(self, barman_server):
        last_backup = parse_backup_id(barman_server.status.get('last_backup'))
        if last_backup is not None:
            self.collectors['barman_last_backup'].add_metric(
                [barman_server.name], last_backup)

    def collect_backups_by_status(self, barman_server):
        counts = {}
        for backup in barman_server.backups:
            status = backup.get('status', 'UNKNOWN')
            counts[status] = counts.get(status, 0) + 1
        # Always expose DONE and FAILED so alerts have a series to compare.
        for status in ('DONE', 'FAILED'):
            counts.setdefault(status, 0)
        for status, count in counts.items():
            self.collectors['barman_backups_by_status'].add_metric(
                [barman_server.name, status], count)

    def collect_last_failed_backup(self, barman_server):
        for backup in barman_server.backups_failed:
            timestamp = parse_backup_id(backup.get('backup_id'))
            if timestamp is not None:
                self.collectors['barman_last_failed_backup'].add_metric(
                    [barman_server.name], timestamp)
                return

    def collect_last_backup_details(self, barman_server, backup_details):
        if not barman_server.backups_done:
            return
        latest = barman_server.backups_done[0]
        details = backup_details.get(latest['backup_id'], {}) or {}
        backup_type = details.get('backup_type', 'unknown')

        if 'size_bytes' in latest:
            self.collectors['barman_last_backup_size_bytes'].add_metric(
                [barman_server.name, backup_type], latest['size_bytes'])
        if 'wal_size_bytes' in latest:
            self.collectors['barman_last_backup_wal_size_bytes'].add_metric(
                [barman_server.name, backup_type], latest['wal_size_bytes'])

        info = details.get('base_backup_information', {}) or {}
        try:
            duration = (float(info['end_time_timestamp'])
                        - float(info['begin_time_timestamp']))
            self.collectors['barman_last_backup_duration_seconds'].add_metric(
                [barman_server.name], duration)
        except (KeyError, TypeError, ValueError):
            pass
        if info.get('throughput_bytes') is not None:
            self.collectors['barman_last_backup_throughput_bytes'].add_metric(
                [barman_server.name], info['throughput_bytes'])

    def collect_wal_archive(self, barman_server, backup_details,
                            server_config, barman_home):
        # The newest archived WAL is reported in wal_information of the
        # latest backup (`barman show-backup SERVER latest`).
        last_wal = None
        if barman_server.backups_done:
            details = backup_details.get(
                barman_server.backups_done[0]['backup_id'], {}) or {}
            last_wal = (details.get('wal_information') or {}).get('last_available')
        if not last_wal or last_wal == 'None':
            return

        wals_directory = server_config.get('wals_directory') or os.path.join(
            barman_home, barman_server.name, 'wals')
        for candidate in (os.path.join(wals_directory, last_wal[:16], last_wal),
                          os.path.join(wals_directory, 'xlog.db')):
            try:
                mtime = os.stat(candidate).st_mtime
            except OSError:
                continue
            self.collectors['barman_wal_last_archived_timestamp'].add_metric(
                [barman_server.name], int(mtime))
            break

        # Assumes the default 16 MiB WAL segment size; with a custom
        # --wal-segsize the lag is wrong only when crossing a log id boundary.
        current = wal_segment_number(barman_server.status.get('current_xlog'))
        archived = wal_segment_number(last_wal)
        # Only comparable on the same timeline.
        if current and archived and current[0] == archived[0]:
            self.collectors['barman_wal_archive_lag_segments'].add_metric(
                [barman_server.name], max(current[1] - archived[1], 0))

    def collect_backups_total(self, barman_server):
        self.collectors['barman_backups_total'].add_metric([barman_server.name], len(
            barman_server.backups_done) + len(barman_server.backups_failed))

    def collect_backups_failed(self, barman_server):
        self.collectors['barman_backups_failed'].add_metric(
            [barman_server.name], len(barman_server.backups_failed))

    def collect_backups_by_type_total(self, barman_server):
        counts = {}
        for backup in barman_server.backups_done + barman_server.backups_failed:
            backup_type = backup.get('backup_type', 'unknown')
            counts[backup_type] = counts.get(backup_type, 0) + 1

        for backup_type, count in counts.items():
            self.collectors['barman_backups_by_type_total'].add_metric(
                [barman_server.name, backup_type], count)

    def collect_server_status_flags(self, barman_server):
        status = barman_server.status

        self.collectors['barman_server_active'].add_metric(
            [barman_server.name], 1 if str(status.get('active', '')).lower() == 'true' else 0)
        self.collectors['barman_server_disabled'].add_metric(
            [barman_server.name], 1 if str(status.get('disabled', '')).lower() == 'true' else 0)

        is_in_recovery = str(status.get('is_in_recovery', '')).lower() in ('true', 'in production', 'production')
        self.collectors['barman_server_in_recovery'].add_metric(
            [barman_server.name], 1 if is_in_recovery else 0)

        redundancy = str(status.get('minimum_redundancy', '')).lower()
        self.collectors['barman_minimum_redundancy_satisfied'].add_metric(
            [barman_server.name], 1 if 'satisfied' in redundancy else 0)

        retention = str(status.get('retention_policies', '')).lower()
        self.collectors['barman_retention_policy_enforced'].add_metric(
            [barman_server.name], 1 if 'enforced' in retention else 0)

    def backup_details(self, barman_server):
        details = {}
        for backup in barman_server.backups_done:
            try:
                details[backup['backup_id']] = barman_server.backup(
                    backup['backup_id'])
            except Exception:
                details[backup['backup_id']] = {}
        return details

    def collect_last_backup_copy_time(self, barman_server, backup_details=None):
        last_backup_copy_time = 0
        if len(barman_server.backups_done) > 0:
            backup_id = barman_server.backups_done[0]['backup_id']
            if backup_details is not None and backup_details.get(backup_id):
                last_backup = backup_details[backup_id]
            else:
                last_backup = barman_server.backup(backup_id)
            last_backup_copy_time = last_backup.get(
                'base_backup_information', {}).get('copy_time_seconds', 0)

        self.collectors['barman_last_backup_copy_time'].add_metric(
            [barman_server.name], last_backup_copy_time)

    def collect_barman_backup_size(self, barman_server, backup_details=None):
        if backup_details is None:
            backup_details = self.backup_details(barman_server)
        for backup in barman_server.backups_done:
            backup_type = backup_details.get(backup['backup_id'], {}).get(
                'backup_type', 'unknown')
            self.collectors['barman_backup_size'].add_metric(
                [barman_server.name, backup['backup_id'], backup_type],
                backup['size_bytes'])

    def collect_barman_backup_wal_size(self, barman_server, backup_details=None):
        if backup_details is None:
            backup_details = self.backup_details(barman_server)
        for backup in barman_server.backups_done:
            backup_type = backup_details.get(backup['backup_id'], {}).get(
                'backup_type', 'unknown')
            self.collectors['barman_backup_wal_size'].add_metric(
                [barman_server.name, backup['backup_id'], backup_type],
                backup['wal_size_bytes'])

    def collect_barman_up(self, barman_server):
        for check_name, check_value in barman_server.checks.items():
            self.collectors['barman_up'].add_metric(
                [barman_server.name, check_name], check_value)
        all_ok = bool(barman_server.checks) and all(barman_server.checks.values())
        self.collectors['barman_check_ok'].add_metric(
            [barman_server.name], 1 if all_ok else 0)

    def collect_barman_metrics_update(self, barman_server):
        self.collectors['barman_metrics_update'].add_metric(
            [barman_server.name], int(time.time()))


class BarmanCollectorCache:
    def __init__(self, barman, servers, cache_time):
        self.barman = barman
        self.servers = servers
        self.cache_time = cache_time
        self._collect = []
        self._last_success = 0
        self._last_success_time = 0
        self._duration = 0
        self._errors_total = 0
        self.start_collect_thread()

    def start_collect_thread(self):
        t = threading.Thread(target=self.collect_loop)
        t.daemon = True
        t.start()

    def collect_loop(self):
        # Never let an exception escape: previously a single failing barman
        # call killed this thread silently and the exporter kept serving the
        # last cached metrics forever (stale barman_metrics_update).
        while True:
            started = time.time()
            success = 0
            errors = 1
            try:
                barman_collector = BarmanCollector(self.barman, self.servers)
                self._collect = list(barman_collector.collect())
                errors = barman_collector.collect_errors
                success = 1 if errors == 0 else 0
            except Exception as e:
                log.exception("Collecting barman metrics failed: %r", e)

            self._errors_total += errors
            self._last_success = success
            self._duration = time.time() - started
            if success:
                self._last_success_time = time.time()

            time.sleep(self.cache_time)

    def exporter_metrics(self):
        up = core.GaugeMetricFamily(
            'barman_exporter_last_collect_success',
            "Whether the last barman collect cycle succeeded for all servers")
        up.add_metric([], self._last_success)
        last = core.GaugeMetricFamily(
            'barman_exporter_last_collect_success_timestamp',
            "Timestamp of the last fully successful barman collect cycle")
        last.add_metric([], self._last_success_time)
        duration = core.GaugeMetricFamily(
            'barman_exporter_collect_duration_seconds',
            "Duration of the last barman collect cycle")
        duration.add_metric([], self._duration)
        errors = core.CounterMetricFamily(
            'barman_exporter_collect_errors',
            "Number of failed barman collect cycles or servers")
        errors.add_metric([], self._errors_total)
        return [up, last, duration, errors]

    def collect(self):
        return list(self._collect) + self.exporter_metrics()


def main():
    args = parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(name)s: %(message)s')

    if args.version:
        show_version()
    elif args.debug:
        sys.tracebacklimit = 1
        print_metrics_to_stdout(args)
    elif args.file:
        write_metrics_to_file(args)
    else:
        start_exporter_service(args)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Barman exporter",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)

    parser.add_argument('servers', nargs="*", default=['all'],
                        help="Space separated list of "
                             "servers to check")
    parser.add_argument('-u', '--user', metavar='USER',
                        default='prometheus', help="Textfile owner")
    parser.add_argument('-g', '--group', metavar='GROUP',
                        default='prometheus', help="Textfile group")
    parser.add_argument('-m', '--mode', metavar='MODE',
                        default='0644', help="Textfile mode")
    parser.add_argument('-c', '--cache-time', metavar='SECONDS', type=int,
                        default=3600, help='Number of seconds to cache barman output for')
    parser.add_argument('-t', '--timeout', metavar='SECONDS', type=int,
                        default=600,
                        help='Timeout for a single barman command (0 disables)')
    parser.add_argument('-v', '--version', action='store_true', 
                        help='Show barman exporter version')

    group = parser.add_mutually_exclusive_group()
    group.add_argument('-f', '--file',
                       metavar="TEXTFILE_PATH",
                       help="Save output to textfile")
    group.add_argument('-l', '--listen-address',
                       default='127.0.0.1:9780',
                       metavar="HOST:PORT",
                       help="Address to listen on")
    group.add_argument('-d', '--debug',
                       action='store_true',
                       help="Print output to stdout")

    return parser.parse_args()


def show_version():
    print(BARMAN_EXPORTER_VERSION)
    sys.exit(0)


def write_metrics_to_file(args):
    registry = BarmanCollector(Barman(args.timeout), args.servers)
    prometheus_client.write_to_textfile(args.file, registry)
    shutil.chown(args.file, user=args.user, group=args.group)
    os.chmod(args.file, mode=int(args.mode, 8))
    exit_on_collect_errors(registry)


def exit_on_collect_errors(registry):
    # The metrics of the healthy servers are still written/printed, but the
    # exit code tells cron/systemd that at least one server failed.
    if registry.collect_errors:
        log.error("%d server(s) failed to collect", registry.collect_errors)
        sys.exit(1)


def start_exporter_service(args):
    try:
        addr, port = args.listen_address.split(":")
    except ValueError as e:
        raise ValueError("Incorrect '--listen-address' value: '{}'.".format(
            args.listen_address), "Use HOST:PORT.") from e

    registry = BarmanCollectorCache(Barman(args.timeout), args.servers, args.cache_time)
    core.REGISTRY.register(registry)

    print("Listening on " + args.listen_address)
    prometheus_client.start_http_server(int(port), addr)

    while True:
        time.sleep(1)


def print_metrics_to_stdout(args):
    registry = BarmanCollector(Barman(args.timeout), args.servers)
    print(prometheus_client.generate_latest(registry).decode())
    exit_on_collect_errors(registry)


if __name__ == "__main__":
    main()
