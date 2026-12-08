# Barman exporter for Prometheus

The barman exporter runs `barman` shell command with _experimental_ JSON output. I am the author of JSON output in Barman so it should work fine until somebody else changes output format which may happen in the future.
 
By default `barman-exporter` runs as a service and binds to 127.0.0.1:9780. Metrics are cached and refreshed every hour.

You can run `barman-exporter` from cron using `-f` argument to output results to a textfile:

```
/usr/local/bin/barman-exporter -f /var/lib/prometheus/node_exporter/barman.prom
```

In such case the `node_exporter` must point to this path with `--collector.textfile.directory` option.

## Grafana dashboard

You can find basic grafana dashboard in `grafana-dashboard.json`. It is open for improvements.

![Grafana screenshot](grafana-screenshot.png?raw=true "Grafana screenshot")

## Usage

```
usage: barman-exporter [-h] [-u USER] [-g GROUP] [-m MODE] [-c SECONDS] [-v] [-f TEXTFILE_PATH | -l HOST:PORT | -d]
                       [servers [servers ...]]

Barman exporter

positional arguments:
  servers               Space separated list of servers to check (default: ['all'])

optional arguments:
  -h, --help            show this help message and exit
  -u USER, --user USER  Textfile owner (default: prometheus)
  -g GROUP, --group GROUP
                        Textfile group (default: prometheus)
  -m MODE, --mode MODE  Textfile mode (default: 0644)
  -c SECONDS, --cache-time SECONDS
                        Number of seconds to cache barman output for (default: 3600)
  -t SECONDS, --timeout SECONDS
                        Timeout for a single barman command (0 disables) (default: 600)
  -v, --version         Show barman exporter version (default: False)
  -f TEXTFILE_PATH, --file TEXTFILE_PATH
                        Save output to textfile (default: None)
  -l HOST:PORT, --listen-address HOST:PORT
                        Address to listen on (default: 127.0.0.1:9780)
  -d, --debug           Print output to stdout (default: False)
```

Examples:

- `$ /usr/local/bin/barman-exporter postgres-01`
- `$ /usr/local/bin/barman-exporter postgres-01 postgres-02`
- `$ /usr/local/bin/barman-exporter all`
- `$ /usr/local/bin/barman-exporter -l 10.10.10.10:9780 -c 900`
- `$ /usr/local/bin/barman-exporter -f /var/lib/prometheus/node_exporter/barman.prom -u prometheus -g prometheus -m 0640 all`

## Requirements

Python3 and following modules are required to run it:

- prometheus_client
- sh

All dependencies will be installed automatically with pip command (see Installation).

## Installation

```
pip3 install barman-exporter
```

### Systemd service file to run barman-exporter as a service

```
[Unit]
Description=Barman Exporter
After=network-online.target

[Service]
Type=simple
User=barman
Group=barman
ExecStart=/usr/local/bin/barman-exporter -l 10.10.10.10:9780 -c 3600
SyslogIdentifier=barman_exporter
Restart=always

[Install]
WantedBy=multi-user.target
```

### Cron job to run barman-exporter with textfile output

If you don't want to use barman exporter as a service you can run it with `-f` argument from the cron job. To run it every hour:

```
0 * * * * /usr/local/bin/barman-exporter -f /var/lib/prometheus/node_exporter/barman.prom
```

In this mode barman exporter does not require any Prometheus configuration because it uses **node-exporter** to parse the metrics from a textfile. Remember to use `--collector.textfile.directory` in `node-exporter` to define a directory with textfiles.

If one or more servers fail to collect, the metrics of the other servers are still written, but `barman-exporter` exits with code `1` so cron or systemd notices the failure.

## Prometheus configuration

Please note that `barman-exporter` is listing all backups which is quite heavy operation to perform and it takes some time. Barman exporter caches its results because execution every 5 seconds would be impossible.

```
scrape_configs:
  - job_name: barman
    static_configs:
      - targets:
        - 10.10.10.10:9780'
```

## Metrics

- `barman_backup_size` and `barman_backup_wal_size` are emitted for each successful backup with a stable `backup_id` label (and `backup_type`). The former `number` label was removed because it pointed to a different backup after every new backup.
- `barman_last_backup_size_bytes` and `barman_last_backup_wal_size_bytes` expose the size of the latest successful backup (replaces `number="1"`).
- `barman_last_backup_duration_seconds` and `barman_last_backup_throughput_bytes` show how long the latest backup took (end - begin) and its copy throughput.
- `barman_backups_by_status{status="..."}` counts backups per status (`DONE`, `FAILED`, `STARTED`, `WAITING_FOR_WALS`, ...). `DONE` and `FAILED` are always present.
- `barman_last_failed_backup` is the start timestamp of the most recent failed backup.
- `barman_check_ok` is `1` when all `barman check` checks of a server are OK.
- `barman_wal_last_archived_timestamp` is the modification time of the newest WAL file in the barman archive (falls back to `xlog.db`). Works for both streaming and `archive_command`.
- `barman_wal_archive_lag_segments` is the number of WAL segments between PostgreSQL's current WAL and the newest archived WAL. `1` is normal (the current segment is still being written). Assumes 16 MiB segments.
- `barman_backups_total` includes both successful and failed backups.
- `barman_backups_failed` exposes the number of failed backups.
- `barman_backups_by_type_total{backup_type="..."}` shows the number of backups grouped by type.
- `barman_server_active`, `barman_server_disabled`, and `barman_server_in_recovery` expose the server state from `barman status`.
- `barman_minimum_redundancy_satisfied` and `barman_retention_policy_enforced` expose policy status for each server.
- `barman_last_backup_copy_time` shows how long it takes to make the latest backup.
- `barman_up` shows all checks from `barman check SERVER_NAME`. Output `OK` is `1.0`, `FAILED` is `0.0`.
- `barman_version_info` reports the Barman version discovered via `barman diagnose`.
- `barman_home_*` metrics expose the filesystem size and inode usage of the configured Barman home directory.
- `barman_metrics_update` shows a timestamp when the cached metrics were last refreshed for that server. If collecting a server fails, its timestamp is not refreshed, so `time() - barman_metrics_update > 2 * <cache-time>` is a good staleness alert.
- `barman_exporter_last_collect_success`, `barman_exporter_last_collect_success_timestamp`, `barman_exporter_collect_duration_seconds` and `barman_exporter_collect_errors_total` describe the health of the background collect loop (service mode only).

With `barman_last_backup` and `barman_first_backup` you can easily calculate when the latest backup was completed:

```
time() - barman_last_backup{instance="$instance", server="$server"}
```

### Raw metrics

```
# HELP barman_backup_size Size of available backups
# TYPE barman_backup_size gauge
barman_backup_size{backup_id="20261207T030023",backup_type="full",server="postgres-01"} 1.429365116108e+012
barman_backup_size{backup_id="20261208T030012",backup_type="incremental",server="postgres-01"} 1.429365116108e+012

# HELP barman_backup_wal_size WAL size of available backups
# TYPE barman_backup_wal_size gauge
barman_backup_wal_size{backup_id="20261207T030023",backup_type="full",server="postgres-01"} 1.94347270144e+011
barman_backup_wal_size{backup_id="20261208T030012",backup_type="incremental",server="postgres-01"} 3.06553290752e+011

# HELP barman_last_backup_size_bytes Size of the latest successful backup
# TYPE barman_last_backup_size_bytes gauge
barman_last_backup_size_bytes{backup_type="incremental",server="postgres-01"} 1.429365116108e+012

# HELP barman_last_backup_duration_seconds Wall-clock duration (end - begin) of the latest successful backup
# TYPE barman_last_backup_duration_seconds gauge
barman_last_backup_duration_seconds{server="postgres-01"} 516.0

# HELP barman_last_backup_throughput_bytes Copy throughput of the latest successful backup in bytes per second
# TYPE barman_last_backup_throughput_bytes gauge
barman_last_backup_throughput_bytes{server="postgres-01"} 9.1368179e+07

# HELP barman_backups_by_status Number of backups by status (DONE, FAILED, STARTED, WAITING_FOR_WALS, ...)
# TYPE barman_backups_by_status gauge
barman_backups_by_status{server="postgres-01",status="DONE"} 8.0
barman_backups_by_status{server="postgres-01",status="FAILED"} 1.0

# HELP barman_last_failed_backup Start timestamp of the most recent failed backup
# TYPE barman_last_failed_backup gauge
barman_last_failed_backup{server="postgres-01"} 1.5621e+09

# HELP barman_check_ok 1 if all `barman check` checks are OK for the server, else 0
# TYPE barman_check_ok gauge
barman_check_ok{server="postgres-01"} 1.0

# HELP barman_wal_last_archived_timestamp Modification time of the newest WAL file in the barman archive
# TYPE barman_wal_last_archived_timestamp gauge
barman_wal_last_archived_timestamp{server="postgres-01"} 1.562537950e+09

# HELP barman_wal_archive_lag_segments WAL segments between PostgreSQL's current WAL and the newest archived WAL (1 is normal)
# TYPE barman_wal_archive_lag_segments gauge
barman_wal_archive_lag_segments{server="postgres-01"} 1.0

# HELP barman_backups_total Total number of backups
# TYPE barman_backups_total gauge
barman_backups_total{server="postgres-01"} 9.0

# HELP barman_backups_failed Number of failed backups
# TYPE barman_backups_failed gauge
barman_backups_failed{server="postgres-01"} 1.0

# HELP barman_backups_by_type_total Number of backups by type
# TYPE barman_backups_by_type_total gauge
barman_backups_by_type_total{backup_type="full",server="postgres-01"} 7.0
barman_backups_by_type_total{backup_type="incremental",server="postgres-01"} 2.0

# HELP barman_server_active Whether the Barman server is active
# TYPE barman_server_active gauge
barman_server_active{server="postgres-01"} 1.0

# HELP barman_server_disabled Whether the Barman server is disabled
# TYPE barman_server_disabled gauge
barman_server_disabled{server="postgres-01"} 0.0

# HELP barman_server_in_recovery Whether the Barman server is in recovery
# TYPE barman_server_in_recovery gauge
barman_server_in_recovery{server="postgres-01"} 0.0

# HELP barman_minimum_redundancy_satisfied Whether minimum redundancy is satisfied
# TYPE barman_minimum_redundancy_satisfied gauge
barman_minimum_redundancy_satisfied{server="postgres-01"} 1.0

# HELP barman_retention_policy_enforced Whether retention policy is enforced
# TYPE barman_retention_policy_enforced gauge
barman_retention_policy_enforced{server="postgres-01"} 1.0

# HELP barman_last_backup Last successful backup timestamp
# TYPE barman_last_backup gauge
barman_last_backup{server="postgres-01"} 1.562537102e+09

# HELP barman_last_backup_copy_time Last successful backup copy time
# TYPE barman_last_backup_copy_time gauge
barman_last_backup_copy_time{server="postgres-01"} 18706.918297

# HELP barman_first_backup First successful backup timestamp
# TYPE barman_first_backup gauge
barman_first_backup{server="postgres-01"} 1.561154701e+09

# HELP barman_up Barman status checks
# TYPE barman_up gauge
barman_up{check="archiver_errors",server="postgres-01"} 1.0
barman_up{check="backup_maximum_age",server="postgres-01"} 1.0
barman_up{check="compression_settings",server="postgres-01"} 1.0
barman_up{check="directories",server="postgres-01"} 1.0
barman_up{check="failed_backups",server="postgres-01"} 1.0
barman_up{check="is_superuser",server="postgres-01"} 1.0
barman_up{check="minimum_redundancy_requirements",server="postgres-01"} 1.0
barman_up{check="pg_basebackup",server="postgres-01"} 1.0
barman_up{check="pg_basebackup_compatible",server="postgres-01"} 1.0
barman_up{check="pg_basebackup_supports_tablespaces_mapping",server="postgres-01"} 1.0
barman_up{check="pg_receivexlog",server="postgres-01"} 1.0
barman_up{check="pg_receivexlog_compatible",server="postgres-01"} 1.0
barman_up{check="postgresql",server="postgres-01"} 1.0
barman_up{check="postgresql_streaming",server="postgres-01"} 1.0
barman_up{check="receive_wal_running",server="postgres-01"} 1.0
barman_up{check="replication_slot",server="postgres-01"} 1.0
barman_up{check="retention_policy_settings",server="postgres-01"} 1.0
barman_up{check="systemid_coherence",server="postgres-01"} 1.0
barman_up{check="wal_level",server="postgres-01"} 1.0

# HELP barman_metrics_update Barman metrics update timestamp
# TYPE barman_metrics_update gauge
barman_metrics_update{server="autouncle"} 1.580485601e+09
```

## Development

Upload to PyPi:

```
source venv/bin/activate
rm -f dist/*
python3 setup.py sdist
twine upload dist/*
```
