#!/usr/bin/env python3

# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear

# This tool generates Container Device Interface (CDI) specification files as
# defined by the CNCF Container Device Interface project:
#
#   https://github.com/cncf-tags/container-device-interface
#
# The generated JSON files follow the CDI spec format (see the CDI_VERSION
# below) and can be validated with the upstream 'cdi' tool from that project.

# Allow PEP 585/604 annotations (list[str], int | None) on Python 3.8/3.9.
from __future__ import annotations

import fnmatch
import glob
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import logging
import argparse

KNOWN_CLASSES = (
    'gpu',
    'v4l2',
    'camera',
    'audio',
    'display',
    'dmaheap',
    'fastrpc-cdsp',
    'fastrpc-adsp',
    'fastrpc-gdsp',
)

# CDI specification version emitted in every generated spec file. See the CNCF
# Container Device Interface project for the format definition:
# https://github.com/cncf-tags/container-device-interface
#
# 0.7.0 is the minimum version that defines containerEdits.additionalGids, which
# the generated specs rely on to grant access to the group-owned device nodes.
# Emitting it under an older version makes the spec fail validation.
CDI_VERSION = "0.7.0"

# CDI vendor namespaces a generated 'kind' is prefixed with, and the classes
# that are not in the Qualcomm one.
#
# A kind names the vendor whose interface the class is, and three of these are
# nobody's in particular: v4l2 is the kernel's own video interface, and the
# audio and display classes hand over a PulseAudio socket and a Wayland
# socket. Nothing about the three is Qualcomm specific -- the same spec
# describes the same resources on any Linux host running those servers -- so
# they are emitted as linux.org/<class> and the hardware classes as
# qualcomm.com/<class>.
#
# A spec is named on disk after the vendor it is in as well, so the file
# holding a kind says which namespace it came from: linux.org/audio is written
# to linux-audio.json beside the qualcomm.com/gpu in qualcomm-gpu.json (see
# class_vendor() and class_spec_filename()).
CDI_VENDOR = "qualcomm.com"
LINUX_VENDOR = "linux.org"
CLASS_VENDOR = {
    'v4l2':    LINUX_VENDOR,
    'audio':   LINUX_VENDOR,
    'display': LINUX_VENDOR,
}

# Indentation of the generated JSON. The specs are read and diffed by hand when
# a target does not expose what was expected, so they are written formatted
# rather than as one long line. Runtimes parse either form identically.
JSON_INDENT = 2

# The "this file was generated" note carried at the top of every spec.
#
# JSON has no comment syntax, so the note rides in the spec's own 'annotations'
# map, which build_cdi_spec() emits between 'kind' and 'devices' -- the top of
# the file, where the comment would have gone, and the order the CDI Spec struct
# declares. CDI defines the field as specific to itself and not affecting
# container metadata, so the note describes the spec to whoever reads it and
# never reaches the workload.
#
# Only a field the Spec struct declares may be emitted: the runtimes unmarshal
# these files with unknown fields disallowed and reject the whole spec on the
# first key they do not recognise, which costs the container every device in the
# class.
#
# The keys are qualified with the vendor of the spec they sit on, so they read
# like the 'kind' next to them and cannot collide with another tool's metadata
# on the same spec.
#
# No timestamp or hostname is recorded: two runs that probe the same devices
# should produce byte-identical files, so that a diff after an upgrade or a
# hardware change shows only what actually changed.
SPEC_ANNOTATIONS = {
    'generated-by': "qualcomm-cdi-generator",
    'generated-note': "This file is generated from the devices discovered "
                      "on this host. Any manual changes will be overwritten, "
                      "as the file is regenerated from scratch on every "
                      "system boot by the qualcomm-cdi-generator.service",
}

# Host sockets bind-mounted into the container, per device class. These classes
# are not reached through a device node at all: the container talks to a server
# on the host over a unix socket, so the socket is the whole resource and the
# spec carries a mount instead of a deviceNodes entry.
#
# Each class lists one or more glob patterns, tried in order by find_sockets()
# and stopping at the first that matches: a server reachable system-wide under
# /run is preferred, and the per-user runtime directory is the fallback for the
# usual session case. The patterns cover both layouts a Qualcomm target can
# have:
#   * PulseAudio accepts clients on /run/pulse/native when it runs system-wide,
#     otherwise on the per-user runtime socket,
#   * the camera server (qmmf/CamX) listens on /run/cam_server,
#   * the Wayland compositor exposes its socket in /run for a system compositor,
#     otherwise in the user runtime dir.
# The user runtime directory is globbed rather than pinned to uid 1000, so a
# target running these servers under a different user is still picked up.
#
# Inside the container they are all presented under /run, the system-wide
# location a client is pointed at; a socket the host keeps in a per-user
# runtime directory is normalised up to it (see SOCKET_CONTAINER_DIRS and
# SOCKET_RENUMBERED).
#
# A class whose socket is absent is skipped, exactly as a class whose device
# nodes are absent is: the server is not running, so the spec would hand the
# container a path that cannot be connected to.
CLASS_SOCKET_GROUPS = {
    "audio":   (
        ("/run/pulse/native", "/run/user/*/pulse/native"),
        ("/run/pipewire/pipewire-*", "/run/user/*/pipewire-*"),
    ),
    "camera":   (
        ("/run/cam_server/le_camera_socket",),
    ),
    "display":   (
        ("/run/wayland-*", "/run/user/*/wayland-*"),
    ),
}

# Suffixes a class's socket glob can match that must not be mounted. A Wayland
# compositor keeps a '<socket>.lock' lock file next to every socket it serves,
# so '/run/user/*/wayland-*' matches /run/user/1000/wayland-1 and
# /run/user/1000/wayland-1.lock alike, and PipeWire serves a '<socket>-manager'
# socket beside pipewire-0 that is a session manager's interface rather than
# where a client connects.
#
# Mounting the lock file would hand the container a path no client connects to,
# and give it the host compositor's lock to take. These are dropped before a
# pattern counts as matched, so a runtime directory holding nothing but a
# leftover lock file falls through to the next pattern instead of being taken
# for a running compositor.
SOCKET_IGNORE_SUFFIXES = ('.lock','-manager',)

# Mount options for the sockets above. These are read-write: a unix socket is
# useless to a client that cannot write to it.
SOCKET_MOUNT_OPTIONS = ("nosuid", "noexec", "rw", "bind")

# Container-side directory to mount a socket into, keyed by the host pattern
# that matched it. A pattern with no entry here is mounted at its own host
# path.
#
# Every socket is presented to the container at the system-wide location under
# /run, the path a client is pointed at: a PulseAudio client with
# PULSE_SERVER=unix:/run/pulse/native connects to exactly that socket. Nothing
# in the container looks under /run/user/<uid>, and that directory cannot be
# handed over wholesale either, since mounting it on /run would shadow the
# container's own /run.
#
# Only the per-user host layouts need an entry here, to pull the socket up to
# that system-wide path; a host already serving it from /run is mounted at its
# own path by the default. So the table names one direction only: host
# /run/user/1000/pulse/native appears as /run/pulse/native, while host
# /run/pulse/native stays put. The renumbered sockets do not come through here
# at all; their container path is the template's (see SOCKET_RENUMBERED).
#
# The host uid is globbed rather than pinned: the session these sockets belong
# to need not run as uid 1000, and normalising the path away is what keeps the
# host uid out of the container's view.
SOCKET_CONTAINER_DIRS = {
    '/run/user/*/pulse/native': '/run/pulse',
}

# Container-side name of a socket that is renumbered rather than keeping the
# basename the host gave it, keyed by the host patterns the rule covers.
#
# These sockets are numbered afresh on the container side: the first display
# passed through is /run/wayland-0, the next /run/wayland-1 and so on, and the
# first PipeWire socket /run/pipewire/pipewire-0 upwards, in the order
# find_sockets() returned them -- the system-wide socket first, then lowest
# session uid first (see socket_session_order()).
#
# Renumbering rather than carrying the host basename over makes the container
# path independent of how each server numbered its own sockets, which is a
# number the container has no way to know and no reason to care about. A host
# with two sessions runs two compositors that both called their first socket
# wayland-0, and two PipeWire instances that both called theirs pipewire-0; a
# host whose compositor started on wayland-1 has no wayland-0 at all. Either
# way the container sees a dense sequence from zero, so WAYLAND_DISPLAY and
# PIPEWIRE_REMOTE name a socket that is actually mounted and the nth of each
# on the host is always <name>-<n-1> inside.
#
# The PulseAudio socket is not here: its basename is the constant 'native',
# with no number to carry or to replace, so two sessions of it are told apart
# by the suffix instead (see SOCKET_COLLISION_SUFFIXED).
#
# The mount's hostPath is what says which session a socket came from; the
# container-side number is a position in the spec.
SOCKET_RENUMBERED = {
    ('/run/wayland-*', '/run/user/*/wayland-*'): '/run/wayland-%d',
    ('/run/pipewire/pipewire-*',
     '/run/user/*/pipewire-*'): '/run/pipewire/pipewire-%d',
}

# Host patterns whose container path is suffixed when another socket has taken
# it already, rather than shadowing what is mounted there.
#
# This is the PulseAudio socket, whose sessions are told apart by nothing else
# once the remapping has dropped the uid: /run/user/1000/pulse/native and
# /run/user/1001/pulse/native both ask for /run/pulse/native, 'native' being a
# constant with no number in it to renumber. The display and PipeWire sockets
# are not here because they are renumbered and so cannot collide (see
# SOCKET_RENUMBERED), and a socket matching neither -- the camera server's --
# keeps the container path it was given, a host that manages to serve one
# basename twice getting the later mount shadowing the earlier, which is
# logged.
SOCKET_COLLISION_SUFFIXED = (
    '/run/pulse/native',
    '/run/user/*/pulse/native',
)

# Classes whose spec names every socket it passes through as a device of its
# own, ahead of the '<class>:all' device that hands over the lot.
#
# These are the classes a host can have several sockets of, one session's each:
# a target with two users logged in runs two compositors and two sound servers,
# and a container asking for a display is asking for one of them. A single
# device carrying every mount would hand it all of them at once, with the
# socket of a session it has nothing to do with mounted beside the one it draws
# on.
#
# So each socket is named as its own device, 'audio0' and 'display0' upwards in
# the order find_sockets() returned them, which is lowest session uid first;
# the index is a position in the spec and the mount's hostPath is what says
# which session it came from. A class with a single socket names it after the
# class alone, so the plain 'display' or 'audio' a stock image asks for is
# still what the one server there is answers to.
#
# '<class>:all' is emitted either way, carrying every mount for a container
# that does want every server the host runs.
#
# The camera class is not listed: its server has one system-wide socket and no
# sessions to tell apart, so the class name is already the name of the only
# device there is.
SOCKET_PER_MOUNT_CLASSES = ('audio', 'display')

# Variable one mounted socket names itself to its clients with: the
# container-side path pattern it is mounted at, the variable, and the format of
# the value.
#
# A stock image's PulseAudio, PipeWire or Wayland client finds the socket from
# these with no extra configuration on the docker run command line, which is
# the whole point of setting them.
#
# They are carried by the device that mounts the socket they name rather than
# by the spec as a whole, so asking for 'display1' is what sets
# WAYLAND_DISPLAY=wayland-1: a variable and the socket it points at arrive
# together, and a container is never told about a session's socket it was not
# handed.
#
# Each holds one value, so a device handing over several sockets can only name
# one of them and say nothing of the rest. '<class>:all' therefore mounts them
# and names none, leaving the choice to whoever asked for every socket; only
# XDG_RUNTIME_DIR, which is the same for all of them, stays (see
# runtime_dir_only()).
#
# The value is derived from the container path the socket was mounted at -- the
# path the spec hands over, numbered or suffixed as generate_mounts_cdi()
# mounted it -- so it cannot name a socket that is not there.
#
# The patterns are therefore container-side too: these are the normalised /run
# paths and not the per-user ones a host may keep, and '/run/pulse/native*'
# covers the suffixed sessions (native-1 upwards) as well as the first.
#
# PULSE_SERVER takes a 'unix:' scheme and PIPEWIRE_REMOTE the bare path, while
# WAYLAND_DISPLAY takes the basename alone, a Wayland client resolving it
# against XDG_RUNTIME_DIR (see SOCKET_RUNTIME_DIR). The camera socket has no
# entry: no variable names it, its client being given the path by the
# application.
SOCKET_ENV_VARS = (
    ('/run/pulse/native*', 'PULSE_SERVER', 'unix:%(path)s'),
    ('/run/pipewire/pipewire-*', 'PIPEWIRE_REMOTE', '%(path)s'),
    ('/run/wayland-*', 'WAYLAND_DISPLAY', '%(name)s'),
)

# Variable naming the directory the sockets are mounted in, and that directory.
#
# It is carried by every device that names a socket at all, since a client
# resolving a relative socket name -- which is what WAYLAND_DISPLAY is -- lands
# on the mount only if this points at the directory holding it. Every socket is
# presented under /run (see SOCKET_CONTAINER_DIRS), so that is the value.
SOCKET_RUNTIME_DIR_VAR = 'XDG_RUNTIME_DIR'
SOCKET_RUNTIME_DIR = '/run'

def node_gid_map(cdiclass: str, nodes: list[str] | None = None,
                 gid: int | None = None, what: str = "nodes") -> dict[str, int]:
    """Map each device node of one class to the group to grant for it.

    An explicit --gid always wins, for every node. Otherwise each node's group
    is read from the node itself, because that is the group the driver and its
    udev rules actually hand the device to, and it differs per board: a render
    node may be 'render' on one target and the container user's primary group
    on another.

    The group is resolved per node because one class can span several groups on
    a single board: a target may expose /dev/video0 in 'video' while a node
    alongside it belongs to a vendor group. Collapsing those to one gid would
    leave every node outside the winning group unopenable, so each node keeps
    its own and build_cdi_spec() grants the union (see node_additional_gids).

    That read is the only thing a gid comes from. A node that could not be
    stat()ed -- one that disappeared between the glob and the stat -- is left
    out of the map, and so is a node owned by group root: the runtime drops a 0
    additionalGids entry, so a 0 would grant an unprivileged container nothing.
    Either way no group is granted for it.

    Nothing stands in for a group that could not be read. A spec names the
    groups owning the paths it hands over and no group picked for the
    container, and no number would be the right one to pick anyway: 1000 is the
    container user's primary group under qualcomm-linux (user 'weston') but not
    under every image, Debian/Ubuntu having user 'ubuntu' at uid 1000 with
    primary gid 1001. A container that needs a group the host paths do not name
    is given it on the command line, where a choice about its own identity
    belongs, or by --gid here.

    what names the paths in the log lines; the socket-backed classes pass
    'sockets' since they have no device node to speak of.
    """
    gidmap = {}
    for node in sorted(nodes or []):
        if gid is not None:
            gidmap[node] = gid
            continue
        try:
            nodegid = os.stat(node).st_gid
        except OSError as err:
            logging.debug("Cannot stat %s for its group, naming none: %s",
                          node, err)
            continue
        if not nodegid:
            logging.debug("%s is owned by group root, naming no group for it",
                          node)
            continue
        gidmap[node] = nodegid
    bygid = {}
    for node, nodegid in gidmap.items():
        bygid.setdefault(nodegid, []).append(node)
    if len(bygid) > 1:
        logging.info("Groups for '%s' %s: %s", cdiclass, what,
                     ", ".join("%d (%d path(s))" % (g, len(group))
                               for g, group in sorted(bygid.items())))
    elif bygid:
        logging.info("Group for '%s' %s: %d", cdiclass, what, next(iter(bygid)))
    return gidmap

def node_additional_gids(gids: int | list[int] | None = None) -> list[int]:
    """Return the additionalGids to grant for one device class.

    The host resources a class passes through are group accessible rather than
    world accessible -- a sound server's socket is mounted with the host's
    permissions on it, and a device node the runtime bind-mounts instead of
    re-creating keeps the host's group too. Adding those gids to the container's
    supplementary groups makes them reachable without relaxing a mode on either
    side, which is the whole of what the spec says about access.

    Every group found on the class's paths is granted, not just one:
    additionalGids is a spec-level array, so a class whose paths span several
    groups needs all of them. Granting only the most common one would leave the
    rest unreachable for exactly the paths that differ.

    Nothing is granted beyond those groups. A spec names what owns the paths
    the class hands over, so the container is put into the groups it needs to
    reach them and into no group picked for it -- which is also what makes
    --gid a replacement rather than an addition, the gids it names standing
    alone.

    A class whose paths named no group at all therefore grants nothing: the
    gids are what node_gid_map() read off the host and there is nothing else
    for them to be.

    gid 0 is dropped: the runtime skips a 0 entry when it builds the OCI spec,
    so emitting it would only add a no-op to every generated file.
    """
    if gids is None:
        gids = []
    elif isinstance(gids, int):
        gids = [gids]
    else:
        gids = list(gids)
    return sorted({nodegid for nodegid in gids if nodegid})

def gid_argument(value: str) -> int:
    """Parse --gid, taking only a gid that can be granted.

    Anything below 1 is rejected rather than carried. gid 0 is root, which
    node_additional_gids() drops and the runtime skips when it builds the OCI
    spec, so --gid 0 would replace the groups read off the host with nothing
    and leave every generated file granting no group while reading as though a
    group had been asked for. A negative gid is no group at all.

    The check lives on the argument so it is the parser that reports it, the
    rest of the run then being free to treat a gid as a group that exists.
    """

    try:
        gid = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "'%s' is not an integer" % value) from None

    if gid < 1:
        raise argparse.ArgumentTypeError(
            "%d is not a gid that can be granted; it must be 1 or higher" % gid)

    return gid

def setup_logging(verbosity: int) -> None:
    level = logging.WARNING
    if verbosity == 1:
        level = logging.INFO
    elif verbosity >= 2:
        level = logging.DEBUG
    logging.basicConfig(format="%(levelname)s: %(message)s", level=level)

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate Qualcomm CDI files")
    parser.add_argument("-d", "--destdir", default="/", help="Destination root directory (default: %(default)s)")
    parser.add_argument("-c", "--cdifilename", default="qualcomm.json", help="CDI JSON filename base; the device class is inserted before the extension, e.g. qualcomm.json -> qualcomm-gpu.json (default: %(default)s)")
    parser.add_argument("-C", "--classes", default=None, help="Comma-separated list of CDI classes to generate (default: all). Available: %s" % ", ".join(KNOWN_CLASSES))
    parser.add_argument("-g", "--gid", type=gid_argument, default=None, metavar="GID", help="gid to grant via additionalGids, replacing the group read from each host device node and socket; must be 1 or higher")
    parser.add_argument("-n", "--dry-run", action="store_true", help="Parse and probe devices but do not write any files")
    parser.add_argument("-v", "--verbose", action="count", default=0, help="Increase verbosity (-v, -vv)")
    return parser.parse_args()

def is_unix_socket(path: str) -> bool:
    """Return whether path refers to a unix domain socket."""

    try:
        mode = os.stat(path, follow_symlinks=True).st_mode
    except OSError as err:
        logging.debug("Cannot stat %s: %s", path, err)
        return False

    return stat.S_ISSOCK(mode)

def is_character_device(path: str) -> bool:
    """Return whether path refers to a character device."""

    try:
        mode = os.stat(path, follow_symlinks=True).st_mode
    except OSError as err:
        logging.debug("Cannot stat %s: %s", path, err)
        return False

    return stat.S_ISCHR(mode)

def find_devicenodes(deviceglob: str) -> list[str]:
    logging.debug("Globbing device nodes: %s", deviceglob)
    # A glob over /dev matches whatever is there, and a class is only ever
    # handed character devices: /dev/dri/card* has a directory beside it on a
    # host with DRM leases, and a container given one would be handed a path
    # the runtime cannot make a node of.
    files = [
        path for path in glob.glob(deviceglob)
        if is_character_device(path)
    ]

    logging.info("Found %d nodes for pattern %s", len(files), deviceglob)
    logging.debug("Nodes for %s: %s", deviceglob, files)

    return files

def find_sockets(cdiclass: str) -> list[str]:
    """Return the host sockets to mount for one class, keeping only those present.

    The class's patterns (see CLASS_SOCKET_GROUPS) are globbed in order. A
    system-wide socket under /run is preferred over its per-user fallback: if
    a pattern finds one or more sockets, the immediately following fallback
    pattern is skipped. This lets a host exposing both /run/pulse/native and
    /run/user/<uid>/pulse/native contribute only the system-wide socket, while
    still allowing different socket families such as PulseAudio and PipeWire to
    be collected together.

    All matches of a selected pattern are kept, since one pattern can
    legitimately name several sockets (a compositor exposing wayland-0 and
    wayland-1, or one per logged-in user), except that a
    SOCKET_IGNORE_SUFFIXES path is not a socket at all and is dropped before
    the pattern contributes anything.

    The sockets are returned lowest session uid first, so the container-side
    number a socket is given does not depend on the order they were found in
    (see socket_session_order()).

    No match from any pattern means the host-side server is not running, so
    there is nothing for the container to connect to and the class is skipped.
    This is the socket equivalent of an empty device node glob.
    """
    sockets = []

    for group in CLASS_SOCKET_GROUPS.get(cdiclass, ()):
        for pattern in group:
            matches = []
            for path in sorted(glob.glob(pattern)):
                if path.endswith(SOCKET_IGNORE_SUFFIXES):
                    logging.debug("Not a %s socket, ignoring %s", cdiclass, path)
                    continue
                if not is_unix_socket(path):
                    logging.debug("Path %s matches %s but is not a socket",
                                  path, pattern)
                    continue

                matches.append(path)

            if matches:
                sockets.extend(matches)
                break

    sockets = sorted(sockets, key=socket_session_order)

    for path in sockets:
        logging.info("Found %s socket: %s", cdiclass, path)

    return sockets

def socket_runtime_uid(socket: str) -> int | None:
    """Return the uid whose runtime directory holds a socket.

    None for a socket that is not in a per-user runtime directory at all, which
    is a server running system-wide: /run/wayland-0 belongs to no session and
    has no uid to read, while /run/user/1000/wayland-0 gives 1000.

    The uid is read from the path rather than stat()ed off the socket because
    it is the directory that decides which session a socket belongs to, and
    that is what the caller is choosing between. A path whose uid component is
    not a number is treated as having none: /run/user is only globbed for the
    numbered directories logind creates there.
    """
    parts = PurePosixPath(socket).parts
    if parts[1:3] == ('run', 'user') and len(parts) > 3 and parts[3].isdigit():
        return int(parts[3])
    return None

def socket_session_order(socket: str) -> tuple[int, str]:
    """Return the sort key putting the lowest-uid session's sockets first.

    The order decides which container-side number each socket is given (see
    generate_mounts_cdi()), so it is the uid that is compared and not the path:
    the paths sort as strings, where /run/user/10000 comes before
    /run/user/1002, and the display a stock image connects to with no
    configuration should not hinge on that. The path breaks a tie, keeping the
    sockets of one session in the order the compositor numbered them.

    A socket with no runtime uid is served system-wide and sorts first, ahead
    of any session's. Nothing mixes the two in practice -- find_sockets() stops
    at one pattern, so a class carries either layout and not both.
    """
    sessionuid = socket_runtime_uid(socket)
    return (-1 if sessionuid is None else sessionuid, socket)

def glob_matches(pattern: str, path: str) -> bool:
    """Return whether path matches a glob pattern, component by component.

    fnmatch alone would let a '*' span a '/', so '/run/user/*/wayland-*' would
    match a socket several directories deeper than the pattern describes.
    Comparing the components pairwise keeps a wildcard within one path
    component, the way glob.glob() treats it.
    """
    patternparts = pattern.split("/")
    pathparts = path.split("/")
    return len(patternparts) == len(pathparts) and all(
        fnmatch.fnmatchcase(pathpart, patternpart)
        for patternpart, pathpart in zip(patternparts, pathparts))

def socket_renumber_template(socket: str) -> str | None:
    """Return the container path template a socket is renumbered into, if any.

    None for a socket that keeps the basename the host gave it. See
    SOCKET_RENUMBERED for which sockets are renumbered and why.
    """
    for patterns, template in SOCKET_RENUMBERED.items():
        if any(glob_matches(pattern, socket) for pattern in patterns):
            return template
    return None

def socket_container_path(socket: str) -> str:
    """Return the in-container path to mount one host socket at.

    Defaults to the host path itself, which for a socket served system-wide
    from /run is already where a client in the container looks. A socket
    matching a SOCKET_CONTAINER_DIRS pattern is instead placed in that
    directory under the same basename, which is what lifts a per-user runtime
    socket to its /run location, so the container resolves one path whatever
    the host layout is.

    A renumbered socket does not come through here at all; its container path
    is the template's, numbered by generate_mounts_cdi().
    """
    for pattern, containerdir in SOCKET_CONTAINER_DIRS.items():
        if glob_matches(pattern, socket):
            remapped = str(PurePosixPath(containerdir, PurePosixPath(socket).name))
            logging.debug("Mounting %s into the container at %s", socket, remapped)
            return remapped
    return socket

def generate_mounts_cdi(sockets: list[str]) -> list[dict]:
    """Build the containerEdits mount entries for a list of host sockets.

    Each socket is bind-mounted where a client in the container resolves it
    with no extra configuration: at its system-wide /run path, which is its own
    host path for a host serving it there and a remapped one for a host keeping
    it in a per-user runtime directory (see socket_container_path()). The
    mounts are read-write because a unix socket cannot be used by a client that
    may not write to it.

    A display or PipeWire socket is numbered rather than named after the host
    basename: the first display is mounted at /run/wayland-0 and the second at
    /run/wayland-1, the first PipeWire socket at /run/pipewire/pipewire-0 and
    so on in session order, so the container sees a dense sequence from zero
    whatever each server called its own sockets (see SOCKET_RENUMBERED).
    Numbering cannot collide, so these need no further handling.

    The PulseAudio socket is not numbered -- its basename is the constant
    'native', with no number in it -- so two sessions of it want the same
    container path: /run/user/1000/pulse/native and /run/user/1001/pulse/native
    both ask for /run/pulse/native, the uid having been all that told them
    apart. Such a path is suffixed by unique_container_path() --
    it matches SOCKET_COLLISION_SUFFIXED -- giving /run/pulse/native-1, so no
    session's socket is lost, none is shadowed, and every one of them still
    sits in the directory a client looks in. The unsuffixed path goes to the
    lowest-uid session because find_sockets() returns them in that order; a
    container wanting another is pointed at it with
    PULSE_SERVER=unix:/run/pulse/native-1.

    Any other socket keeps the container path it was given. Two of them on one
    path is then a host this generator did not expect, so the spec carries both
    mounts, the later shadowing the earlier, and says so.
    """
    mounts = []
    taken = {}
    counters = {}
    for socket in sockets:
        template = socket_renumber_template(socket)
        if template is not None:
            index = counters.get(template, 0)
            counters[template] = index + 1
            containerpath = template % index
            logging.debug("Mounting %s into the container at %s",
                          socket, containerpath)
        else:
            containerpath = socket_container_path(socket)
            if containerpath in taken:
                if socket_suffixed_on_collision(socket):
                    containerpath = unique_container_path(containerpath,
                                                          set(taken))
                else:
                    logging.warning("Container path %s is mounted from %s already, "
                                    "so %s shadows it inside the container",
                                    containerpath, taken[containerpath], socket)
        taken[containerpath] = socket
        mounts.append({"hostPath": socket, "containerPath": containerpath,
                       "options": list(SOCKET_MOUNT_OPTIONS)})
    return mounts

def socket_suffixed_on_collision(socket: str) -> bool:
    """Say whether a socket's container path is suffixed when it is taken.

    True for a socket matching SOCKET_COLLISION_SUFFIXED, the PulseAudio one,
    whose sessions are told apart by nothing else once the remapping has
    dropped the uid. False for every other socket that is not renumbered --
    the camera server's -- which keeps the container path it was given and
    shadows whatever is mounted there.
    """
    return any(glob_matches(pattern, socket)
               for pattern in SOCKET_COLLISION_SUFFIXED)

def unique_container_path(containerpath: str, taken: set[str]) -> str:
    """Return containerpath, suffixed if it is already taken by another mount.

    The suffix is '-<n>' appended to the basename, counting from 1 and skipping
    whatever is taken already, so a third socket asking for /run/pulse/native
    becomes /run/pulse/native-2 rather than reusing the /run/pulse/native-1 the
    second one took. The counter is also what keeps a host that really does
    serve /run/pulse/native-1 itself from being collided with by a generated
    name.

    The directory is left alone and only the last path component is suffixed,
    since it is the mount point's own name that has to be distinct; suffixing
    the directory instead would put the socket somewhere the container does not
    look.
    """
    if containerpath not in taken:
        return containerpath
    base = PurePosixPath(containerpath)
    index = 1
    while True:
        candidate = str(base.with_name("%s-%d" % (base.name, index)))
        if candidate not in taken:
            logging.info("Container path %s is already mounted, using %s",
                         containerpath, candidate)
            return candidate
        index += 1

def socket_env_entries(containerpath: str) -> list[str]:
    """Build the env entries naming one mounted socket to its clients.

    The variables belong to the socket rather than to the class: they are
    carried by the device that mounts this path, so a container asking for
    'display1' is told WAYLAND_DISPLAY=wayland-1 and a container asking for
    'display0' is told wayland-0, each naming the socket it was actually handed
    and no other session's.

    The value is derived from the container path, which is where the socket was
    mounted and so what the spec hands over: numbered for a display or PipeWire
    socket (see SOCKET_RENUMBERED) and suffixed for a second PulseAudio session
    (see SOCKET_COLLISION_SUFFIXED), neither of which the host path shows. The
    index in the value is therefore the same one the device name carries.

    Which variable a path names itself with is SOCKET_ENV_VARS; a path matching
    none of them -- the camera server's -- names none and gets no entry at all,
    not even the runtime directory.

    XDG_RUNTIME_DIR comes with any variable that is emitted, being the
    directory the sockets were mounted in; a client resolving a relative name
    against it lands on the mount.

    A value already set in the generator's own environment takes priority, for
    a target whose servers listen somewhere this does not expect. Such a value
    is the host's answer for the whole run, so it is carried by every device
    naming that variable rather than being derived per socket.
    """
    entries = []
    name = PurePosixPath(containerpath).name

    for pattern, variable, template in SOCKET_ENV_VARS:
        if not glob_matches(pattern, containerpath):
            continue
        value = os.environ.get(variable)
        if not value:
            value = template % {"path": containerpath, "name": name}
        entries.append("%s=%s" % (variable, value))

    if entries:
        entries.append("%s=%s" % (
            SOCKET_RUNTIME_DIR_VAR,
            os.environ.get(SOCKET_RUNTIME_DIR_VAR) or SOCKET_RUNTIME_DIR))

    return entries

def merge_env_entries(entrylists: list[list[str]]) -> list[str]:
    """Merge the env of several sockets, keeping the first value per variable.

    This is for a device that hands over more than one socket -- the single
    device of a class that is not per-mount. A variable still holds one value
    there, so the socket that comes first wins: the one served system-wide,
    else the lowest session's, find_sockets() having returned them in that
    order. A container wanting another session's socket asks for the device
    that mounts it, which names it on its own.

    Variables of different sockets do not compete, so a host running both sound
    servers has PULSE_SERVER from its PulseAudio socket and PIPEWIRE_REMOTE
    from its PipeWire one, each naming its own.

    XDG_RUNTIME_DIR is put last whichever socket contributed it, the directory
    being the same for all of them and the variable reading as what it is: the
    place the sockets above were mounted in.
    """
    merged = {}
    for entries in entrylists:
        for entry in entries:
            variable, _, value = entry.partition("=")
            merged.setdefault(variable, value)
    runtimedir = merged.pop(SOCKET_RUNTIME_DIR_VAR, None)
    if runtimedir is not None:
        merged[SOCKET_RUNTIME_DIR_VAR] = runtimedir
    return ["%s=%s" % item for item in merged.items()]

def runtime_dir_only(entries: list[str]) -> list[str]:
    """Return the XDG_RUNTIME_DIR entry of a set of socket variables, if any.

    What is left for a device that hands over every socket of its class at once
    (see generate_sockets_cdi()). PULSE_SERVER, PIPEWIRE_REMOTE and
    WAYLAND_DISPLAY each hold one value, so on such a device they would have to
    name one of the sockets handed over and say nothing about the others: a
    container given three Wayland sessions and told WAYLAND_DISPLAY=wayland-0
    reads that as the display to use, when all the device meant was that it
    carries the lot. Which one won would be find_sockets() order -- the lowest
    session, not the one the container wants -- and nothing on the device would
    say a choice had been made at all.

    So the ':all' device mounts them and names none, leaving the choice to
    whoever asked for every socket: either the command line sets the variable,
    or the container asks for the per-socket device instead, which names its own
    (see socket_env_entries()).

    XDG_RUNTIME_DIR stays because it is the one variable that is not a choice
    between the sockets: it is the directory all of them were mounted in, the
    same value whichever is used, and a client resolving a relative name set on
    the command line still needs it to land on the mount.
    """
    return [entry for entry in entries
            if entry.partition("=")[0] == SOCKET_RUNTIME_DIR_VAR]

def socket_container_edits(mounts: list[dict],
                           namesockets: bool = True) -> dict:
    """Build the containerEdits of one socket-backed device.

    The device mounts the sockets it was given and carries the variables naming
    them, the two having to arrive together for a client to find anything: a
    variable without its mount points at a path that is not there, and a mount
    without its variable has to be named on the command line instead.
    namesockets=False keeps only XDG_RUNTIME_DIR, which is what a device
    handing over every socket at once carries (see runtime_dir_only()).

    env comes before mounts, the order the ContainerEdits struct declares them
    in, and is left out entirely by a device whose sockets name no variable.
    """
    edits = {}
    env = merge_env_entries([socket_env_entries(mount["containerPath"])
                             for mount in mounts])
    if not namesockets:
        env = runtime_dir_only(env)
    if env:
        edits["env"] = env
    edits["mounts"] = list(mounts)
    return edits

def generate_sockets_cdi(nickname: str, sockets: list[str]) -> list[dict]:
    """Build the CDI device entries for a socket-backed class.

    These classes pass through no device node: the resource is the socket, so
    the mount rides on the device entry and asking for the device is what
    bind-mounts it.

    A class in SOCKET_PER_MOUNT_CLASSES names every socket as a device of its
    own, since a host can run several of them and a container asking for a
    display wants one of them rather than all. A class with a single socket
    names it after the class itself, so the plain 'display' a stock image asks
    for is what the one server there is answers to.

    Every device also carries the variables naming the sockets it mounts, which
    is why asking for one display rather than another is enough to be pointed
    at it: a per-socket device names its own socket and nothing else, with the
    index in the value the one the device name carries (see
    socket_env_entries()).

    '<nickname>:all' carries every mount but names no socket: the variables
    each hold one value and would have to point at one of the sockets it hands
    over while saying nothing of the rest, so it mounts them and leaves the
    choice to whoever asked for all of them (see runtime_dir_only()).
    XDG_RUNTIME_DIR it still carries, that being the directory they were all
    mounted in rather than a choice between them.
    """
    if not sockets:
        logging.debug("No sockets found for '%s'; no CDI entries generated",
                      nickname)
        return []
    logging.info("Generating CDI entries for '%s' with %d socket(s)",
                 nickname, len(sockets))
    mounts = generate_mounts_cdi(sockets)
    devices = []
    if nickname in SOCKET_PER_MOUNT_CLASSES:
        for index, mount in enumerate(mounts):
            # One device per socket, named by its position among them, or
            # after the class itself when it is the only socket there is.
            name = nickname if len(mounts) == 1 else nickname + str(index)
            device = {"name": name,
                      "containerEdits": socket_container_edits([mount])}
            logging.debug("CDI socket entry: %s", device)
            devices.append(device)
    else:
        devices.append({"name": nickname,
                        "containerEdits": socket_container_edits(mounts)})
    devices.append({"name": nickname + ":all",
                    "containerEdits": socket_container_edits(
                        mounts, namesockets=False)})
    return devices

def generate_devicenodes_cdi(nickname: str, filesglob: list[str],
                             pernode: bool = True,
                             catchall: bool = True) -> list[dict]:
    """Build the CDI device entries for a list of device nodes.

    nickname:    base name for the emitted devices, suffixed with the node index
                 or, for a vendor-qualified node name, with the vendor
    filesglob:   the device nodes to expose
    pernode:     emit one device per node (renderD128, video0, ...)
    catchall:    emit the '<nickname>:all' device covering every node at once

    A class assembled from several globs calls this once per glob, with
    catchall=False on all but one so the ':all' device is not defined twice, and
    a final pernode=False call to emit a single catch-all spanning the lot.
    """
    if filesglob:
        logging.info("Generating CDI entries for '%s' with %d node(s)", nickname, len(filesglob))
        def node_vendor(node: str) -> str | None:
            # The vendor a devicetree-style node name is qualified with:
            # /dev/dma_heap/qcom,system is the vendor's spelling of the plain
            # 'system' heap, and the part before the comma is what tells the
            # two apart. Returning it names the device after the vendor
            # ('dmaheap-system-qcom') instead of by a position in the glob,
            # which says nothing about which heap it is and moves when a node
            # appears or goes away.
            vendor, comma, _ = PurePosixPath(node).name.partition(',')
            return vendor if comma and vendor else None

        # Count only nodes that will be named from their index, i.e. those with
        # no vendor to be named after
        effective_count = sum(1 for n in filesglob if node_vendor(n) is None)

        devicenodelist = []
        devicenodeindex = 0
        for devicenode in sorted(filesglob) if pernode else []:
            device_pathlist = { "deviceNodes": [{"path": devicenode}] }
            cdi_index = get_devicenode_index(devicenode)
            vendor = node_vendor(devicenode)
            # If there's only one match *and* it doesn't have its own index, don't add the '0' index
            if effective_count == 1 and cdi_index is None and vendor is None:
                # Empty string means str(cdi_index) appends nothing, giving just 'nickname'
                cdi_index = ""
            # Name a vendor-qualified node after its vendor, keeping any index
            # the name carries so two of them cannot collide
            if vendor is not None:
                suffix = "-" + vendor + ("" if cdi_index is None else str(cdi_index))
                device_entry = { "name": nickname+suffix, "containerEdits": device_pathlist }
            # Reuse the devicenode index if present, otherwise generate our own
            elif cdi_index is not None:
                # cdi_index is either an int parsed from the node name or "" (single unnamed node)
                device_entry = { "name": nickname+str(cdi_index), "containerEdits": device_pathlist }
            else:
                # No index in the node name and multiple nodes: fall back to a sequential counter
                device_entry = { "name": nickname+str(devicenodeindex), "containerEdits": device_pathlist }
            logging.debug("CDI device entry: %s", device_entry)
            devicenodelist.append(device_entry)
            devicenodeindex += 1

        # Build a catch-all entry that exposes every node in this class at once;
        # useful when a container needs the full set without listing them individually
        if catchall:
            device_paths = [{"path": devicenode}
                            for devicenode in sorted(filesglob)]
            device_pathlist = { "deviceNodes":  device_paths  }
            device_entries = { "name": nickname+":all", "containerEdits": device_pathlist }
            logging.debug("CDI catch-all entry: %s", device_entries)
            devicenodelist.append(device_entries)
    else:
        devicenodelist = []
        logging.debug("No nodes found for '%s'; no CDI entries generated", nickname)
    return devicenodelist

def get_devicenode_index(nodename: str) -> int | None:
    # Extract a trailing integer from the node name (e.g. 128 from 'renderD128')
    nodeindex = re.search(r'\d+$', nodename)
    return int(nodeindex.group()) if nodeindex else None

def class_vendor(cdiclass: str) -> str:
    """Return the CDI vendor namespace one class's spec is emitted under.

    CLASS_VENDOR names the classes that are not in the Qualcomm namespace --
    the kernel's video interface -- and every other class is, so the 'kind'
    says whose interface the container is asking for (see CDI_VENDOR).
    """
    return CLASS_VENDOR.get(cdiclass, CDI_VENDOR)

def class_spec_filename(cdiclass: str, stem: str, suffix: str) -> str:
    """Return the file name one class's spec is written to.

    The name is '<stem>-<class><suffix>' with the stem naming the vendor the
    spec is in: a class emitted under another vendor than CDI_VENDOR takes
    that vendor's first label, so linux.org/v4l2 is written to linux-v4l2.json
    and qualcomm.com/gpu to qualcomm-gpu.json. Telling the two apart on disk is
    what keeps a 'kind' readable off the file holding it, and it is also what a
    reader of /run/cdi sees without opening anything.

    stem and suffix are --cdifilename's, so the default qualcomm.json gives
    the qualcomm-<class>.json the hardware classes have always been written
    to, and a run naming another base renames those with it. The other
    namespaces follow their own vendor instead: what the option sets is the
    Qualcomm base name, not a prefix for every spec whatever its kind.
    """
    vendor = class_vendor(cdiclass)
    if vendor != CDI_VENDOR:
        stem = vendor.partition('.')[0]
    return "%s-%s%s" % (stem, cdiclass, suffix)

def spec_annotations(vendor: str) -> dict[str, str]:
    """Return the spec-level annotations naming this file as generated.

    The keys of SPEC_ANNOTATIONS are qualified with the vendor of the spec they
    are emitted on rather than being spelled out with the prefix, so the prefix
    cannot drift from the 'kind' it is shared with.
    """
    return {vendor + "/" + key: value
            for key, value in SPEC_ANNOTATIONS.items()}

def build_cdi_spec(cdiclass: str, devices: list[dict],
                   enventries: list[str], mountentries: list[dict | None],
                   additionalgids: list[int] | None = None) -> dict:
    """Assemble a single CDI specification dict for one device class.

    The returned structure follows the CDI spec format defined by the CNCF
    Container Device Interface project:
        https://github.com/cncf-tags/container-device-interface

    cdiclass:       device class name, suffixed onto the class's vendor for the
                    'kind' (see class_vendor())
    devices:        list of CDI device entries (as built by generate_devicenodes_cdi)
    enventries:     list of "KEY=value" strings added to containerEdits.env
    mountentries:   list of mount dicts; only attached for fastrpc classes
    additionalgids: supplementary groups the container needs to reach the paths
                    this class passes through

    Each of the containerEdits fields is emitted only when it has something in
    it: a class that mounts nothing or grants no group leaves the field out
    rather than carrying an empty list, so the spec names what it actually does.

    Every spec carries the SPEC_ANNOTATIONS note marking the file as generated,
    since JSON has no comment to put it in.

    Access is expressed entirely through additionalGids: the container joins
    every group owning one of the class's host paths, and nothing is changed on
    the host filesystem.

    This function is pure (no filesystem access) so the generated spec can be
    validated by the upstream 'cdi' tool in the unit tests.
    """
    vendor = class_vendor(cdiclass)
    cdi = {"cdiVersion": CDI_VERSION, "kind": vendor + "/" + cdiclass}
    # Emitted here, between 'kind' and 'devices', where the Spec struct declares
    # it and where the comment would have gone (see SPEC_ANNOTATIONS).
    cdi["annotations"] = spec_annotations(vendor)
    cdi["devices"] = devices
    container_edits = {}
    # First in the map, the order the ContainerEdits struct declares it in.
    if enventries:
        container_edits["env"] = list(enventries)
    if additionalgids:
        container_edits["additionalGids"] = additionalgids
    # Only bind-mount DSP firmware and devicetree for fastrpc device classes,
    # as those are the only classes that use Hexagon binaries
    if "fastrpc" in cdiclass:
        # filter(None, ...) strips any None placeholders left in the pre-allocated list
        mounts = list(filter(None, mountentries or []))
        if mounts:
            container_edits["mounts"] = mounts
    if container_edits:
        cdi["containerEdits"] = container_edits
    return cdi

def is_generated_cdi(path: Path) -> bool:
    """Return whether path is a CDI spec generated by this tool.

    A spec is only ever removed when its own annotations say this tool wrote
    it, so a file dropped in /run/cdi by hand or by another generator is left
    alone rather than deleted on the strength of its name alone.
    """
    try:
        with open(path, "r") as specfile:
            spec = json.load(specfile)
    except (OSError, ValueError) as err:
        logging.debug("Cannot inspect %s: %s", path, err)
        return False

    annotations = spec.get("annotations")
    if not isinstance(annotations, dict):
        return False

    return any(
        key.endswith("/generated-by")
        and value == "qualcomm-cdi-generator"
        for key, value in annotations.items()
    )

def main() -> int:
    args = parse_args()
    setup_logging(args.verbose)
    logging.info("Starting Qualcomm CDI generation")
    logging.info("Config: destdir=%s, cdifilename=%s, dry_run=%s", args.destdir, args.cdifilename, args.dry_run)
    logging.info("Groups to grant: %s",
                 args.gid if args.gid is not None
                 else "from the host device nodes and sockets")

    if args.classes is not None:
        requested = [c.strip() for c in args.classes.split(',')]
        unknown = [c for c in requested if c not in KNOWN_CLASSES]
        if unknown:
            print("Error: unknown class(es): %s" % ", ".join(unknown), file=sys.stderr)
            print("Available classes: %s" % ", ".join(KNOWN_CLASSES), file=sys.stderr)
            return 1
        enabled_classes = requested
    else:
        enabled_classes = list(KNOWN_CLASSES)

    # Use CLI-configured values
    destdir = args.destdir
    cdifilename = args.cdifilename

    classgids = {}

    def resolve_gids(cdiclass: str, paths: list[str],
                     what: str = "nodes") -> dict[str, int]:
        """Resolve the group of every path of a class and record the union."""
        gidmap = node_gid_map(cdiclass, paths, args.gid, what)
        classgids.setdefault(cdiclass, set()).update(gidmap.values())
        return gidmap

    # Default empty results for all classes.
    gpu_cdi = []
    video_cdi = []
    camera_cdi = []
    audio_cdi = []
    display_cdi = []
    dmaheap_cdi = []
    cdsps_cdi = []
    adsps_cdi = []
    gdsps_cdi = []

    audiosockets = []
    displaysockets = []

    # GPU
    # Device nodes: render, card, kgsl-3d
    if 'gpu' in enabled_classes:
        rendernodes = find_devicenodes('/dev/dri/renderD*')
        cardnodes = find_devicenodes('/dev/dri/card*')
        kgslnodes = find_devicenodes('/dev/kgsl-3d*')
        gpunodes = rendernodes + cardnodes + kgslnodes
        resolve_gids('gpu', gpunodes)
        render_cdi = generate_devicenodes_cdi('renderD', rendernodes,
                                              catchall=False)
        render_all_cdi = generate_devicenodes_cdi('render', rendernodes,
                                                  pernode=False)
        card_cdi = generate_devicenodes_cdi('card', cardnodes, catchall=False)
        kgsl_cdi = generate_devicenodes_cdi('kgsl-3d', kgslnodes,
                                            catchall=False)
        gpu_all_cdi = generate_devicenodes_cdi('gpu', gpunodes, pernode=False)
        gpu_cdi = (render_cdi + render_all_cdi + card_cdi + kgsl_cdi
                   + gpu_all_cdi)

    # V4L2
    # Device nodes: video*
    # TODO: add input/output filters to make selecting between encoders, decoders and cameras easier
    if 'v4l2' in enabled_classes:
        videonodes = find_devicenodes('/dev/video*')
        resolve_gids('v4l2', videonodes)
        video_cdi = generate_devicenodes_cdi('video', videonodes)

    # Camera
    # Socket mounts: cam_server
    if 'camera' in enabled_classes:
        camerasockets = find_sockets('camera')
        resolve_gids('camera', camerasockets, "sockets")
        camera_cdi = generate_sockets_cdi('camera', camerasockets)

    # Audio
    # Socket mounts: pulse, pipewire; each device emits PULSE_SERVER or
    # PIPEWIRE_REMOTE for the socket it mounts, and XDG_RUNTIME_DIR
    if 'audio' in enabled_classes:
        audiosockets = find_sockets('audio')
        resolve_gids('audio', audiosockets, "sockets")
        audio_cdi = generate_sockets_cdi('audio', audiosockets)

    # Display
    # Socket mounts: wayland; each device emits WAYLAND_DISPLAY for the socket
    # it mounts, and XDG_RUNTIME_DIR
    if 'display' in enabled_classes:
        displaysockets = find_sockets('display')
        resolve_gids('display', displaysockets, "sockets")
        display_cdi = generate_sockets_cdi('display', displaysockets)

    # DMA heap
    # Device nodes: /dev/dma_heap/*system
    if 'dmaheap' in enabled_classes:
        dmaheaps = find_devicenodes('/dev/dma_heap/*system')
        resolve_gids('dmaheap', dmaheaps)
        dmaheap_cdi = generate_devicenodes_cdi('dmaheap-system', dmaheaps)

    # FastRPC / DSP
    # Device nodes: the unindexed node each class spells, where there is one,
    # and the indexed nodes beside it
    if 'fastrpc-cdsp' in enabled_classes:
        cdsps = (find_devicenodes('/dev/fastrpc-cdsp')
                 + find_devicenodes('/dev/fastrpc-cdsp[0-9]'))
        resolve_gids('fastrpc-cdsp', cdsps)
        cdsps_cdi = generate_devicenodes_cdi('fastrpc-cdsp', cdsps)

    if 'fastrpc-adsp' in enabled_classes:
        adsps = (find_devicenodes('/dev/fastrpc-adsp')
                 + find_devicenodes('/dev/fastrpc-adsp[0-9]'))
        resolve_gids('fastrpc-adsp', adsps)
        adsps_cdi = generate_devicenodes_cdi('fastrpc-adsp', adsps)

    if 'fastrpc-gdsp' in enabled_classes:
        gdsps = find_devicenodes('/dev/fastrpc-gdsp[0-9]')
        resolve_gids('fastrpc-gdsp', gdsps)
        gdsps_cdi = generate_devicenodes_cdi('fastrpc-gdsp', gdsps)

    # Bind mounts into container
    # The primary use case is passing tightly coupled files into the
    # container, notably Hexagon binaries. The Hexagon binaries are
    # tightly coupled to the files loaded by the in-kernel firmware
    # loader. To lower the chance of a mismatch, Hexagon binaries found
    # on the host will be bind mounted automatically
    # Bind mount devicetree model if present
    devicetreefound = 0
    dtmodelstring = None
    # glob.glob() always returns a list; check for non-empty to confirm the file exists
    dtmodel = glob.glob("/sys/firmware/devicetree/base/model")
    if dtmodel:
        devicetreefound = 1
        dtmodelmount ={"hostPath": "/sys/firmware/devicetree/base/model" , "containerPath": "/run/device-model", "options": ["nosuid", "ro", "bind"]}
        modeldtnode = open("/sys/firmware/devicetree/base/model", "r")
        # remove literal Null terminator during read
        dtmodelstring = str(modeldtnode.read()).replace('\u0000', '')
        logging.info("Detected %s from devicetree", dtmodelstring)
        modeldtnode.close()

    # Glob for Hexagon DSP firmware directories; the four wildcard levels match
    # vendor/package/version/arch sub-paths under /usr/share
    localfiles = find_devicenodes('/usr/share/*/*/*/*/dsp/')
    mountentries = [None] * (len(localfiles) + devicetreefound)
    mountentry = 0
    for localfile in localfiles:
        mountentries[mountentry] ={"hostPath": localfile , "containerPath": localfile, "options": ["nosuid", "ro", "bind"]}
        mountentry += 1
    if devicetreefound > 0:
        mountentries[mountentry] = dtmodelmount


    enventries = []
    if dtmodelstring is not None:
        enventries = [ "MACHINE_NAME=" + dtmodelstring ]

    # Write one CDI json per device class
    cdi_sections = [
        ('gpu',          gpu_cdi),
        ('v4l2',         video_cdi),
        ('camera',       camera_cdi),
        ('audio',        audio_cdi),
        ('display',      display_cdi),
        ('dmaheap',      dmaheap_cdi),
        ('fastrpc-adsp', adsps_cdi),
        ('fastrpc-cdsp', cdsps_cdi),
        ('fastrpc-gdsp', gdsps_cdi),
    ]
    # Only the classes this run was asked for. A default run enables every
    # known class, so every section is kept and a class whose devices have
    # gone away still has its stale spec removed; a run naming --classes keeps
    # the named ones alone, which is what leaves every other CDI spec on the
    # host untouched rather than written or removed.
    cdi_sections = [(c, d) for c, d in cdi_sections if c in enabled_classes]
    dynamiccdidir = Path(destdir).joinpath('run/cdi')
    cdifilename_stem = Path(cdifilename).stem
    cdifilename_suffix = Path(cdifilename).suffix

    for cdiclass, devices in cdi_sections:
        cdipath = dynamiccdidir.joinpath(
            class_spec_filename(
                cdiclass,
                cdifilename_stem,
                cdifilename_suffix))

        if not devices:
            logging.debug("No devices found for '%s'", cdiclass)

            # A spec left behind by an earlier run advertises devices this host
            # no longer has, so it goes rather than being left to hand a
            # container a node that is not there. Only this tool's own files
            # are removed, and only outside a dry run.
            if not args.dry_run and cdipath.exists():
                try:
                    if is_generated_cdi(cdipath):
                        logging.info("Removing stale CDI JSON: %s", cdipath)
                        cdipath.unlink()
                    else:
                        logging.warning(
                            "Not removing %s: file was not generated by this tool",
                            cdipath)
                except OSError as err:
                    logging.warning(
                        "Failed to remove stale CDI JSON %s: %s",
                        cdipath, err)

            continue

        # A variable pointing a client at a socket is on the device that
        # mounts it, put there by generate_sockets_cdi(); what is left here is
        # what the run found for every class alike.
        classenv = list(enventries)

        cdi = build_cdi_spec(cdiclass, devices, classenv, mountentries,
                             node_additional_gids(classgids.get(cdiclass)))
        if args.dry_run:
            logging.info("Dry run: skipping CDI JSON write to %s", cdipath)
            continue

        Path(dynamiccdidir).mkdir(parents=True, exist_ok=True)

        # Written beside the spec and moved onto it, so a runtime watching
        # /run/cdi never reads a half-written file: it sees the old spec or the
        # new one and nothing in between. os.replace() is atomic within a
        # filesystem, which the .tmp alongside guarantees.
        tmppath = Path(str(cdipath) + ".tmp")

        try:
            with open(tmppath, "w") as cdifile:
                json.dump(cdi, cdifile, indent=JSON_INDENT)
                cdifile.write("\n")
                cdifile.flush()
                os.fsync(cdifile.fileno())

            os.replace(tmppath, cdipath)
            logging.info("Wrote CDI JSON: %s", cdipath)

            # The rename itself has to reach the disk too, or a boot-time run
            # followed by a power cut leaves the directory entry behind.
            dirfd = os.open(dynamiccdidir, os.O_DIRECTORY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)

        except OSError:
            # Nothing is left half-written beside the spec it was meant to
            # replace; the old spec, if any, is still in place.
            try:
                tmppath.unlink()
            except OSError:
                pass
            raise

    logging.info("Completed Qualcomm CDI generation")
    return 0

if __name__ == "__main__":
    sys.exit(main())
