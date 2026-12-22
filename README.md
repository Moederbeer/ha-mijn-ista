# ista Nederland — mijn.ista.nl

[![HACS](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)
[![GitHub tag](https://img.shields.io/github/v/tag/Moederbeer/ha-mijn-ista)](https://github.com/Moederbeer/ha-mijn-ista/tags)
[![License](https://img.shields.io/github/license/Moederbeer/ha-mijn-ista)](LICENSE)

Home Assistant integration for [mijn.ista.nl](https://mijn.ista.nl) — the Dutch ista energy monitoring portal. Exposes your heating, hot/cold water, electricity, and gas consumption as sensors you can track, automate, and display on your dashboard.

---

## Quick install

**Step 1 — Add this repository to HACS:**

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Moederbeer&repository=ha-mijn-ista&category=integration)

**Step 2 — Set up the integration:**

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=mijn_ista)

> Both buttons require the [My Home Assistant](https://my.home-assistant.io/) companion service to be configured.

---

## What it does

Reads your consumption data from mijn.ista.nl and creates sensors in Home Assistant for every service (Heating, Electricity, Hot water, Cold water, Gas — whatever your property has):

| Sensor | What it shows |
|---|---|
| `{Service} current period` | Total for the current billing period |
| `{Service} previous period` | Total for the previous billing period |
| `{Service} change vs last period` | Change in % versus the previous period — *disabled by default* |
| `{Service} building average` | Average consumption across your building — *disabled by default* |
| `{Room} {serial}` | Current-period reading for one physical meter |
| `{Service} month total` | Latest month's total (prior months in attributes) |
| `{Service} month building average` | Latest month's building average — *disabled by default* |
| `{Room} {serial} month` | Latest month for one physical meter |
| `Period avg temperature` | Current billing period avg outdoor temperature (KNMI) — *disabled by default* |
| `Previous period avg temperature` | Previous billing period avg outdoor temperature — *disabled by default* |

All sensors are grouped under a single **ista \<username\>** device per property in the Home Assistant device registry, so multiple ista accounts stay distinct.

Per-meter sensors are named after ista's own room field (`Position`), kept in its original language: `Keuken 224265292` instead of `Heating 224265292`. Meters without a room assignment (e.g. a whole-building hot-water meter) keep the service label. The serial stays in the name so two meters in one room remain distinguishable.

Sensors marked *disabled by default* are off on new installations; enable the ones you want from **Settings → Devices & Services → your ista device → Entities**. Enabling a temperature sensor also triggers its historic backfill (see [Historic data import](#historic-data-import)).

---

## Requirements

- A valid [mijn.ista.nl](https://mijn.ista.nl) account (Dutch ista portal)
- Home Assistant 2023.x or newer
- [HACS](https://hacs.xyz/) (recommended) or manual installation

---

## Installation

### Option A — HACS (recommended)

1. Click the **Add repository** button above, or go to **HACS → Integrations → ⋮ → Custom repositories** and add:
   ```
   https://github.com/Moederbeer/ha-mijn-ista
   ```
   with category **Integration**.
2. Search for **ista Nederland (mijn.ista.nl)** in HACS and install it.
3. Restart Home Assistant.
4. Click the **Set up integration** button above, or go to **Settings → Devices & Services → Add Integration** and search for **ista Nederland**.

### Option B — Manual

1. Download the [latest version](https://github.com/Moederbeer/ha-mijn-ista/tags) (use the "Source code (zip)" download for the newest tag).
2. Copy the `custom_components/mijn_ista/` folder into your `<config>/custom_components/` directory.
3. Restart Home Assistant.
4. Go to **Settings → Devices & Services → Add Integration** and search for **ista Nederland**.

---

## Configuration

Fill in the following fields when adding the integration:

| Field | Description |
|---|---|
| **Email** | Your mijn.ista.nl login e-mail address |
| **Password** | Your mijn.ista.nl password |
| **Update interval** | How often to poll the API (1–24 hours, default 24 h) |

Sensor names follow your Home Assistant language setting: service labels are translated client-side when the HA language is English, and kept in Dutch otherwise.

> Credentials are validated against the live API before the entry is created.

The update interval can be changed later via **Settings → Devices & Services → ista Nederland → Configure** without re-adding the integration.

---

## Sensors in detail

### Period sensors

The period sensors show consumption for the current and previous billing period. The `change vs last period` sensor is the relative difference in percent (positive = more consumption, negative = less); it is disabled by default.

Attributes on `{Service} current period` include the individual meter readings that make up the total.

### Monthly sensors

The `{Service} month total` sensor holds the most recent month's value. All prior months are available as attributes in the format:

```
attributes:
  2024-01: 42.3
  2024-02: 38.1
  ...
```

Prior months are additionally backfilled into Home Assistant's own long-term history — see [Historic data import](#historic-data-import).

### Temperature sensors

Outdoor temperature data comes from KNMI (Royal Netherlands Meteorological Institute) via the ista API. The value for the most recent month may be `unavailable` because KNMI data is finalized with a delay.

### Building averages

Building average sensors show the average consumption for your entire building or complex during the same period. Useful for comparing your own usage against your neighbours.

### Historic data import

ista's historic data is backfilled into Home Assistant's history (recorder) automatically:

- **Monthly totals** — every month ista reports for the `{Service} month total` and `Period avg temperature` sensors is recorded once, timestamped at the start of that month (UTC), so history graphs and long-term statistics fill in right after setup.
- **Per-meter billing-period totals** — ista exposes room-level history only per *billing period* (the monthly per-room breakdown was dropped from their API). Each past billing period is recorded once for every per-meter sensor, timestamped at the period start with `period_start`/`period_end` attributes.

The first refresh after setup uses ista's fast "quick" mode, which can omit older months; a full follow-up fetch runs about 15 seconds later and completes the backfill. Import depth equals what ista exposes through its API (typically 20+ months); older months no longer exist on ista's side.

- Restarts and reloads never duplicate rows — imported months and periods are remembered in `.storage/mijn_ista_history_import`.
- A month whose temperature is not yet finalized by KNMI is picked up on a later update, once the value becomes available.
- Temperature sensors are disabled by default; their history is imported as soon as you enable them.

The `import_history` service catches up on anything missing (new months, newly enabled sensors):

```yaml
action: mijn_ista.import_history
# Optionally limit to one config entry:
# data:
#   config_entry_id: <entry-id>
```

With `force: true` it re-imports *everything* ista reports, even months and periods already recorded (for example after purging history):

```yaml
action: mijn_ista.import_history
data:
  force: true
```

Items written again by a forced import land at the same timestamps; duplicate rows at identical timestamps are harmless for graphs and statistics.

---

## Notes and limitations

- **Update frequency**: mijn.ista.nl data is updated every 3 days for smart meters, or monthly for traditional meters. Setting the poll interval shorter than 24 hours will not produce more up-to-date data.
- **No cost sensors**: The NL portal API does not expose billing amounts in euros — only consumption units (GJ, kWh, m³, etc.).
- **Dutch API**: Service names returned by the API are always in Dutch. When language is set to English, the integration translates them client-side (Verwarming → Heating, Warm water → Hot water, etc.). Unknown service names are passed through as-is. Room names from ista's `Position` field are kept verbatim and not translated.
- **Single property**: If your account has multiple properties (Cuid), each creates its own `ista <username>` device.
- **German ista**: This integration is for the Dutch portal only. For the German ista portal, use the [ecotrend-ista](https://github.com/Ludy87/ecotrend-ista) integration.

---

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Integration fails to set up | Wrong credentials — verify by logging in at mijn.ista.nl |
| All sensors unavailable | API unreachable or account suspended |
| Temperature sensor unavailable | KNMI data not yet finalized for the latest month — normal |
| Sensor values stale | mijn.ista.nl data updates every 3 days at most |

Enable debug logging to capture API responses:

```yaml
# configuration.yaml
logger:
  default: warning
  logs:
    custom_components.mijn_ista: debug
```

---

## Contributing

Bug reports and pull requests are welcome at [github.com/Moederbeer/ha-mijn-ista](https://github.com/Moederbeer/ha-mijn-ista/issues).

Before submitting a PR, run:

```bash
ruff check --fix custom_components/
ruff format custom_components/
```
