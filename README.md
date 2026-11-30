# Qualcomm CDI generator

Tooling to generate CDI config files to pass devices through to containers

The generated files conform to the [Container Device Interface (CDI)
specification](https://github.com/cncf-tags/container-device-interface) from
the CNCF, so they can be consumed by any CDI-aware container runtime and
validated with the upstream `cdi` tool (see [Validating generated CDI
files](#validating-generated-cdi-files)).

## Branches

**main**: Primary development branch. Contributors should develop submissions based on this branch, and submit pull requests to this branch.

## Requirements

The main tool requires python3 and PyYAML (`python3-yaml`, or `PyYAML` from pip) to generate a CDI — the hexagon-dsp board configuration it reads to resolve the DSP firmware directory is YAML. The import is unconditional, so a host without it writes no specs at all. To consume the CDI you need a container runtime like podman or docker.

Recent versions of Podman (5.6.x) and Docker (28.3.x) work out of the box, for earlier Docker versions (26.x–27.x) you'll need a `/etc/docker/daemon.json` file:

```json
{
  "features": {
     "cdi": true
  },
  "cdi-spec-dirs": ["/etc/cdi/", "/run/cdi"]
}
```

For Docker 28.0.x only the feature enablement is needed:
```json
{
  "features": {
     "cdi": true
  }
}
```

Either restart the docker daemon or reboot to have this config take effect.

> **Note:** Docker 26.x shows the configured `CDI spec directories` in `docker info` but does not list `Discovered Devices`. Devices are still available for use with `--device`; the "Discovered Devices" section only appears in Docker 28.x and later.

## Installation Instructions

Copy over `qualcomm-cdi-generator.py`

### SELinux

The packages install a `tmpfiles.d` rule to create `/run/cdi` and restore policy labels on existing files. The systemd service runs the rule before generating specs, including when started after installation.

This requires a suitable SELinux file context for `/run/cdi` and policy permissions for the generator and container runtime. Upstream refpolicy labels `/etc/cdi` but not `/run/cdi`; for a refpolicy system, add the following rule to `container.fc`:

```
/run/cdi(/.*)?		gen_context(system_u:object_r:container_config_t,s0)
```

When installing by hand, copy `qualcomm-cdi-generator.conf` to `/usr/lib/tmpfiles.d/` and run `systemd-tmpfiles --create qualcomm-cdi-generator.conf` before running the generator directly. The rule uses the installed policy; it does not define SELinux types or permissions.

## Usage

On the target, run the CDI generator as root. The output directory `/run/cdi` is created automatically:

```shell
# qualcomm-cdi-generator.py
```

The tool probes the hardware and writes one CDI JSON file per device class under `/run/cdi`. Nothing is written anywhere else. Run with `-v` to see what was found and written, or `-vv` for full debug output.

### Command-line options

| Option | Long form | Default | Description |
|--------|-----------|---------|-------------|
| `-d` | `--destdir` | `/` | Root directory for all output paths |
| `-c` | `--cdifilename` | `qualcomm.json` | CDI filename base for the `qualcomm.com` specs; the device class is inserted before the extension, e.g. `qualcomm.json` → `qualcomm-gpu.json`. A spec in another vendor namespace is named after that vendor instead, e.g. `linux-v4l2.json` |
| `-C` | `--classes` | all | Comma-separated list of CDI classes to generate. Available: `gpu`, `v4l2`, `camera`, `audio`, `display`, `dmaheap`, `fastrpc-cdsp`, `fastrpc-adsp`, `fastrpc-gdsp` |
| `-g` | `--gid` | from the host paths | gid to grant via `additionalGids`, replacing the group read from each host device node and socket; must be 1 or higher |
| `-n` | `--dry-run` | off | Probe devices but do not write any files |
| `-v` | `--verbose` | off | Increase verbosity; use `-vv` for debug output |

### Device classes

Each class becomes one CDI file and is written only when the hardware or
host-side server it describes is actually present:

> **Note:** no class depends on another. A host with no DSP node at all (none
> of the `fastrpc` nodes in the table below) gets no `fastrpc` file and still
> gets its `gpu`, `v4l2`, `camera`, `audio`, `display` and `dmaheap` ones —
> each describes what it found and nothing else.

| Class | Kind | Device nodes | Mounts |
|-------|------|--------------|--------|
| `gpu` | `qualcomm.com/gpu` | `/dev/dri/renderD*`, `/dev/dri/card*`, `/dev/kgsl-3d*` | — |
| `v4l2` | `linux.org/v4l2` | `/dev/video*` (all of them) | — |
| `camera` | `qualcomm.com/camera` | — | `/run/cam_server/le_camera_socket` |
| `audio` | `linux.org/audio` | — | `/run/pulse/native`, else `/run/user/*/pulse/native` |
| `display` | `linux.org/display` | — | `/run/wayland-*`, else `/run/user/*/wayland-*` |
| `dmaheap` | `qualcomm.com/dmaheap` | `/dev/dma_heap/*system` | — |
| `fastrpc-cdsp` | `qualcomm.com/fastrpc-cdsp` | `/dev/fastrpc-cdsp`, `/dev/fastrpc-cdsp[0-9]` | — |
| `fastrpc-adsp` | `qualcomm.com/fastrpc-adsp` | `/dev/fastrpc-adsp`, `/dev/fastrpc-adsp[0-9]` | — |
| `fastrpc-gdsp` | `qualcomm.com/fastrpc-gdsp` | `/dev/fastrpc-gdsp[0-9]` | — |

Only character devices are passed through. A glob over `/dev` matches whatever
is there, and a runtime cannot make a device node of a directory or a regular
file.

Each `fastrpc` class is the nodes of one DSP: `fastrpc-cdsp` the compute DSP,
`fastrpc-adsp` the audio DSP and `fastrpc-gdsp` the DSP the host's `gdsprpcd`
serves, exposed as `/dev/fastrpc-gdsp0` and `/dev/fastrpc-gdsp1` on a board
that has it (an SA8775P). A board without one of those DSPs gets no file for
it, as with every other class.

A class takes the unindexed node the host spells for it, where there is one,
and the indexed nodes beside it: the cdsp and adsp nodes start unindexed, with
`/dev/fastrpc-cdsp1` alongside on a target carrying a second compute DSP, while
the gdsp nodes are numbered from the first.

#### GPU nodes

The `gpu` class exposes the render node a container draws through, the DRM card
node, and the Adreno KGSL node when the kernel provides one — some downstream
kernels expose `/dev/kgsl-3d0` instead of routing everything through DRM. A
board without it simply gets the render and card nodes.

Each node is available under its own device name, and `gpu:all` hands over the
whole stack at once. The render nodes are named after the nodes themselves
(`renderD128`), while their catch-all is `render:all`, named after the node class
rather than the `renderD` prefix the nodes are spelled with:

```shell
# docker run --device qualcomm.com/gpu=gpu:all --rm -it mycontainer
```

Note that the GPU nodes frequently span two groups — the render node belongs to
`render` while the card node belongs to `video` — which is handled per node, and
each device grants only the groups of the nodes it hands over, so asking for
`renderD128` does not join the `card0` group; see
[Group access](#group-access).

#### Socket-backed classes

`camera`, `audio` and `display` pass through no device node at all. The
container reaches the host camera server, sound server and compositor over a
unix socket, so the socket is the whole resource: the mount rides on the device
entry, and requesting `linux.org/audio=audio` is what bind-mounts it.

Each socket is bind-mounted `nosuid,noexec,rw,bind` — read-write because a
socket is useless to a client that cannot write to it.

##### The container environment

The `audio` and `display` devices emit the variables a client needs to find the
socket that was mounted, so a stock image connects with no extra configuration
on the `docker run` command line:

| Variable | Named by |
|----------|----------|
| `PULSE_SERVER` | the device mounting a single `pulse/native` socket |
| `PIPEWIRE_REMOTE` | the device mounting a single `pipewire-*` socket |
| `WAYLAND_DISPLAY` | the device mounting a single `wayland-*` socket |
| `XDG_RUNTIME_DIR` | every device that names one of the above, **and `<class>:all`** |

The first three name one socket each, so only a device that hands over one
socket carries them; `<class>:all` hands over every socket of its class and
carries `XDG_RUNTIME_DIR` alone.

**The variables are on the devices, not on the spec.** Each is carried by the
device that mounts the socket it names, and the value carries that socket's
index — the same one the device name carries — so asking for one device is what
points the container at its own socket:

| Device | Variables |
|--------|-----------|
| `display0` | `WAYLAND_DISPLAY=wayland-0`, `XDG_RUNTIME_DIR=/run` |
| `display1` | `WAYLAND_DISPLAY=wayland-1`, `XDG_RUNTIME_DIR=/run` |
| `audio0` | `PULSE_SERVER=unix:/run/pulse/native`, `XDG_RUNTIME_DIR=/run` |
| `audio1` | `PIPEWIRE_REMOTE=/run/pipewire/pipewire-0`, `XDG_RUNTIME_DIR=/run` |
| `display:all` | `XDG_RUNTIME_DIR=/run` |
| `audio:all` | `XDG_RUNTIME_DIR=/run` |

No spec carries a top-level `containerEdits.env` at all, so a container is
never told about a session's socket it was not handed: a variable and the mount
it points at arrive together or not at all.

**`<class>:all` names no socket.** It hands over every socket of its class, and
each of these variables holds one value — so a variable on it could only name
one of the sockets it mounts and say nothing about the rest. The one it named
would be the lowest session's rather than the one the container wants, with
nothing on the device to say a choice had been made at all, so a container given
three Wayland sessions and told `WAYLAND_DISPLAY=wayland-0` would read that as
the display to use.

So `<class>:all` mounts them and leaves the choice to whoever asked for all of
them: either set the variable on the `docker run` command line, or ask for the
per-socket device instead, which names its own.

`XDG_RUNTIME_DIR` stays on it, being the one variable that is not a choice
between the sockets — it is the directory all of them were mounted in, the same
value whichever is used, and a client resolving a relative name still needs it
to land on the mount.

```console
# Hands over every display, names none: pick one on the command line
# docker run --device linux.org/display=display:all -e WAYLAND_DISPLAY=wayland-1 ...

# Hands over one display and names it
# docker run --device linux.org/display=display1 ...
```

The value is derived from the container path the socket was mounted at, which
is the path the spec hands over, numbered or suffixed as it was mounted:

```
PULSE_SERVER=unix:/run/pulse/native
PIPEWIRE_REMOTE=/run/pipewire/pipewire-0
WAYLAND_DISPLAY=wayland-0
XDG_RUNTIME_DIR=/run
```

`WAYLAND_DISPLAY` carries the mounted socket's basename and `XDG_RUNTIME_DIR`
the directory it was mounted in; a Wayland client resolves the one against the
other, so the two together name exactly the mounted socket. The basename is the
container-side one, which is numbered from zero, so the first display of the
host is `wayland-0` whatever its compositor called it.

**A value already set in the generator's environment takes priority** over the
derived one, for a target whose servers listen somewhere this does not expect.
Such a value is the host's answer for the whole run, so every device naming
that variable carries it rather than deriving one per socket.

A variable is only emitted for a socket that is actually there: a host running
PulseAudio and no PipeWire gets no `PIPEWIRE_REMOTE`. The camera socket is named
by no variable, so its device carries none — not even `XDG_RUNTIME_DIR` — and no
other class sets one.

##### Where the sockets are looked for

Each class is searched for system-wide under `/run` first and in the per-user
runtime directory second, and **the first pattern that matches anything wins**:

| Class | System-wide | Per-user fallback |
|-------|-------------|-------------------|
| `camera` | `/run/cam_server/le_camera_socket` | — |
| `audio` | `/run/pulse/native` | `/run/user/*/pulse/native` |
| `audio` | `/run/pipewire/pipewire-*` | `/run/user/*/pipewire-*` |
| `display` | `/run/wayland-*` | `/run/user/*/wayland-*` |

PulseAudio and PipeWire are separate groups, so a host running both contributes
both; the preference is within a group, not across them. The runtime directory
is globbed rather than pinned to uid 1000, so a target running these servers
under a different user is still picked up.

A class whose server is not running is skipped, exactly as a class whose device
nodes are absent is. A `<socket>.lock` file beside a Wayland socket and
PipeWire's `<socket>-manager` are dropped before a pattern counts as matched, so
a runtime directory holding nothing but a leftover lock file is not taken for a
running compositor.

##### Where the sockets are mounted

Inside the container every socket appears at its system-wide location under
`/run`, the path a client is pointed at. A socket the host keeps in a per-user
runtime directory is lifted up to that path, so the host uid never appears
inside the container:

| Host path | Container path |
|-----------|----------------|
| `/run/pulse/native` | `/run/pulse/native` |
| `/run/user/1000/pulse/native` | `/run/pulse/native` |
| `/run/cam_server/le_camera_socket` | `/run/cam_server/le_camera_socket` |

`/run/user/<uid>` cannot be handed over wholesale instead: mounting it on `/run`
would shadow the container's own `/run`.

##### The numbered sockets

The Wayland and PipeWire sockets are **numbered afresh on the container side**
rather than keeping the name the host gave them. The first socket of each kind
passed through is mounted at `-0`, the next at `-1`, and so on:

| Host path | Container path |
|-----------|----------------|
| `/run/user/1000/wayland-0` | `/run/wayland-0` |
| `/run/user/1000/wayland-1` | `/run/wayland-1` |
| `/run/user/1001/wayland-0` | `/run/wayland-2` |
| `/run/user/1001/wayland-1` | `/run/wayland-3` |
| `/run/user/1002/wayland-0` | `/run/wayland-4` |
| `/run/user/1002/wayland-1` | `/run/wayland-5` |
| `/run/user/1000/pipewire-0` | `/run/pipewire/pipewire-0` |
| `/run/user/1001/pipewire-0` | `/run/pipewire/pipewire-1` |
| `/run/user/1002/pipewire-0` | `/run/pipewire/pipewire-2` |
| `/run/user/1003/pipewire-0` | `/run/pipewire/pipewire-3` |
| `/run/user/1004/pipewire-0` | `/run/pipewire/pipewire-4` |

The number each server gave its own socket is not something the container can
know or has reason to care about. A host with two sessions runs two compositors
that both called their first socket `wayland-0`, and two PipeWire instances that
both called theirs `pipewire-0`; a host whose compositor started on `wayland-1`
has no `wayland-0` at all. Numbering from zero gives the container a dense
sequence either way, so `wayland-0` and `pipewire-0` always name a socket that is
actually mounted and the *n*th of each on the host is always `<name>-<n-1>`
inside.

> **Note:** the container path therefore does not mirror the host basename. On a
> host serving only `/run/user/1000/wayland-1`, that socket is `wayland-0`
> inside the container.

The order is the same one the device names follow: a socket served system-wide
from `/run` belongs to no session and comes first, then the sessions lowest uid
first. The mount's `hostPath` is what says which session a socket came from; the
container-side number is a position in the spec.

##### The PulseAudio socket is suffixed instead

`pulse/native` has no number in it to renumber — `native` is a constant, and the
uid was all that told two sessions apart — so the sessions after the first are
suffixed rather than shadowing it:

| Host path | Container path |
|-----------|----------------|
| `/run/user/1000/pulse/native` | `/run/pulse/native` |
| `/run/user/1001/pulse/native` | `/run/pulse/native-1` |
| `/run/user/1002/pulse/native` | `/run/pulse/native-2` |
| `/run/user/1003/pulse/native` | `/run/pulse/native-3` |
| `/run/user/1004/pulse/native` | `/run/pulse/native-4` |

No session's socket is lost, none is shadowed, and every one of them still sits
in the directory a client looks in. The unsuffixed path goes to the lowest-uid
session, so it is stable across runs, and a container wanting another asks for
the device mounting it, `audio1`, which names it with
`PULSE_SERVER=unix:/run/pulse/native-1` itself.

The camera socket is neither numbered nor suffixed; a host that manages to serve
one basename twice gets the later mount shadowing the earlier, which is logged.

##### One device per socket

`audio` and `display` **name every socket they pass through as a device of its
own** — `audio0`, `display0` and upwards — because a host can run several of
each, one per session, and a container asking for a display is asking for one of
them, not for every display on the machine.

Each of those devices carries the variables naming its own socket, and grants
the group owning it, which is what makes asking for one of them enough (see
[The container environment](#the-container-environment) and
[Group access](#group-access)): `display1` sets `WAYLAND_DISPLAY=wayland-1`,
joins the group of that session's socket, and says nothing about `wayland-0`.

A class with a single socket, which is every ordinary target, names it after the
class itself, so `linux.org/display=display` is still what a stock image asks
for. `display:all` and `audio:all` carry every socket of the class at once, and
grant every group among them, but name no socket. `camera` has one system-wide
socket and no sessions to tell apart, so the class name is already the name of
the only device there is.

```shell
# docker run --device qualcomm.com/camera=camera --device linux.org/audio=audio \
    --device linux.org/display=display --rm -it mycontainer
```

#### DSP firmware mounts

The three `fastrpc` classes carry bind-mounts for the Hexagon DSP firmware on
top of their device nodes, because those binaries are tightly coupled to what
the in-kernel loader loads; mounting the host's copies keeps the container from
running a mismatched pair. The files the FastRPC client opens are mounted under
**`/usr/lib/dsp/`**, each keeping its per-DSP sub-path and nothing else of where
it was found:

| Class | Globs | Options |
|-------|-------|---------|
| `fastrpc-cdsp` | `cdsp*/fastrpc_shell_*` | `rw` |
| `fastrpc-cdsp` | `cdsp*/libc++.so.1`, `cdsp*/libc++abi.so.1` | `ro` |
| `fastrpc-adsp` | `adsp*/fastrpc_shell_*` | `rw` |
| `fastrpc-adsp` | `adsp*/libc++.so.1`, `adsp*/libc++abi.so.1` | `ro` |
| `fastrpc-gdsp` | `gdsp*/fastrpc_shell_*` | `rw` |
| `fastrpc-gdsp` | `gdsp*/libc++.so.1`, `gdsp*/libc++abi.so.1` | `ro` |

The shell is read-write, as the hand-maintained specs this replaces has it; the
C++ runtime is read-only, being libraries the container loads and never writes.
**Only the files are mounted, no directory of that tree**, so a spec carries the
files its own DSP's client opens and no path of another's. A glob with no match
is skipped, so a board carrying only the unsigned shell gets only that.

The sub-path and basename are preserved, so `fastrpc_shell_3` and
`fastrpc_shell_unsigned_3` both appear under their own name. The `*` after the
DSP name is a wildcard because a multi-DSP target has one firmware directory per
DSP: an SA8775P carries `cdsp/fastrpc_shell_3` alongside
`cdsp1/fastrpc_shell_4`, matching its `/dev/fastrpc-cdsp` and
`/dev/fastrpc-cdsp1` nodes, and both land under their own sub-path of
`/usr/lib/dsp/`.

#### Which board's firmware

The `fastrpc` classes need to know where this board's Hexagon firmware lives.
The directory is resolved three ways, in this order, and the first one that
answers is where the firmware comes from:

1. **The architecture the DSP reports.** A `FASTRPC_IOCTL_GET_DSP_INFO` query on
   the class's device node returns the Hexagon architecture version, so
   `/usr/share/hexagon-dsp/hexagon/v<version>/dsp` is the tree built for it.
   This is the DSP's own answer and needs no table.
2. **The board configuration.** The hexagon-dsp packaging installs a YAML file
   per board family in `/usr/share/qcom/conf.d` or
   `/usr/share/hexagon-dsp/conf.d` naming a `DSP_LIBRARY_PATH` per devicetree
   model:

   ```yaml
   machines:
     Qualcomm Technologies, Inc. Robotics RB3gen2:
       DSP_LIBRARY_PATH: qcm6490/Thundercomm/RB3gen2/dsp
   ```

   The model read off the devicetree picks the entry, and the path resolved
   against the directory holding that `conf.d` is the firmware directory —
   `/usr/share/qcom/qcm6490/Thundercomm/RB3gen2/dsp` for the entry above.
   Parsed with `yaml.safe_load()`: it is a board description to read, not code
   to run. No SoC id table and no per-board path is compiled into the
   generator, so nothing here can go stale against the image.
3. **The host's own symlinks.** An image carrying no configuration has the
   symlinks the rpcd services leave in `/usr/lib/dsp` resolved instead, which
   leads back to the directory they picked.

**A host where none of the three answers gets no firmware mounts** and nothing
is guessed at: searching for a directory nothing pointed at would mean, on an
image built for a family of targets, finding another board's — and firmware
built for a different SoC is worse than none.

The architecture query is fault tolerant. A node that is present but refuses to
open — `EBUSY` or `ENODEV` while the DSP is still coming up, which is when the
boot-time service runs, or `EACCES` for a run that is not root — reports no
architecture instead of raising, so one unopenable DSP node cannot abort the run
and cost every other class its spec.

#### DMA heap names

A target can expose the system heap under the plain name, the vendor-qualified
devicetree spelling, or both:

| Host node | Device name |
|-----------|-------------|
| `/dev/dma_heap/system` | `dmaheap-system` |
| `/dev/dma_heap/qcom,system` | `dmaheap-system-qcom` |

A node whose name is qualified with a vendor is named after that vendor, so the
device says which heap it is. A positional name (`dmaheap-system0`) would not,
and would move as soon as a node appears or goes away. The plain node keeps the
bare `dmaheap-system` name whether or not the vendor one is there beside it,
and `dmaheap-system:all` hands over every heap found.

### Group access

A generated `deviceNodes` entry is the path, the node's group and the mode to
create it with:

```json
          {
            "path": "/dev/dma_heap/system",
            "gid": 1000,
            "fileMode": 432
          }
```

The `gid` is the group that owns the node on this board, so the node the runtime
creates inside the container belongs to the group the container is being put
into. It is named per node, because one class can span several groups.

`fileMode` is **432, which is octal 0660** — `rw-rw----`. JSON has no octal
literal and the runtimes parse these files as strict JSON, so the mode is
written as the decimal number a mode really is; `0660` in the file would not
parse at all. The group bits are the point: the container user opens the node as
a member of the group named next to it, so a mode without them would hand the
container a node it still could not open. Nothing is granted to others.

Both fields describe the node the runtime creates **inside the container**, not
the host node they were resolved from. The host's nodes keep their own ownership
and mode — the generator reads the group and changes nothing. The type and
major/minor the runtime still fills in from the host node, and no `uid` is
named: the group is what access is expressed through, and naming an owner would
hand the node to a user the spec has no business choosing.

A container reaches the device nodes and sockets a spec hands it by being put
into the groups that own them. That is `containerEdits.additionalGids`: the
groups owning the host paths, added to the container's supplementary groups and
nothing else — no group is picked for the container, which is also what makes
`--gid` a replacement rather than an addition.

**The groups are on the devices, not on the spec.** Each device grants the
groups owning the paths *it* hands over, so a container joins the groups of what
it asked for:

```json
    {
      "name": "card0",
      "containerEdits": {
        "deviceNodes": [
          { "path": "/dev/dri/card0", "gid": 44, "fileMode": 432 }
        ],
        "additionalGids": [ 44 ]
      }
    }
```

CDI allows `additionalGids` on any `containerEdits`, the spec's own or a single
device's, and the device is where it belongs. The spec level applies to every
device in the file, so a grant there would put every container into every group
the class spans whatever it asked for: a request for `renderD128` would also
join the group of the `card0` beside it — a group the container was handed no
path for. A device grants one group, or the groups of the several paths it hands
over, and no more.

No spec carries a top-level `containerEdits.additionalGids` at all.

Access is expressed entirely within the CDI spec. The generated files carry no
`hooks`, so nothing of the generator's runs on the host at container start, and
the permissions of the host device nodes are never changed.

The group is read from the host path, because that is the group the driver and
its udev rules actually hand the device to, and it varies per board — a render
node is `render` on one target and the container user's primary group on
another. Reading it keeps the spec matched to the hardware it was generated on
instead of a compiled-in guess. The generator only reads the group; it does not
change it.

The group is resolved **per path**, not per class, because one class can span
several groups on a single board — a target may expose `/dev/video32` in `video`
while a node alongside it belongs to a vendor group:

```
INFO: Groups for 'v4l2' nodes: 44 (30 node(s)), 1002 (2 node(s))
```

Each device then grants the groups of its own paths. A per-node device grants
the one group owning its node, and a catch-all, which does hand over the lot,
grants every group among them:

| Device | Hands over | `additionalGids` |
|--------|------------|------------------|
| `renderD128` | `/dev/dri/renderD128` (group 110) | `[ 110 ]` |
| `card0` | `/dev/dri/card0` (group 44) | `[ 44 ]` |
| `kgsl-3d0` | `/dev/kgsl-3d0` (group 110) | `[ 110 ]` |
| `render:all` | every render node | `[ 110 ]` |
| `gpu:all` | every node of the class | `[ 44, 110 ]` |

Granting only the most common group on a device handing over several paths would
leave exactly the paths that differ unreachable inside the container. Granting
anything *beyond* the device's own paths is not done either — a device lists what
owns the paths it hands over and no `gid` chosen for the container.

For the socket-backed classes the group is read from the socket rather than a
device node, and a per-socket device grants that session's group alone:

| Device | Hands over | `additionalGids` |
|--------|------------|------------------|
| `display0` | session 1000's Wayland socket | `[ 1000 ]` |
| `display1` | session 1001's Wayland socket | `[ 1001 ]` |
| `display:all` | both sockets | `[ 1000, 1001 ]` |

A socket is passed through as a mount, and a mount carries no `gid` or
`fileMode` of its own the way a `deviceNodes` entry does — the container opens
the socket with the host's permissions still on it, so joining its group is the
only way in. Everything else is identical.

A container whose user needs one of those groups as a supplementary group gets
it from the spec; one that needs some other group is given it on the `docker
run` command line, which is where a choice about the container's own identity
belongs.

#### When there is no group to read

**There is no fallback.** The group read off the host path is the only thing a
`gid` comes from, so a path that has none to read names none:

| The path | What the spec says |
|----------|--------------------|
| could not be `stat()`ed — it vanished between the glob and the `stat` | no `gid` on the entry, nothing granted by the devices handing it over |
| is owned by group `root` | no `gid` on the entry, nothing granted by the devices handing it over |
| is owned by any other group | that group, on the entry and in the `additionalGids` of every device handing it over |

A `root:root` node is passed over because it has no group to join in the first
place, and the runtime drops a `0` entry from `additionalGids`, so honouring it
would grant an unprivileged container nothing.

Nothing is substituted in either case — no group name looked up for the class,
no number compiled into the generator. A device names the groups owning the
paths it hands over and no group picked for the container, and no number would be the
right one to pick anyway: `1000` is the container user's primary group under
qualcomm-linux (user `weston`) but not under every image, Debian/Ubuntu having
user `ubuntu` at uid 1000 with primary gid 1001. The nodes a working target
exposes carry a group of their own, which is the number that is actually right
for the board, and it is logged under `-vv` when there is none:

```
DEBUG: Cannot stat /dev/video0 for its group, naming none: [Errno 2] No such file or directory
DEBUG: /dev/dma_heap/system is owned by group root, naming no group for it
```

> **Note:** a node the host leaves `root:root` is therefore reachable only by a
> container running as root. There is no group to grant for it, and the node the
> runtime creates inside the container is `rw-rw----` with no `gid` named. Pass
> `--gid` if such a node has to be reached by an unprivileged container user.

Override the resolution for all classes at once:

```shell
# qualcomm-cdi-generator.py --gid 1000
```

`--gid` replaces the group read from the host paths for every path and class,
so every device grants exactly that one group, and it is what names a group on a
path that has none of its own. It has to be 1 or higher: gid 0 is root, which
`additionalGids` drops and the runtime skips, so `--gid 0` would replace the
host groups with nothing at all and is refused:

```shell
# qualcomm-cdi-generator.py --gid 0
qualcomm-cdi-generator.py: error: argument -g/--gid: 0 is not a gid that can be granted; it must be 1 or higher
```

> **Note:** `additionalGids` is defined from CDI 0.7.0 on, which the generated
> specs declare, so the container runtime has to understand that version. See
> [Requirements](#requirements) for the Podman and Docker versions this was
> checked against.

### Example session

Captured on a board with no `gdsp` nodes, so there is no `fastrpc-gdsp` file. A
run also logs the `DSP_LIBRARY_PATH` it read, the architecture each DSP
reported, the directory each `fastrpc` class resolved its firmware from and
every file it mounted out of it; those lines are elided below, after the
configuration directory — see [Which board's firmware](#which-boards-firmware)
and [DSP firmware mounts](#dsp-firmware-mounts).

```shell
(cdi) root@ventunoq:~# qualcomm-cdi-generator.py -v
INFO: Starting Qualcomm CDI generation
INFO: Config: destdir=/, cdifilename=qualcomm.json, dry_run=False
INFO: Groups to grant: from the host device nodes and sockets
INFO: Found 1 nodes for pattern /dev/dri/renderD*
INFO: Found 1 nodes for pattern /dev/dri/card*
INFO: Found 1 nodes for pattern /dev/kgsl-3d*
INFO: Groups for 'gpu' nodes: 44 (1 path(s)), 110 (2 path(s))
INFO: Generating CDI entries for 'renderD' with 1 node(s)
INFO: Generating CDI entries for 'render' with 1 node(s)
INFO: Generating CDI entries for 'card' with 1 node(s)
INFO: Generating CDI entries for 'kgsl-3d' with 1 node(s)
INFO: Generating CDI entries for 'gpu' with 3 node(s)
INFO: Found 30 nodes for pattern /dev/video*
INFO: Group for 'v4l2' nodes: 44
INFO: Generating CDI entries for 'video' with 30 node(s)
INFO: Found camera socket: /run/cam_server/le_camera_socket
INFO: Group for 'camera' sockets: 1002
INFO: Generating CDI entries for 'camera' with 1 socket(s)
INFO: Found audio socket: /run/user/1000/pulse/native
INFO: Group for 'audio' sockets: 29
INFO: Generating CDI entries for 'audio' with 1 socket(s)
INFO: Found display socket: /run/user/1000/wayland-0
INFO: Group for 'display' sockets: 1000
INFO: Generating CDI entries for 'display' with 1 socket(s)
INFO: Found 1 nodes for pattern /dev/dma_heap/*system
INFO: Group for 'dmaheap' nodes: 1000
INFO: Generating CDI entries for 'dmaheap-system' with 1 node(s)
INFO: Found 1 nodes for pattern /dev/fastrpc-cdsp
INFO: Found 0 nodes for pattern /dev/fastrpc-cdsp[0-9]
INFO: Group for 'fastrpc-cdsp' nodes: 1000
INFO: Generating CDI entries for 'fastrpc-cdsp' with 1 node(s)
INFO: Found 1 nodes for pattern /dev/fastrpc-adsp
INFO: Found 0 nodes for pattern /dev/fastrpc-adsp[0-9]
INFO: Group for 'fastrpc-adsp' nodes: 1000
INFO: Generating CDI entries for 'fastrpc-adsp' with 1 node(s)
INFO: Found 0 nodes for pattern /dev/fastrpc-gdsp[0-9]
INFO: Wrote CDI JSON: /run/cdi/qualcomm-gpu.json
INFO: Wrote CDI JSON: /run/cdi/linux-v4l2.json
INFO: Wrote CDI JSON: /run/cdi/qualcomm-camera.json
INFO: Wrote CDI JSON: /run/cdi/linux-audio.json
INFO: Wrote CDI JSON: /run/cdi/linux-display.json
INFO: Wrote CDI JSON: /run/cdi/qualcomm-dmaheap.json
INFO: Wrote CDI JSON: /run/cdi/qualcomm-fastrpc-adsp.json
INFO: Wrote CDI JSON: /run/cdi/qualcomm-fastrpc-cdsp.json
INFO: Completed Qualcomm CDI generation
(cdi) root@ventunoq:~# docker info
[...]
Server:
 CDI spec directories:
  /etc/cdi
  /var/run/cdi
 Discovered Devices:
  cdi: linux.org/audio=audio
  cdi: linux.org/audio=audio:all
  cdi: linux.org/display=display
  cdi: linux.org/display=display:all
  cdi: qualcomm.com/camera=camera
  cdi: qualcomm.com/camera=camera:all
  cdi: qualcomm.com/dmaheap=dmaheap-system
  cdi: qualcomm.com/dmaheap=dmaheap-system:all
  cdi: qualcomm.com/fastrpc-adsp=fastrpc-adsp
  cdi: qualcomm.com/fastrpc-adsp=fastrpc-adsp:all
  cdi: qualcomm.com/fastrpc-cdsp=fastrpc-cdsp
  cdi: qualcomm.com/fastrpc-cdsp=fastrpc-cdsp:all
  cdi: qualcomm.com/gpu=card0
  cdi: qualcomm.com/gpu=gpu:all
  cdi: qualcomm.com/gpu=kgsl-3d0
  cdi: qualcomm.com/gpu=render:all
  cdi: qualcomm.com/gpu=renderD128
  cdi: linux.org/v4l2=video0
  cdi: linux.org/v4l2=video1
  cdi: linux.org/v4l2=video10
  cdi: linux.org/v4l2=video11
  cdi: linux.org/v4l2=video12
  cdi: linux.org/v4l2=video13
  cdi: linux.org/v4l2=video14
  cdi: linux.org/v4l2=video15
  cdi: linux.org/v4l2=video16
  cdi: linux.org/v4l2=video17
  cdi: linux.org/v4l2=video18
  cdi: linux.org/v4l2=video19
  cdi: linux.org/v4l2=video2
  cdi: linux.org/v4l2=video20
  cdi: linux.org/v4l2=video21
  cdi: linux.org/v4l2=video22
  cdi: linux.org/v4l2=video23
  cdi: linux.org/v4l2=video24
  cdi: linux.org/v4l2=video25
  cdi: linux.org/v4l2=video26
  cdi: linux.org/v4l2=video27
  cdi: linux.org/v4l2=video28
  cdi: linux.org/v4l2=video29
  cdi: linux.org/v4l2=video3
  cdi: linux.org/v4l2=video4
  cdi: linux.org/v4l2=video5
  cdi: linux.org/v4l2=video6
  cdi: linux.org/v4l2=video7
  cdi: linux.org/v4l2=video8
  cdi: linux.org/v4l2=video9
  cdi: linux.org/v4l2=video:all
[...]
(cdi) root@ventunoq:~# cdi classes
CDI device classes found:
  0. audio (1 vendors: linux.org)
  1. camera (1 vendors: qualcomm.com)
  2. display (1 vendors: linux.org)
  3. dmaheap (1 vendors: qualcomm.com)
  4. fastrpc-adsp (1 vendors: qualcomm.com)
  5. fastrpc-cdsp (1 vendors: qualcomm.com)
  6. gpu (1 vendors: qualcomm.com)
  7. v4l2 (1 vendors: linux.org)
(cdi) root@ventunoq:~# cdi devices
CDI devices found:
  0. linux.org/v4l2=video0
  1. linux.org/v4l2=video1
  2. linux.org/v4l2=video10
  3. linux.org/v4l2=video11
  4. linux.org/v4l2=video12
  5. linux.org/v4l2=video13
  6. linux.org/v4l2=video14
  7. linux.org/v4l2=video15
  8. linux.org/v4l2=video16
  9. linux.org/v4l2=video17
  10. linux.org/v4l2=video18
  11. linux.org/v4l2=video19
  12. linux.org/v4l2=video2
  13. linux.org/v4l2=video20
  14. linux.org/v4l2=video21
  15. linux.org/v4l2=video22
  16. linux.org/v4l2=video23
  17. linux.org/v4l2=video24
  18. linux.org/v4l2=video25
  19. linux.org/v4l2=video26
  20. linux.org/v4l2=video27
  21. linux.org/v4l2=video28
  22. linux.org/v4l2=video29
  23. linux.org/v4l2=video3
  24. linux.org/v4l2=video4
  25. linux.org/v4l2=video5
  26. linux.org/v4l2=video6
  27. linux.org/v4l2=video7
  28. linux.org/v4l2=video8
  29. linux.org/v4l2=video9
  30. linux.org/v4l2=video:all
  31. qualcomm.com/dmaheap=dmaheap-system
  32. qualcomm.com/dmaheap=dmaheap-system:all
  33. qualcomm.com/fastrpc-adsp=fastrpc-adsp
  34. qualcomm.com/fastrpc-adsp=fastrpc-adsp:all
  35. qualcomm.com/fastrpc-cdsp=fastrpc-cdsp
  36. qualcomm.com/fastrpc-cdsp=fastrpc-cdsp:all
  37. qualcomm.com/gpu=card0
  38. qualcomm.com/gpu=gpu:all
  39. qualcomm.com/gpu=kgsl-3d0
  40. qualcomm.com/gpu=render:all
  41. qualcomm.com/gpu=renderD128
```

You can then pass one or more of the above entries to the runtime:
```shell
(cdi) root@ventunoq:~# docker run --network host --device qualcomm.com/gpu=renderD128 --device=qualcomm.com/fastrpc-cdsp=fastrpc-cdsp:all --rm -it aiml-container:latest /bin/bash
```
When using a CDI device of the `audio` or `display` class, the container automatically gets the variables that name the mounted socket (see [The container environment](#the-container-environment)):

```shell
(cdi) root@ventunoq:~# docker run --network host --device linux.org/display=display --device linux.org/audio=audio --rm -it mycontainer /bin/bash
root@container:/# env | grep -E 'WAYLAND|PULSE|XDG'
WAYLAND_DISPLAY=wayland-0
XDG_RUNTIME_DIR=/run
PULSE_SERVER=unix:/run/pulse/native
```

Those are the devices that hand over one socket each. `display:all` and
`audio:all` mount every socket of their class and name none of them, so a
container asking for one of those gets `XDG_RUNTIME_DIR` and picks its socket
itself (see [The container environment](#the-container-environment)).

To generate only the fastrpc classes. Note that a scoped run probes only the
classes it was asked for — the GPU, video and heap nodes are not looked at:
```shell
(cdi) root@ventunoq:~# qualcomm-cdi-generator.py --classes fastrpc-cdsp,fastrpc-adsp -v
INFO: Starting Qualcomm CDI generation
INFO: Config: destdir=/, cdifilename=qualcomm.json, dry_run=False
INFO: Groups to grant: from the host device nodes and sockets
INFO: Found 1 nodes for pattern /dev/fastrpc-cdsp
INFO: Found 0 nodes for pattern /dev/fastrpc-cdsp[0-9]
INFO: Group for 'fastrpc-cdsp' nodes: 1000
INFO: Generating CDI entries for 'fastrpc-cdsp' with 1 node(s)
INFO: Found 1 nodes for pattern /dev/fastrpc-adsp
INFO: Found 0 nodes for pattern /dev/fastrpc-adsp[0-9]
INFO: Group for 'fastrpc-adsp' nodes: 1000
INFO: Generating CDI entries for 'fastrpc-adsp' with 1 node(s)
INFO: Wrote CDI JSON: /run/cdi/qualcomm-fastrpc-adsp.json
INFO: Wrote CDI JSON: /run/cdi/qualcomm-fastrpc-cdsp.json
INFO: Completed Qualcomm CDI generation
```

### CDI file structure

The tool writes one JSON file per device class. A `deviceNodes` entry is the node's path, its owning group as `gid` and a `fileMode` of 432 (octal 0660), and every device grants the groups of its own paths through `additionalGids`; see [Group access](#group-access). Each file has a `kind` of `<vendor>/<class>` and is named after that vendor — `qualcomm-gpu.json` holds `qualcomm.com/gpu` and `linux-v4l2.json` holds `linux.org/v4l2` — so a kind is readable off the file holding it. The `fastrpc` files additionally include bind-mounts for the individual Hexagon firmware files their own DSP's FastRPC client opens, presented under `/usr/lib/dsp/` and taken from the board directory the hexagon-dsp configuration names (see [DSP firmware mounts](#dsp-firmware-mounts)), since those binaries are tightly coupled to the in-kernel firmware loader.

#### Vendor namespaces

A `kind` names the vendor whose interface the class is, and one of them is
nobody's in particular: `v4l2` is the kernel's own video interface, and nothing
about the spec describing it is Qualcomm specific — the same spec describes the
same nodes on any Linux host. It is therefore emitted as `linux.org/v4l2` and
written to `linux-v4l2.json`, beside the `qualcomm-*.json` of the hardware
classes, and a container asks for it as `--device linux.org/v4l2=video0`.

`--cdifilename` sets the base name of the Qualcomm specs and renames those with
it; a spec in another namespace follows its own vendor instead. The option is a
base name for one vendor, not a prefix for every kind.

Each `containerEdits` field is emitted only when it has something in it, so a
class that mounts nothing and grants no group carries no `containerEdits` at all
rather than an empty one, and a device whose socket names no variable carries no
`env`. A spec never carries `env` of its own: the variables are on the devices
(see [The container environment](#the-container-environment)).

#### The generated-file note

JSON has no comment syntax, so the "this file was generated" header rides in the
spec's own `annotations` map, emitted between `kind` and `devices` where the
comment would have gone:

```json
  "annotations": {
    "qualcomm.com/generated-by": "qualcomm-cdi-generator",
    "qualcomm.com/generated-note": "This file is generated from the devices discovered on this host. ..."
  },
```

The keys are qualified with the vendor so they read like the `kind` they sit next
to and cannot collide with another tool's metadata on the same spec. CDI defines
`annotations` as specific to itself and not affecting container metadata, so the
note describes the file to whoever reads it and never reaches the workload.

Only fields the CDI `Spec` struct declares may be emitted. The runtimes
unmarshal these files with unknown fields disallowed and reject the whole spec on
the first key they do not recognise, which costs the container every device in
that class. That is why the note goes here rather than in a field of our own.

No timestamp or hostname is recorded, so two runs that probe the same devices
produce byte-identical files and a diff after an upgrade or a hardware change
shows only what actually changed.

#### How the files are written

Each spec is written to a `.tmp` file in the same directory and moved onto its
final name with `os.replace()`, which is atomic within a filesystem. A runtime
watching `/run/cdi` therefore sees the previous spec or the new one and never a
half-written file. The rename is followed by an `fsync()` of the directory, so a
boot-time run survives a power cut with the directory entry intact.

The files are written formatted — two-space indentation, one trailing newline —
so they can be read and diffed in place on target when a board does not expose
what was expected. Runtimes parse this identically to a compact spec.

A class whose devices have gone away has its spec **removed** rather than left
behind advertising devices that are not there. Only a file carrying this tool's
own `generated-by` annotation is removed, so a spec dropped into `/run/cdi` by
hand or by another generator is left alone even when its name is one this tool
would write, and nothing is removed under `--dry-run`. A class left out of
`--classes` is neither written nor removed: a run scoped to one class cannot
clear the specs another run generated.

Example `qualcomm-gpu.json` (the `annotations` map is omitted here for brevity;
every generated file carries it):
```json
{
  "cdiVersion": "0.7.0",
  "kind": "qualcomm.com/gpu",
  "devices": [
    {
      "name": "renderD128",
      "containerEdits": {
        "deviceNodes": [
          { "path": "/dev/dri/renderD128", "gid": 110, "fileMode": 432 }
        ],
        "additionalGids": [ 110 ]
      }
    },
    {
      "name": "render:all",
      "containerEdits": {
        "deviceNodes": [
          { "path": "/dev/dri/renderD128", "gid": 110, "fileMode": 432 }
        ],
        "additionalGids": [ 110 ]
      }
    },
    {
      "name": "card0",
      "containerEdits": {
        "deviceNodes": [
          { "path": "/dev/dri/card0", "gid": 44, "fileMode": 432 }
        ],
        "additionalGids": [ 44 ]
      }
    },
    {
      "name": "kgsl-3d0",
      "containerEdits": {
        "deviceNodes": [
          { "path": "/dev/kgsl-3d0", "gid": 110, "fileMode": 432 }
        ],
        "additionalGids": [ 110 ]
      }
    },
    {
      "name": "gpu:all",
      "containerEdits": {
        "deviceNodes": [
          { "path": "/dev/dri/card0", "gid": 44, "fileMode": 432 },
          { "path": "/dev/dri/renderD128", "gid": 110, "fileMode": 432 },
          { "path": "/dev/kgsl-3d0", "gid": 110, "fileMode": 432 }
        ],
        "additionalGids": [ 44, 110 ]
      }
    }
  ]
}
```

The short arrays are folded onto one line above for brevity; the generator puts
each element on its own line.

There is no top-level `containerEdits` here at all: every group is on the device
whose paths it owns, so `card0` grants 44 and `renderD128` grants 110, while
`gpu:all`, which hands over both, grants both. The `fastrpc` files are the one
place a spec-level `containerEdits` appears, carrying the DSP firmware mounts,
which belong to every device of the class rather than to one of them.

Access is expressed by `additionalGids` and the `gid` on each node alone (see
[Group access](#group-access)); there are no `hooks` in any generated file.

## Validating generated CDI files

The generated JSON files follow the [CNCF Container Device Interface
specification](https://github.com/cncf-tags/container-device-interface), whose
`cdi` command-line tool can validate spec files against the CDI JSON schema.

Point `cdi validate` at a directory of spec files with `--spec-dirs` (it
scans `/etc/cdi` and `/var/run/cdi` by default) and it exits non-zero on any
load or schema error. Validation checks only the spec structure — the
referenced device nodes need not exist on the validating machine:

```shell
$ cdi validate --spec-dirs /run/cdi
No CDI Registry errors.
```

## Running the tests

The stand-alone `unittest` suite under [tests/](tests/) exercises the
spec-building helpers and validates generated CDI files with the `cdi` tool.
It needs only the Python standard library; the validation tests additionally
need `cdi`, located via the `CDI_TOOL` environment variable or `PATH` and
skipped when it is not found.

```shell
python3 -m unittest discover -s tests -v
CDI_TOOL=/path/to/cdi python3 -m unittest discover -s tests -v
```

## Continuous Integration

Project CI runs the unit tests, CDI validation, package builds, static checks,
and LAVA job schema checks. Pushes to `main` and the daily hardware workflow
also flash a
[qcom-deb-images](https://github.com/qualcomm-linux/qcom-deb-images) build on
`qrb2210-rb1`, `qcs6490-rb3gen2-vision-kit`, and `glymur-crd` boards in the
shared Foundries.io LAVA lab, then run the generator from the commit under
test.

Image selection uses valid publications from completed trusted `build.yml`
runs on `main`, accepting scheduled and legacy `workflow_run` triggers.
Upstream board-test failures do not disqualify published images. The
three-month freshness limit, successful default image build for the requested
suite, and live immutable publication pointer remain mandatory. Automatic
selection tries older fresh runs when a candidate fails publication validation;
an explicitly requested run must pass without fallback.

See [.github/workflows/Readme.md](.github/workflows/Readme.md) for the
workflow list and [ci/lava-tests/cdi-generate/](ci/lava-tests/cdi-generate/)
for the on-target test assets.

## Development

How to develop new features/fixes for the software. Maybe different than "usage". Also provide details on how to contribute via a [CONTRIBUTING.md file](CONTRIBUTING.md).

## Getting in Contact

How to contact maintainers. E.g. GitHub Issues, GitHub Discussions could be indicated for many cases. However a mail list or list of Maintainer e-mails could be shared for other types of discussions. E.g.

* [Report an Issue on GitHub](../../issues)

## License

*Qualcomm CDI generator* is licensed under the [BSD-3-clause License](https://spdx.org/licenses/BSD-3-Clause.html). See [LICENSE.txt](LICENSE.txt) for the full license text.
