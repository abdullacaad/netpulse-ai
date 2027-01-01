# NetPulse AI — Architecture

## Overview

A modular Python application. Data flows in one direction: the simulator produces a network, the collector measures it, storage keeps the history, the intelligence layer analyses it, and the dashboard presents it.

```text
network/ (simulator)
      |
      v
monitoring/ (telemetry collector) --> database/ (SQLite)
      |                                    |
      v                                    v
intelligence/ (anomaly detection, root-cause diagnosis)
      |
      v
dashboard/ (Streamlit)
```

## Modules

### network/ — simulator and topology

Builds a synthetic ISP network: core routers, distribution nodes, access links and customer endpoints, using NetworkX graphs. Produces realistic latency and packet-loss behaviour, including faults that can be injected (link congestion, node failure, flapping). Nothing here touches a real network.

### monitoring/ — telemetry collector

Polls the simulated network on a schedule and records latency, packet loss and node health per link and node. Applies thresholds and keeps rolling trends. This is the only module that reads live (simulated) state.

The dashboard path is explicit: the `Collector` writes telemetry to SQLite; `NetworkMonitor.from_db()` is then used to populate the monitoring read model from SQLite. The dashboard consumes `NetworkMonitor` status and never reads the simulator or collector directly. SQLite remains the only telemetry source of truth for dashboard data.

### database/ — SQLite storage layer

One SQLite database for all telemetry history: timestamped measurements per node and link, plus detected anomalies and diagnoses. Keeps schema creation and queries in one place so no other module writes SQL directly.

### intelligence/ — anomaly detection and root-cause diagnosis

- **Anomaly detection:** per-target statistical baselines are learned from normal simulated traffic and flag unusual latency, loss or node behaviour. Thresholds are explicit and recorded alongside each SQLite anomaly's evidence. This layer does not reuse the monitoring module's fixed threshold rules or perform root-cause diagnosis.
- **Root-cause diagnosis:** when an anomaly is flagged, topology-aware correlation walks the graph from affected nodes toward the shared upstream link or node most likely responsible, and reports a ranked list of candidate causes with evidence.

### dashboard/ — Streamlit UI

Reads from the database only. Shows network topology, live latency and loss, active anomalies, diagnoses, and history. No direct access to the simulator or collector.

### src/ — shared code

Configuration, logging and helpers used by more than one module. No business logic lives here.

## Data flow

1. Simulator generates the network and its behaviour.
2. Collector samples measurements and writes them to SQLite.
3. Intelligence reads history from SQLite, flags anomalies, writes diagnoses back.
4. `NetworkMonitor.from_db()` populates the monitoring read model from SQLite.
5. Dashboard reads `NetworkMonitor` status and stored diagnoses and renders the current state.

## Technology choices

- **Python** — the whole stack in one language.
- **Streamlit** — fastest path to a working dashboard.
- **Pandas** — telemetry as time-series tables.
- **scikit-learn / pandas** — not currently used; removed from `requirements.txt` on 1 Jan 2027 until a multivariate model justifies them. Statistical baselines are the current detector.
- **NetworkX** — topology as a graph; shortest paths and neighbour lookups for diagnosis.
- **SQLite** — zero-setup storage, enough for MVP telemetry volumes.

## Implementation status

All seven MVP stages are implemented: simulator, collector, monitoring, topology visualisation, anomaly detection, root-cause diagnosis (`intelligence/diagnosis.py`) and the monitoring dashboard (topology, live latency/loss, active anomalies, diagnoses and history, reading SQLite only).
