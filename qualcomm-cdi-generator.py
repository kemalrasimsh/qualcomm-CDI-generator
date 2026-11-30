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
# A kind names the vendor whose interface the class is, and v4l2 is nobody's in
# particular: it is the kernel's own video interface, and nothing about the
# spec describing it is Qualcomm specific -- the same one describes the same
# nodes on any Linux host. It is emitted as linux.org/v4l2 and the hardware
# classes as qualcomm.com/<class>.
#
# A spec is named on disk after the vendor it is in as well, so the file
# holding a kind says which namespace it came from: linux.org/v4l2 is written
# to linux-v4l2.json beside the qualcomm.com/gpu in qualcomm-gpu.json (see
# class_vendor() and class_spec_filename()).
CDI_VENDOR = "qualcomm.com"
LINUX_VENDOR = "linux.org"
CLASS_VENDOR = {
    'v4l2': LINUX_VENDOR,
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

    what names the paths in the log lines.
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

    The device nodes a class passes through are group accessible rather than
    world accessible: a node the runtime bind-mounts rather than re-creating
    keeps the group the host gave it. Adding those gids to the container's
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
    parser.add_argument("-g", "--gid", type=gid_argument, default=None, metavar="GID", help="gid to grant via additionalGids, replacing the group read from each host device node; must be 1 or higher")
    parser.add_argument("-n", "--dry-run", action="store_true", help="Parse and probe devices but do not write any files")
    parser.add_argument("-v", "--verbose", action="count", default=0, help="Increase verbosity (-v, -vv)")
    return parser.parse_args()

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
                 else "from the host device nodes")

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
    dmaheap_cdi = []
    cdsps_cdi = []
    adsps_cdi = []
    gdsps_cdi = []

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

        cdi = build_cdi_spec(cdiclass, devices, enventries, mountentries,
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
