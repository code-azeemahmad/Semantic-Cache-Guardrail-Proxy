# ADR-002: Ollama on the Windows host, everything else in Compose

- **Status:** Superseded by [ADR-016](ADR-016-ollama-and-docker-in-wsl2.md)
- **Date:** 2026-12-10
- **Phase:** 0

## Context

Models are already downloaded in the native Windows Ollama install, which uses the RTX 5060 directly. Running Ollama in Docker on Windows needs the GPU passthrough path and duplicate model storage on a ~15 GB disk budget.

## Decision

Ollama stays native on Windows. The proxy reaches it at `http://host.docker.internal:11434`. Redis, Qdrant, Postgres, the proxy, scheduler and observability run in Docker Compose.

## Consequences

- Direct GPU access; no model duplication.
- The proxy depends on a host service it cannot restart; the fallback model does not cover Ollama itself being down (503, cache hits still served).
- If Ollama must listen on `0.0.0.0`, Windows Firewall restricts port 11434 to local and Docker traffic. Never public.
- Linux hosts need `extra_hosts: ["host.docker.internal:host-gateway"]`.

## Alternatives considered

- Ollama in Docker with GPU passthrough: duplicate models, more setup, no benefit on one machine.
