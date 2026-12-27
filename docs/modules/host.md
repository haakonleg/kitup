# `host`

Manage system-level host settings through systemd: static and pretty hostname,
time zone, network time synchronization, RTC mode, and system locale.

```python
from kitup.modules import host
```

## `hostname(name=None, *, pretty=None)`

Ensure the static and/or pretty system hostname.

### Parameters

- `name` — static hostname, for example `workstation`. `None` leaves it
  unmanaged.
- `pretty` — pretty hostname, for example `Workstation`. `None` leaves it
  unmanaged; an empty string clears it.

At least one of `name` or `pretty` is required. Static hostnames must be valid
lower-case DNS names.

```python
host.hostname("workstation", pretty="Workstation")
host.hostname(pretty="")
```

Only the requested hostname forms are changed.

### Result fields

- `hostnames` — mapping of the requested `"static"` and `"pretty"` names.

## `timezone(zone)`

Ensure the system time zone.

### Parameters

- `zone` — IANA time zone name, for example `Europe/Oslo`.

```python
host.timezone("Europe/Oslo")
```

Setting the time zone may also adjust the RTC when it is configured as local
time.

### Result fields

- `timezone` — requested time zone.

## `ntp(enabled)`

Enable or disable network time synchronization.

### Parameters

- `enabled` — `True` to enable, `False` to disable.

```python
host.ntp(True)
```

Fails when a change is needed but network time synchronization is unavailable (`CanNTP=no`); an already-converged state is left alone.

### Result fields

- `ntp` — requested boolean state.

## `rtc_local(enabled=False)`

Configure whether the hardware clock is interpreted as local time.

### Parameters

- `enabled` — `False` keeps the RTC in UTC (the default); `True` switches it to
  local time.

```python
host.rtc_local(False)
```

Changing the RTC mode may adjust the system clock.

### Result fields

- `rtc_local` — requested boolean state.

## `locale(values)`

Ensure system locale variables, leaving variables that are not listed
unchanged.

### Parameters

- `values` — mapping of locale variable names to values, for example
  `{"LANG": "en_US.UTF-8", "LC_TIME": "en_GB.UTF-8"}`.

Supported keys are `LANG`, `LANGUAGE`, and the `LC_*` variables accepted by
`localectl`: `LC_CTYPE`, `LC_NUMERIC`, `LC_TIME`, `LC_COLLATE`, `LC_MONETARY`,
`LC_MESSAGES`, `LC_PAPER`, `LC_NAME`, `LC_ADDRESS`, `LC_TELEPHONE`,
`LC_MEASUREMENT`, and `LC_IDENTIFICATION`.

```python
host.locale({"LANG": "en_US.UTF-8", "LC_TIME": "en_GB.UTF-8"})
```

`LC_ALL` is not supported, and `LANGUAGE` must be a single locale name.

### Result fields

- `locale` — mapping of the managed variables.

## Notes

- Requires systemd.
- `locale` only sets and updates variables; it cannot remove them.
- Locale changes may require a new session or reboot to take effect.
