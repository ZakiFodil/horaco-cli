# horaco-cli

Fast, zero-dependency Python CLI for **Horaco / GoodTop / XikeStor / Sodola `ZX310S-8T2XS`** 8×2.5G + 2×10G SFP+ web-managed switches (MaxLinear `MxL86282S` chipset, firmware `1.0.0.6`).

These switches have no SSH, Telnet, or OpenWrt support, and their stock web UI is slow and defaults to Chinese. `horaco-cli` talks directly to the switch's internal HTTP JSON API so you can inspect and configure every feature from your terminal in milliseconds.

## Supported Hardware

- **Tested on**: Horaco `ZX310S-8T2XS` (8× 2.5GbE RJ45 + 2× 10G SFP+, hardware `A0`, firmware `1.0.0.6`, MaxLinear `MxL86282S`).
- Should also work on OEM clones running the same firmware (GoodTop `ZX310S-8T2XS`, etc.).
- Automatically handles the firmware's **SFP+ port 9 ↔ 10 swap** (and the dynamic MAC table's `13 → 9` / `9 → 10` mapping) so port numbers always match the physical front panel.

## Installation

Requires Python 3.10+ (zero external runtime dependencies):

```bash
pipx install git+https://github.com/ZakiFodil/horaco-cli.git
# or
uv tool install git+https://github.com/ZakiFodil/horaco-cli.git
# or
pip install git+https://github.com/ZakiFodil/horaco-cli.git
```

## Configuration

Set defaults via environment variables or pass `--host`, `--user`, `--password` on each command:

```bash
export HORACO_HOST=192.168.2.1
export HORACO_USER=admin
export HORACO_PASSWORD=admin
```

Every read command also supports `--json` for scripting and automation.

## Usage

### System
```bash
horaco status
horaco desc "CORE-SW"
horaco ip
horaco ipv4-set --ip 192.168.1.2 --mask 255.255.255.0 --gw 192.168.1.1
horaco ipv6-set --ip fd00::2 --prefix 64 --gw fd00::1
horaco passwd "new-secret"
horaco reboot --yes
horaco factory-reset --yes
```

### Ports & Statistics
```bash
horaco ports
horaco port-set 1,5,9 --state enable --speed 2.5g --flow on --save
horaco stats-clear
```

### VLANs (Port VLAN / 802.1Q Tag VLAN)
```bash
horaco vlan
horaco vlan-port 5 --enable --pvid 70 --untag on --save
horaco vlan-tag-add --port 9 --vid 70 --save
horaco vlan-tag-del --port 9 --vid 70 --save
```

### Layer 2 (Loop Detection, STP/RSTP, Mirroring, LAG/LACP, IGMP, Storm Control)
```bash
horaco loop
horaco loop-set --enable 1-8

horaco stp
horaco stp-set --enable --mode rstp --edge 1-6

horaco mirror
horaco mirror-set --monitor 10 --ports 1,5 --ingress on --egress on

horaco lag
horaco lag-set 9,10 --mode lacp --group 1 --timeout short --sys-prio 32768

horaco igmp
horaco igmp-set --enable --fast-leave on --querier off

horaco storm
horaco storm-set --enable --rate 100
```

### MAC Tables
```bash
horaco mac
horaco mac --port 5
horaco mac --search AA:BB
horaco mac-clear

horaco mac-static
horaco mac-static-add --mac 00:11:22:33:44:55 --port 5 --fid 0 --save
horaco mac-static-del --mac 00:11:22:33:44:55 --fid 0
horaco mac-static-clear --yes
```

### Backup & Firmware
```bash
horaco backup switch.cfg
horaco restore switch.cfg --yes
horaco fw-download backup-fw.bin
horaco fw-upgrade new-fw.bin --yes
```

## Development

```bash
python3 -m pytest -q
```

## License

MIT — see [LICENSE](LICENSE).
