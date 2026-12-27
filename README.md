
<p align="center">
  <img
    src="docs/nipstack-core.svg" alt="NipStack Core" >
</p>

<p align="center">
  <strong>Know your network. Shape its future.</strong>
</p>

<p align="center">
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/license-Apache--2.0-blue"
         alt="Apache 2.0 License">
  </a>
  <a href="https://github.com/NipStack/nipstack-core/actions/workflows/ci.yml">
    <img src="https://github.com/NipStack/nipstack-core/actions/workflows/ci.yml/badge.svg"
         alt="CI status">
  </a>
  <a href="pyproject.toml">
    <img src="https://img.shields.io/badge/python-3.11%2B-blue"
         alt="Python 3.11+">
  </a>
</p>



# Overview

Open-source Python engine for network data collection, parsing and structured observations.

NipStack Core V1 is under development. APIs, connectors and official Features are introduced incrementally; consult the current code and public Issues for implemented functionality.

The public synchronous `nipstack_core.collect(request)` currently supports the
bundled `cisco.nxos.cli` Profile and its `check.platform.system` observation.
Follow [Getting Started](docs/getting-started.md) to install a wheel, verify
SSH host trust, and collect your first NX-OS observation. See the
[production SSH guide](docs/developer/90-production-ssh.md) for implementation
details and qualification. Production HTTP and Catalog are not available yet.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the contributor workflow and local checks, and [coding standards](docs/developer/coding-standards.md) for maintainability, typing, comments, docstrings and testing conventions. Coding agents and human contributors must also follow the applicable [AGENTS.md](AGENTS.md) instructions.

## License

NipStack Core is licensed under the [Apache License, Version 2.0](LICENSE).
