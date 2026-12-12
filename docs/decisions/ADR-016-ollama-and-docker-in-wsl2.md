# ADR-016: Ollama and Docker Engine inside WSL2, CPU only

- **Status:** Accepted (supersedes [ADR-002](ADR-002-ollama-on-host.md))
- **Date:** 2026-12-12 (records the owner's T1.0 decision of 2026-12-10)
- **Phase:** 1

## Context

ADR-002 assumed an RTX 5060 and the native Windows Ollama install. The T1.0 check found no NVIDIA GPU on the development machine (Lenovo 21KG, i7-1355U, 7.5 GB RAM, Intel UHD only; `inference compute` = CPU, `total_vram="0 B"`). Windows Ollama would run on CPU as well, and it could not share port 11434 with the WSL relay. The models were already pulled inside WSL2, where Ollama runs as a systemd service.

On this machine the Docker engine also runs inside the WSL2 Ubuntu distro (`docker info` reports Ubuntu), not in Docker Desktop's own VM. That decides container networking. Inside WSL2, `network_mode: host` is the distro's loopback, where Ollama (127.0.0.1:11434) and the dev proxy (127.0.0.1:8000) listen. `host.docker.internal` and the WSL IP do not reach them.

## Decision

- Ollama runs as a systemd service inside the WSL2 distro, CPU only. Its settings are in a service drop-in (dev-environment.md section 2): context 4096, one request at a time, three models resident, never unloaded. It listens on 127.0.0.1 only.
- Docker Engine runs inside the same distro, where Redis, Postgres, Qdrant, Prometheus and Grafana run with Compose. Containers that must reach Ollama or the dev proxy use host networking.
- In dev the proxy runs with `uv run` on the distro (`make dev`, 127.0.0.1:8000). How the proxy runs in a container is decided in Phase 10.
- The distro is given about 5.8 GiB of RAM and 4 GB of swap (`.wslconfig`) with `vm.swappiness=10`. Containers get memory limits without swap (T7.7, T7.8).

## Consequences

- Models run on CPU. Warm TTFT is about 1.4 s for gemma2:2b, but a cold load takes 20–215 s, so `KEEP_ALIVE=-1` and a startup warm-up are required. The primary is gemma2:2b because a 3B primary does not fit next to the fallback and the embedder. Throughput is one generation at a time (`MAX_INFLIGHT=1`, ADR-001 amended).
- Everything shares one VM's memory. A stack that outgrows it gets Ollama OOM-killed or the gateway swapped out (dev-environment.md section 6).
- Host networking keeps the proxy, `/metrics` and `/admin` on loopback, which is safe in dev. These settings do not carry over to Docker Desktop, where host networking is Docker Desktop's own VM network and the scrape would fail.
- ADR-002's firewall note for Windows Ollama no longer applies. Ollama is never exposed beyond 127.0.0.1.
- Revisit on hardware with a usable GPU, or when Phase 10 moves the proxy into Compose.

## Alternatives considered

- **ADR-002 as written (native Windows Ollama on the GPU):** there is no GPU, and Windows Ollama on CPU gains nothing while fighting WSL's relay for the port.
- **Ollama in a container:** it would duplicate about 3 GB of models on a small disk for no benefit on one machine.
- **Docker Desktop:** another VM sharing the 7.5 GB host, plus networking that cannot reach services on the WSL loopback.
