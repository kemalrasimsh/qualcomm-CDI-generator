# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Stand-alone unit tests for the Qualcomm CDI generator.

The tests are split in two groups:

  * Structural tests that exercise the spec-building helpers directly and need
    no external tooling.
  * Validation tests that write generated CDI JSON files and run the upstream
    'cdi' tool from the CNCF Container Device Interface project to confirm the
    output conforms to the CDI specification:
        https://github.com/cncf-tags/container-device-interface

The 'cdi' tool is located via the CDI_TOOL environment variable (an absolute
path to the binary) or, failing that, the first 'cdi' found on PATH. When the
tool cannot be found the validation tests are skipped rather than failed, so
the suite remains usable in environments where 'cdi' is not installed.

Run from the repository root with:

    python3 -m unittest discover -s tests -v

or point the suite at a freshly built tool:

    CDI_TOOL=/path/to/cdi python3 -m unittest discover -s tests -v
"""

import argparse
import fnmatch
import importlib.util
import io
import json
import logging
import os
import shutil
import stat as statmod
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


def _load_generator():
    """Import the generator script as a module despite its hyphenated name."""
    repo_root = Path(__file__).resolve().parent.parent
    script = repo_root / "qualcomm-cdi-generator.py"
    if not script.is_file():
        raise FileNotFoundError("generator script not found at %s" % script)
    spec = importlib.util.spec_from_file_location("qualcomm_cdi_generator", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _find_cdi_tool():
    """Return the path to the 'cdi' validation tool, or None if unavailable."""
    env_tool = os.environ.get("CDI_TOOL")
    if env_tool:
        # An explicitly configured tool that does not exist is a hard error:
        # the caller asked for a specific binary and we should not silently skip.
        if not (os.path.isfile(env_tool) and os.access(env_tool, os.X_OK)):
            raise FileNotFoundError("CDI_TOOL=%s is not an executable file" % env_tool)
        return env_tool
    return shutil.which("cdi")


gen = _load_generator()
CDI_TOOL = _find_cdi_tool()


# Device probes returned by a fully-populated synthetic host; used to drive
# main() deterministically regardless of the hardware the tests run on.
FAKE_NODES = {
    "/dev/dri/renderD*": ["/dev/dri/renderD128"],
    "/dev/dri/card*": ["/dev/dri/card0"],
    "/dev/kgsl-3d*": ["/dev/kgsl-3d0"],
    "/dev/video*": ["/dev/video0", "/dev/video1"],
    "/dev/dma_heap/*system": ["/dev/dma_heap/system"],
    "/dev/fastrpc-cdsp": ["/dev/fastrpc-cdsp"],
    "/dev/fastrpc-cdsp[0-9]": [],
    "/dev/fastrpc-adsp": ["/dev/fastrpc-adsp"],
    "/dev/fastrpc-adsp[0-9]": [],
    "/dev/fastrpc-gdsp[0-9]": ["/dev/fastrpc-gdsp0", "/dev/fastrpc-gdsp1"],
    "/usr/share/*/*/*/*/dsp/": [],
}

# The probes of one DSP class, so a test can present a host carrying that class
# and no other. Keyed by class because a class is globbed for the unindexed
# node the host spells for it as well as the indexed ones beside it.
FASTRPC_PROBES = {
    "fastrpc-cdsp": ("/dev/fastrpc-cdsp", "/dev/fastrpc-cdsp[0-9]"),
    "fastrpc-adsp": ("/dev/fastrpc-adsp", "/dev/fastrpc-adsp[0-9]"),
    "fastrpc-gdsp": ("/dev/fastrpc-gdsp[0-9]",),
}

# Every DSP probe reporting nothing, i.e. a board with no DSP node at all.
NO_FASTRPC_NODES = {probe: []
                    for probes in FASTRPC_PROBES.values()
                    for probe in probes}


# The file each class's spec is written to. A spec is named after the vendor
# namespace its 'kind' is in, so the three classes that are nobody's hardware
# in particular -- the kernel's video interface, and the sound server and the
# compositor reached over a socket -- are linux-<class>.json, and the Qualcomm
# hardware ones qualcomm-<class>.json.
#
# Spelled out rather than asked of the generator: a class moving from one
# namespace to the other renames the file a container runtime reads, so it has
# to be changed here too.
SPEC_FILES = {
    "gpu":          "qualcomm-gpu.json",
    "v4l2":         "linux-v4l2.json",
    "camera":       "qualcomm-camera.json",
    "audio":        "linux-audio.json",
    "display":      "linux-display.json",
    "dmaheap":      "qualcomm-dmaheap.json",
    "fastrpc-cdsp": "qualcomm-fastrpc-cdsp.json",
    "fastrpc-adsp": "qualcomm-fastrpc-adsp.json",
    "fastrpc-gdsp": "qualcomm-fastrpc-gdsp.json",
}

# Every CDI file a fully-populated synthetic host writes, which is one per
# class.
FAKE_CDI_FILES = sorted(SPEC_FILES.values())

# The classes whose specs carry device nodes, and so the files those entries
# are read back from: every class but the three socket-backed ones.
NODE_SPEC_FILES = [SPEC_FILES[cdiclass]
                   for cdiclass in ("v4l2", "gpu", "dmaheap", "fastrpc-cdsp",
                                    "fastrpc-adsp", "fastrpc-gdsp")]

# The devicetree node holding the board name, used to resolve the DSP firmware
# configuration and to set MACHINE_NAME.
DEVICETREE_MODEL = "/sys/firmware/devicetree/base/model"

# A synthetic board name, so a run on a real Qualcomm host resolves what the
# test asked for rather than what that board happens to be.
FAKE_MACHINE = "Synthetic Test Board"

# Host sockets the socket-backed classes look for. Keyed by class so a test can
# present or withhold each one; withheld means the server is not running. These
# are the per-user runtime paths, i.e. the fallback pattern of each class rather
# than the preferred system-wide one, which is the common session layout.
FAKE_SOCKETS = {
    "audio": "/run/user/1000/pulse/native",
    "camera": "/run/cam_server/le_camera_socket",
    "display": "/run/user/1000/wayland-0",
}

# The system-wide alternatives, matched by the first pattern of each class.
FAKE_SYSTEM_SOCKETS = {
    "audio": "/run/pulse/native",
    "display": "/run/wayland-0",
}

# Where each class's socket is presented inside the container: the system-wide
# /run location, for every host layout above. A host serving the socket from
# /run is mounted where it was found, a per-user one is lifted up to the same
# path, and a display socket is numbered from zero whatever the host called it,
# so the container resolves one path either way.
CONTAINER_SOCKETS = {
    "audio": "/run/pulse/native",
    "camera": "/run/cam_server/le_camera_socket",
    "display": "/run/wayland-0",
}


def path_matches(pattern, path):
    """Return whether path matches a glob pattern, component by component.

    A '*' must not span a '/', so '/run/user/*/wayland-*' does not match a
    socket several directories deeper than the pattern describes -- which is
    how glob treats a wildcard.

    This deliberately re-implements what the generator's glob_matches() does
    rather than calling it: it backs the fake glob the end-to-end tests run
    against, so sharing the implementation would make a bug in glob_matches
    produce a matching bug in the fixture and pass unnoticed.
    """
    patternparts = pattern.split("/")
    pathparts = path.split("/")
    return len(patternparts) == len(pathparts) and all(
        fnmatch.fnmatchcase(pathpart, patternpart)
        for patternpart, pathpart in zip(patternparts, pathparts))


def fake_stat(gids, fake_nodes=FAKE_NODES, sockets=()):
    """Return an os.stat replacement reporting controlled device node groups.

    The generator reads the owning group of the nodes it probes, and some of
    those paths (notably /dev/dri/renderD128) really do exist on a developer
    machine with whatever group that host happens to use. Stat the synthetic
    node list from a fixed mapping instead, so the resolved group is the one the
    test asked for rather than the test machine's.

    gids maps a node path to the gid to report; any other synthetic node or
    socket raises OSError as if it were absent, which is what the generator sees
    on a host where the class has no nodes. Every unrelated path (the temporary
    output directory, anything pathlib stats internally) goes to the real
    os.stat.

    The mode reported for a presented path is a socket's, since the sockets are
    what the generator type-checks; a '.lock' path is a regular file, which is
    what makes it something other than a socket to find_sockets().
    """
    real_stat = os.stat
    synthetic = {node for nodes in fake_nodes.values() for node in nodes}
    synthetic.update(sockets)

    def stat(path, *args, **kwargs):
        key = os.fspath(path) if isinstance(path, (str, os.PathLike)) else path

        if key in gids:
            st = mock.Mock()
            st.st_gid = gids[key]

            if key.endswith(".lock"):
                st.st_mode = statmod.S_IFREG
            else:
                st.st_mode = statmod.S_IFSOCK

            return st

        if key in sockets:
            st = mock.Mock()
            st.st_gid = gids.get(key, 0)
            st.st_mode = statmod.S_IFSOCK
            return st

        return real_stat(path, *args, **kwargs)

    return stat


def fake_stat_all(gid):
    """Map every synthetic node to one gid, for run_generator(node_gids=...)."""
    return {node: gid for nodes in FAKE_NODES.values() for node in nodes}


# Every probed node owned by group 110, for a run that wants one group on
# everything it finds.
ALL_NODES_GID = 110
ALL_NODES_STAT = fake_stat_all(ALL_NODES_GID)


def run_generator(extra_argv, fake_nodes=FAKE_NODES, node_gids=None,
                  sockets=(), devicetree=None, conffiles=None, symlinks=None):
    """Run main() with synthetic device discovery into a fresh argv.

    find_devicenodes is replaced with controlled node lists and the direct
    glob.glob() devicetree probe is stubbed empty, so the run does not depend
    on the host hardware. node_gids maps node paths to the group to report for
    them; nodes left out of it stat as absent, so no group is named for them at
    all.

    sockets lists the host sockets that exist for this run (paths, as in
    FAKE_SOCKETS.values()); any socket not listed is reported absent, which is
    what the generator sees when the host-side server is not running. The
    socket patterns are served from that list rather than stubbed out, so
    find_sockets() runs its real pattern-ordering and fallback logic against a
    controlled host layout.

    devicetree is the board name the host's devicetree model node holds; the
    default None presents a host with no model node at all. The fake node is
    read back NUL terminated, as the real one is.

    conffiles maps a hexagon-dsp configuration path to its contents, which is
    what the firmware directory is resolved from: the directories holding those
    paths are the conf.d this host appears to have, and nothing else is. The
    default None presents an image carrying no configuration at all.

    symlinks maps a path under /usr/lib/dsp to the real path it resolves to,
    standing in for what the rpcd services leave there. Paths not listed
    resolve to themselves, as a real file does.

    Returns main()'s exit code.
    """
    real_find = gen.find_devicenodes

    def fake_find(deviceglob):
        # Controlled lists for known probes; fall back to the real glob for
        # anything unexpected so a typo surfaces as a test error.
        return list(fake_nodes[deviceglob]) if deviceglob in fake_nodes \
            else real_find(deviceglob)

    real_glob = gen.glob.glob

    socketset = set(sockets)
    socketpatterns = {pattern for groups in gen.CLASS_SOCKET_GROUPS.values()
                      for group in groups for pattern in group}

    def fake_glob(pattern, *args, **kwargs):
        if pattern == DEVICETREE_MODEL:
            return [DEVICETREE_MODEL] if devicetree is not None else []
        # Serve the socket patterns from the presented set, so find_sockets()
        # runs its real pattern-ordering/fallback logic against a controlled
        # host layout instead of being stubbed out.
        if pattern in socketpatterns:
            return [path for path in socketset if path_matches(pattern, path)]
        # The hexagon-dsp conf.d listings come from the presented
        # configuration, so the real /usr/share of a Qualcomm host cannot
        # decide what a test resolves.
        if pattern.startswith(tuple(gen.DSP_CONF_DIRS)):
            return sorted(path for path in (conffiles or {})
                          if path_matches(pattern, path))
        if pattern == gen.DSP_SYMLINK_GLOB:
            return sorted(symlinks or ())
        return real_glob(pattern, *args, **kwargs)

    real_open = open

    def fake_open(path, *args, **kwargs):
        # The generator reads the model node directly; serve the presented
        # board name and leave every other open (the spec files it writes)
        # alone. A run presenting no board name reports the node absent, as a
        # host with no devicetree does.
        if path == DEVICETREE_MODEL and devicetree is None:
            raise FileNotFoundError(2, "No such file or directory", path)
        if path == DEVICETREE_MODEL:
            return io.StringIO(devicetree + "\u0000")
        # The hexagon-dsp configuration the firmware directory is resolved
        # from, served from the presented set.
        if path in (conffiles or {}):
            return io.StringIO(conffiles[path])
        if str(path).startswith(tuple(gen.DSP_CONF_DIRS)):
            raise FileNotFoundError(2, "No such file or directory", path)
        return real_open(path, *args, **kwargs)

    # Bound before patching: gen.os is the real os module, so the patches
    # below replace os.path.isdir and friends process-wide and a fallback
    # calling them by name would recurse into itself.
    real_isdir = os.path.isdir
    real_realpath = os.path.realpath
    real_exists = os.path.exists

    def fake_isdir(path):
        # The conf.d a host appears to have is the set of directories holding
        # the presented configuration, and the firmware directories are the
        # ones the presented symlinks resolve into.
        path = str(path)
        if path in gen.DSP_CONF_DIRS:
            return any(str(Path(conf).parent) == path
                       for conf in (conffiles or {}))
        if path.startswith("/usr/share/") or path.startswith(gen.DSP_ARCH_DIR):
            return path in {str(Path(t).parent.parent)
                            for t in (symlinks or {}).values()}
        return real_isdir(path)

    def fake_realpath(path, *args, **kwargs):
        if str(path) in (symlinks or {}):
            return (symlinks or {})[str(path)]
        return real_realpath(path, *args, **kwargs)

    def fake_exists(path):
        path = str(path)
        if path.startswith("/usr/share/") or path.startswith("/usr/lib/dsp"):
            return (path in (symlinks or {})
                    or path in (symlinks or {}).values())
        # The fastrpc nodes the ARCH_VER query probes are presented by
        # fake_nodes, not by the real /dev of the machine running the tests.
        if path.startswith("/dev/"):
            return path in {n for nodes in fake_nodes.values() for n in nodes}
        return real_exists(path)

    with mock.patch.object(gen, "find_devicenodes", fake_find), \
            mock.patch.object(gen.glob, "glob", fake_glob), \
            mock.patch.object(gen.os, "stat",
                              fake_stat(node_gids or {}, fake_nodes, socketset)), \
            mock.patch.object(gen.os.path, "isdir", fake_isdir), \
            mock.patch.object(gen.os.path, "realpath", fake_realpath), \
            mock.patch.object(gen.os.path, "exists", fake_exists), \
            mock.patch("builtins.open", fake_open), \
            mock.patch.object(sys, "argv", ["qualcomm-cdi-generator.py"] + extra_argv):
        # main() calls setup_logging(), which would print the generator's log
        # lines to the test console; keep the suite output clean by muting it.
        logging.disable(logging.CRITICAL)
        try:
            return gen.main()
        finally:
            logging.disable(logging.NOTSET)


class StructuralTests(unittest.TestCase):
    """Tests for the pure spec-building helpers; no external tooling needed."""

    def test_kind_and_version(self):
        spec = gen.build_cdi_spec("gpu", [], [])
        self.assertEqual(spec["cdiVersion"], gen.CDI_VERSION)
        self.assertEqual(spec["kind"], gen.CDI_VENDOR + "/gpu")

    def test_spec_version_supports_additional_gids(self):
        # additionalGids was introduced in CDI 0.7.0; emitting it under an
        # older version makes the spec fail validation.
        self.assertGreaterEqual(
            tuple(int(p) for p in gen.CDI_VERSION.split(".")), (0, 7, 0))

    def test_no_hooks_are_emitted(self):
        # Access is granted through additionalGids alone; the spec must never
        # ask the runtime to run a host-side hook script.
        spec = gen.build_cdi_spec("gpu", [], [])
        self.assertNotIn("hooks", spec.get("containerEdits", {}))

    def test_additional_gids_emitted_on_the_device(self):
        # The grant is on the device that hands over the node, so asking for
        # that device is what joins the group owning it.
        devices = gen.generate_devicenodes_cdi(
            "video", ["/dev/video0"], gidmap={"/dev/video0": 44})
        for device in devices:
            self.assertEqual(device["containerEdits"]["additionalGids"], [44],
                             device["name"])

    def test_additional_gids_omitted_when_empty(self):
        # An empty list must not leave a bare "additionalGids": [] behind.
        for gidmap in (None, {}):
            devices = gen.generate_devicenodes_cdi(
                "video", ["/dev/video0"], gidmap=gidmap)
            for device in devices:
                self.assertNotIn("additionalGids", device["containerEdits"],
                                 repr(gidmap))

    def test_no_spec_level_additional_gids_are_emitted(self):
        # The spec level applies to every device in the file, so a grant there
        # would put a container into groups it was handed no path for. The
        # groups are on the devices and the spec itself grants nothing.
        self.assertNotIn(
            "additionalGids",
            gen.build_cdi_spec(
                "v4l2",
                gen.generate_devicenodes_cdi("video", ["/dev/video0"],
                                             gidmap={"/dev/video0": 44}),
                []).get("containerEdits", {}))

    def test_additional_gids_are_the_groups_that_were_read(self):
        # The supplementary groups are the ones read off the device's paths, a
        # single gid or a list of them alike, and nothing is granted beside.
        self.assertEqual(gen.node_additional_gids([44]), [44])
        self.assertEqual(gen.node_additional_gids(44), [44])
        # Nothing read means nothing granted: there is no number to stand in
        # for a group that was not there to be read.
        self.assertEqual(gen.node_additional_gids(), [])
        self.assertEqual(gen.node_additional_gids([]), [])

    def test_node_gid_read_from_host_node(self):
        # The group comes from the device node on this board, not the built-in
        # per-class default: the same class is handed to a different group
        # depending on the target's udev rules.
        with mock.patch.object(gen.os, "stat",
                               fake_stat({"/dev/dri/renderD128": 110})):
            self.assertEqual(gen.node_gid_map("gpu", ["/dev/dri/renderD128"]),
                             {"/dev/dri/renderD128": 110})

    def test_node_gid_override_wins_over_host_node(self):
        stat = mock.Mock(side_effect=fake_stat({"/dev/dri/renderD128": 110}))
        with mock.patch.object(gen.os, "stat", stat):
            self.assertEqual(
                gen.node_gid_map("gpu", ["/dev/dri/renderD128"], 1001),
                {"/dev/dri/renderD128": 1001})
            # An explicit --gid short-circuits the probe entirely.
            stat.assert_not_called()

    def test_gid_override_below_one_is_rejected(self):
        # A gid of 0 is root, which is dropped from additionalGids and skipped
        # by the runtime, so --gid 0 would replace the host groups with nothing
        # at all; a negative gid is no group either. Both are refused by the
        # parser rather than generating a spec that grants nothing.
        for value in ("0", "-1", "-1000"):
            with self.assertRaises(argparse.ArgumentTypeError):
                gen.gid_argument(value)

        for value in ("1", "44", "1001"):
            self.assertEqual(gen.gid_argument(value), int(value))

    def test_gid_override_must_be_an_integer(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            gen.gid_argument("video")

    def test_a_node_without_a_readable_group_is_left_out(self):
        # A node that cannot be stat()ed -- it vanished between the glob and
        # the stat -- names no group: it is left out of the map rather than
        # carrying one picked for it.
        with mock.patch.object(gen.os, "stat", fake_stat({})):
            self.assertEqual(gen.node_gid_map("v4l2", ["/dev/video0"]), {})
        # No nodes at all means nothing to map.
        self.assertEqual(gen.node_gid_map("v4l2", []), {})
        self.assertEqual(gen.node_gid_map("v4l2", None), {})

    def test_node_gid_ignores_root_owned_node(self):
        # A root:root node has no group to join, and the runtime drops a 0
        # additionalGids entry, so honouring it would grant an unprivileged
        # container nothing. The node is left out of the map instead, and
        # nothing is substituted for the group it does not have.
        with mock.patch.object(gen.os, "stat",
                               fake_stat({"/dev/dma_heap/system": 0})):
            self.assertEqual(
                gen.node_gid_map("dmaheap", ["/dev/dma_heap/system"]), {})

    def test_node_gid_keeps_every_group_of_a_mixed_class(self):
        # One class can span several groups on a single board: a target may put
        # /dev/video32 in 'video' and a node alongside it in a vendor group.
        # Each node keeps the group that actually owns it rather than being
        # collapsed onto one winner.
        nodes = ["/dev/video32", "/dev/video33", "/dev/video34"]
        gids = {"/dev/video32": 44, "/dev/video33": 44, "/dev/video34": 1002}
        with mock.patch.object(gen.os, "stat", fake_stat(gids)):
            self.assertEqual(gen.node_gid_map("v4l2", nodes), gids)

    def test_additional_gids_grants_every_group_of_a_mixed_device(self):
        # additionalGids is an array while the gid is per node, so a device
        # handing over nodes in several groups must grant all of them.
        # Granting only the most common one leaves the differing nodes
        # unopenable.
        self.assertEqual(gen.node_additional_gids([44, 1002, 44]),
                         [44, 1002])
        # Order is stable and a root gid is still dropped from the set.
        self.assertEqual(gen.node_additional_gids([1002, 0, 44]),
                         [44, 1002])

    def test_additional_gids_drops_root(self):
        # The runtime skips a 0 gid, so emitting it would be a no-op entry.
        # A device can end up empty that way, nothing being granted on top of
        # what its paths are owned by.
        self.assertEqual(gen.node_additional_gids(0), [])
        self.assertEqual(gen.node_additional_gids([0]), [])

    def test_nothing_is_granted_beyond_the_groups_read(self):
        # A device names the groups owning the paths it hands over and no
        # group picked for the container. It is also what makes --gid a
        # replacement rather than an addition.
        self.assertEqual(gen.node_additional_gids([4242]), [4242])

    def test_no_group_is_invented_for_any_class(self):
        # There is no per-class fallback of any kind: what a device grants is
        # what was read off the host paths, so a class whose paths named no
        # group grants nothing and the container joins nothing for it. This
        # holds for every class alike -- none of them has a group of its own
        # compiled in here or looked up by name.
        with mock.patch.object(gen.os, "stat", fake_stat({})):
            for cdiclass in gen.KNOWN_CLASSES:
                gidmap = gen.node_gid_map(cdiclass, ["/dev/video0"])
                self.assertEqual(gidmap, {}, cdiclass)
                self.assertEqual(
                    gen.node_additional_gids(list(gidmap.values())), [],
                    cdiclass)

    def test_generated_note_lives_in_the_cdi_annotations_field(self):
        # The note rides in the spec's own 'annotations' map, the only field
        # CDI provides for it. An underscore-prefixed spelling of our own is an
        # unknown field and fails the whole spec to unmarshal.
        spec = gen.build_cdi_spec("gpu", [], [])
        self.assertNotIn("_annotations", spec)
        self.assertEqual(spec["annotations"],
                         gen.spec_annotations(gen.CDI_VENDOR))
        self.assertIn(gen.CDI_VENDOR + "/generated-by", spec["annotations"])

    def test_annotations_sit_above_the_devices(self):
        # The note stands in for the header comment JSON cannot carry, so it
        # has to serialise at the top of the file rather than wherever a dict
        # happens to put it. This is also the order the Spec struct declares.
        keys = list(gen.build_cdi_spec("gpu", [], []))
        self.assertEqual(keys[:3], ["cdiVersion", "kind", "annotations"])
        self.assertLess(keys.index("annotations"), keys.index("devices"))

    def test_annotation_keys_are_vendor_qualified(self):
        # Qualified so they read like the 'kind' they sit next to and cannot
        # collide with another tool's metadata on the same spec.
        for key in gen.spec_annotations(gen.CDI_VENDOR):
            self.assertTrue(key.startswith(gen.CDI_VENDOR + "/"), key)

    def test_annotation_keys_follow_the_vendor_of_their_spec(self):
        # The keys are qualified with the vendor of the spec they are emitted
        # on, so a linux.org spec carries no qualcomm.com metadata.
        spec = gen.build_cdi_spec("v4l2", [], [])
        self.assertEqual(spec["annotations"],
                         gen.spec_annotations(gen.LINUX_VENDOR))
        for key in spec["annotations"]:
            self.assertTrue(key.startswith(gen.LINUX_VENDOR + "/"), key)

    def test_every_class_names_its_own_vendor_in_the_kind(self):
        # A kind names the vendor whose interface the class is: the kernel's
        # video interface is linux.org, and the hardware classes qualcomm.com.
        for cdiclass, filename in sorted(SPEC_FILES.items()):
            vendor = (gen.LINUX_VENDOR if filename.startswith("linux-")
                      else gen.CDI_VENDOR)
            self.assertEqual(gen.build_cdi_spec(cdiclass, [], [])["kind"],
                             vendor + "/" + cdiclass, cdiclass)

    def test_a_spec_file_is_named_after_its_vendor(self):
        # The file name carries the vendor as well, so a 'kind' is readable off
        # the file holding it and a reader of /run/cdi sees which namespace
        # each spec is in without opening anything.
        for cdiclass, filename in sorted(SPEC_FILES.items()):
            self.assertEqual(
                gen.class_spec_filename(cdiclass, "qualcomm", ".json"),
                filename, cdiclass)

    def test_cdifilename_renames_only_the_qualcomm_specs(self):
        # --cdifilename sets the Qualcomm base name and renames those specs
        # with it; the other namespaces follow their own vendor instead, the
        # option being a base name rather than a prefix for every kind.
        self.assertEqual(gen.class_spec_filename("gpu", "custom", ".json"),
                         "custom-gpu.json")
        self.assertEqual(gen.class_spec_filename("v4l2", "custom", ".json"),
                         "linux-v4l2.json")

    def test_class_vendor_defaults_to_qualcomm(self):
        # Only the classes CLASS_VENDOR names are elsewhere; anything else,
        # including a class added later, is Qualcomm hardware.
        self.assertEqual(gen.class_vendor("v4l2"), gen.LINUX_VENDOR)
        for cdiclass in ("gpu", "dmaheap", "fastrpc-cdsp", "brandnew"):
            self.assertEqual(gen.class_vendor(cdiclass), gen.CDI_VENDOR,
                             cdiclass)

    def test_annotations_version_is_supported(self):
        # 'annotations' was added in CDI 0.6.0; emitting it under an older
        # version would make the spec fail validation.
        self.assertGreaterEqual(
            tuple(int(p) for p in gen.CDI_VERSION.split(".")), (0, 6, 0))

    def test_annotations_carry_no_timestamp_or_hostname(self):
        # Two runs probing the same devices must produce byte-identical files,
        # so a diff after an upgrade shows only what actually changed.
        self.assertEqual(gen.build_cdi_spec("gpu", [], []),
                         gen.build_cdi_spec("gpu", [], []))

    def test_mounts_attached_when_given(self):
        # build_cdi_spec attaches whatever mounts the caller passes; main()
        # decides what belongs to each class -- the DSP firmware for the
        # fastrpc classes, the sockets for the socket-backed ones.
        mounts = [{"hostPath": "/x", "containerPath": "/x", "options": ["ro", "bind"]}]
        for cdiclass in list(gen.KNOWN_CLASSES) + ["brandnew"]:
            spec = gen.build_cdi_spec(cdiclass, [], mounts)
            self.assertEqual(spec["containerEdits"]["mounts"], mounts, cdiclass)

    def test_mounts_omitted_when_empty(self):
        # A class with no mounts must not leave a bare "mounts": [] behind.
        for mounts in ([], None):
            spec = gen.build_cdi_spec("fastrpc-cdsp", [], mounts)
            self.assertNotIn("mounts", spec.get("containerEdits", {}),
                             repr(mounts))

    def test_no_spec_level_env_is_emitted(self):
        # A variable belongs to the device that mounts the socket it names, so
        # the spec itself sets none: there is no containerEdits.env for any
        # class, whatever it hands over.
        mounts = [{"hostPath": "/x", "containerPath": "/x", "options": ["ro", "bind"]}]
        for cdiclass in list(gen.KNOWN_CLASSES) + ["brandnew"]:
            spec = gen.build_cdi_spec(cdiclass, [], mounts)
            self.assertNotIn("env", spec["containerEdits"], cdiclass)

    def test_container_edits_omitted_when_there_is_nothing_to_say(self):
        # A class that mounts nothing leaves the whole map out rather than
        # carrying an empty one.
        spec = gen.build_cdi_spec("gpu", [], [])
        self.assertNotIn("containerEdits", spec)

    def test_the_spec_level_edits_carry_the_mounts_alone(self):
        # Only what belongs to every device of the class: the DSP firmware the
        # fastrpc classes mount by fixed path. Everything a single device hands
        # over rides on that device instead.
        mounts = [{"hostPath": "/x", "containerPath": "/x", "options": ["ro", "bind"]}]
        spec = gen.build_cdi_spec("fastrpc-cdsp", [], mounts)
        self.assertEqual(list(spec.get("containerEdits", {})), ["mounts"])

    def test_is_generated_cdi_recognises_this_tool_s_own_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / SPEC_FILES["gpu"]
            path.write_text(json.dumps(gen.build_cdi_spec("gpu", [], [])))
            self.assertTrue(gen.is_generated_cdi(path))

    def test_is_generated_cdi_rejects_anything_else(self):
        # A spec dropped in by hand or by another generator is not ours to
        # remove, and neither is a file that is not a spec at all.
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / SPEC_FILES["gpu"]
            for text in ('{"cdiVersion": "0.7.0", "kind": "qualcomm.com/gpu"}',
                         '{"annotations": {"other.com/generated-by": "someone"}}',
                         '{"annotations": "not even a map"}',
                         '{"annotations": {"qualcomm.com/generated-by": "nope"}}',
                         "not json at all",
                         ""):
                path.write_text(text)
                self.assertFalse(gen.is_generated_cdi(path), text[:40])
            # A path that is not there at all is not ours either.
            self.assertFalse(gen.is_generated_cdi(Path(d) / "absent.json"))

    def test_single_unnamed_node_has_no_index(self):
        # A lone node without a trailing number should not gain a '0' suffix.
        devices = gen.generate_devicenodes_cdi("dmaheap-system", ["/dev/dma_heap/system"])
        names = [d["name"] for d in devices]
        self.assertIn("dmaheap-system", names)
        self.assertIn("dmaheap-system:all", names)

    def test_each_dsp_class_takes_the_nodes_its_probes_name(self):
        # A class is globbed for the unindexed node the host spells for it and
        # for the indexed nodes beside it, so what reaches a spec is exactly
        # what those probes return and no path alongside them.
        for cdiclass, probes in FASTRPC_PROBES.items():
            self.assertTrue(probes, cdiclass)
            for probe in probes:
                self.assertIn(probe, FAKE_NODES, cdiclass)
                for node in FAKE_NODES[probe]:
                    self.assertTrue(node.startswith(probe.rstrip("[0-9]")),
                                    node)

    def test_a_multi_dsp_target_names_each_of_its_nodes(self):
        # A board carrying a second cdsp names it by the index it spells, and
        # the unindexed node beside it by its position among them.
        nodes = ["/dev/fastrpc-cdsp", "/dev/fastrpc-cdsp1"]
        devices = gen.generate_devicenodes_cdi("fastrpc-cdsp", nodes)
        named = {d["name"]: [n["path"]
                             for n in d["containerEdits"]["deviceNodes"]]
                 for d in devices}
        self.assertEqual(named["fastrpc-cdsp1"], ["/dev/fastrpc-cdsp1"])
        self.assertEqual(named["fastrpc-cdsp0"], ["/dev/fastrpc-cdsp"])
        self.assertEqual(sorted(named["fastrpc-cdsp:all"]), sorted(nodes))

    def test_the_gdsp_nodes_keep_the_index_the_host_spells(self):
        # The gdsp nodes are numbered on the host where the cdsp ones start
        # unindexed (/dev/fastrpc-gdsp0 next to /dev/fastrpc-gdsp1, as
        # gdsprpcd and gdsp1rpcd serve them), so the device names come from
        # those indexes.
        nodes = ["/dev/fastrpc-gdsp0", "/dev/fastrpc-gdsp1"]
        devices = gen.generate_devicenodes_cdi("fastrpc-gdsp", nodes)
        named = {d["name"]: [n["path"]
                             for n in d["containerEdits"]["deviceNodes"]]
                 for d in devices}
        self.assertEqual(named["fastrpc-gdsp0"], ["/dev/fastrpc-gdsp0"])
        self.assertEqual(named["fastrpc-gdsp1"], ["/dev/fastrpc-gdsp1"])
        self.assertEqual(sorted(named["fastrpc-gdsp:all"]), sorted(nodes))

    def test_every_node_of_a_class_is_in_the_spec(self):
        # What discovery found is what the spec carries: each node under its
        # own name and all of them in the catch-all, with nothing added and
        # nothing lost between the two.
        for nodes in (["/dev/fastrpc-adsp"],
                      ["/dev/fastrpc-adsp1"],
                      ["/dev/fastrpc-adsp", "/dev/fastrpc-adsp1"]):
            devices = gen.generate_devicenodes_cdi("fastrpc-adsp", nodes)
            emitted = {n["path"] for d in devices
                       for n in d["containerEdits"]["deviceNodes"]}
            self.assertEqual(emitted, set(nodes), nodes)

    def test_pernode_and_catchall_are_separable(self):
        # A class assembled from several globs calls this once per glob with
        # catchall=False, then once with pernode=False for the single ':all'
        # spanning the lot, so the catch-all is defined exactly once.
        nodes = ["/dev/dri/renderD128"]
        self.assertEqual(
            [d["name"] for d in
             gen.generate_devicenodes_cdi("renderD", nodes, catchall=False)],
            ["renderD128"])
        self.assertEqual(
            [d["name"] for d in
             gen.generate_devicenodes_cdi("render", nodes, pernode=False)],
            ["render:all"])

    def test_the_gpu_class_covers_the_whole_stack(self):
        # A container drawing on the GPU needs the render node, and one that
        # drives the display or talks to the Adreno kernel driver needs the
        # card and kgsl nodes beside it. Each is named on its own and gpu:all
        # hands over all three at once; render:all stays what it was.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d, "-C", "gpu"]), 0)
            spec = self._spec(d, SPEC_FILES["gpu"])
            named = {dev["name"]: [n["path"] for n in
                                   dev["containerEdits"]["deviceNodes"]]
                     for dev in spec["devices"]}
            self.assertEqual(named["renderD128"], ["/dev/dri/renderD128"])
            self.assertEqual(named["card0"], ["/dev/dri/card0"])
            self.assertEqual(named["kgsl-3d0"], ["/dev/kgsl-3d0"])
            self.assertEqual(named["render:all"], ["/dev/dri/renderD128"])
            self.assertEqual(sorted(named["gpu:all"]),
                             ["/dev/dri/card0", "/dev/dri/renderD128",
                              "/dev/kgsl-3d0"])

    def test_a_board_without_a_kgsl_node_still_gets_its_gpu(self):
        # The class is whatever of the stack the board carries; a missing node
        # drops out of gpu:all rather than taking the class with it.
        nodes = dict(FAKE_NODES, **{"/dev/kgsl-3d*": []})
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d, "-C", "gpu"], fake_nodes=nodes), 0)
            spec = self._spec(d, SPEC_FILES["gpu"])
            named = {dev["name"] for dev in spec["devices"]}
            self.assertEqual(named, {"renderD128", "card0", "render:all",
                                     "gpu:all"})

    def test_a_vendor_qualified_node_is_named_after_its_vendor(self):
        # /dev/dma_heap/qcom,system is the vendor's spelling of the plain
        # 'system' heap. Naming it after the vendor says which heap it is,
        # where a position in the glob ('dmaheap-system0') does not and moves
        # as soon as a node appears or goes away.
        devices = gen.generate_devicenodes_cdi(
            "dmaheap-system",
            ["/dev/dma_heap/system", "/dev/dma_heap/qcom,system"])
        self.assertEqual(
            [(d["name"], [n["path"] for n in d["containerEdits"]["deviceNodes"]])
             for d in devices],
            [("dmaheap-system-qcom", ["/dev/dma_heap/qcom,system"]),
             ("dmaheap-system", ["/dev/dma_heap/system"]),
             ("dmaheap-system:all", ["/dev/dma_heap/qcom,system",
                                     "/dev/dma_heap/system"])])

    def test_a_vendor_node_alone_is_still_named_after_the_vendor(self):
        # A board with only the vendor spelling gets the vendor name, not the
        # bare nickname: which heap it is stays visible either way.
        names = [d["name"] for d in gen.generate_devicenodes_cdi(
            "dmaheap-system", ["/dev/dma_heap/qcom,system"])]
        self.assertEqual(names, ["dmaheap-system-qcom", "dmaheap-system:all"])

    def test_two_vendor_nodes_get_distinct_names(self):
        names = [d["name"] for d in gen.generate_devicenodes_cdi(
            "dmaheap-system",
            ["/dev/dma_heap/qcom,system", "/dev/dma_heap/acme,system"])]
        self.assertEqual(names, ["dmaheap-system-acme", "dmaheap-system-qcom",
                                 "dmaheap-system:all"])

    def test_a_vendor_node_keeps_the_index_in_its_name(self):
        # A vendor spelling that also carries an index keeps both, so two of
        # them cannot collapse onto one name.
        names = [d["name"] for d in gen.generate_devicenodes_cdi(
            "dmaheap-system",
            ["/dev/dma_heap/qcom,system0", "/dev/dma_heap/qcom,system1"])]
        self.assertEqual(names, ["dmaheap-system-qcom0", "dmaheap-system-qcom1",
                                 "dmaheap-system:all"])

    def test_a_comma_is_only_a_vendor_when_something_precedes_it(self):
        # ',system' names no vendor; such a node falls back to the index rules
        # rather than producing a trailing '-'.
        names = [d["name"] for d in gen.generate_devicenodes_cdi(
            "dmaheap-system", ["/dev/dma_heap/,system"])]
        self.assertEqual(names, ["dmaheap-system", "dmaheap-system:all"])

    def test_only_character_devices_are_passed_through(self):
        # A glob over /dev matches whatever is there; a class is only ever
        # handed character devices, since a runtime cannot make a node of a
        # directory or a regular file.
        with tempfile.TemporaryDirectory() as d:
            node_dir = Path(d) / "dri"
            node_dir.mkdir()
            (node_dir / "card0").mkdir()
            (node_dir / "card1").write_text("not a node")
            self.assertEqual(
                gen.find_devicenodes(str(node_dir / "card*")), [])

    def test_written_specs_are_formatted(self):
        # The specs are read and diffed by hand on target, so they are written
        # indented and newline-terminated rather than as one long line.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d]), 0)
            files = sorted((Path(d) / "run" / "cdi").glob("*.json"))
            self.assertTrue(files)
            for path in files:
                text = path.read_text()
                self.assertTrue(text.endswith("\n"),
                                "%s does not end with a newline" % path.name)
                self.assertNotEqual(len(text.splitlines()), 1,
                                    "%s was written as a single line" % path.name)
                # Indentation is real nesting, not a stray leading space.
                self.assertIn('\n  "cdiVersion"', text)

    def test_formatted_output_round_trips(self):
        # Formatting must not alter what the spec says: the parsed file has to
        # equal the spec build_cdi_spec() produced.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d, "-C", "v4l2"]), 0)
            written = self._spec(d, SPEC_FILES["v4l2"])
            self.assertEqual(written, json.loads(json.dumps(written)))
            self.assertEqual(written["cdiVersion"], gen.CDI_VERSION)
            self.assertIn("devices", written)

    def test_two_runs_produce_identical_files(self):
        # Nothing run-specific is recorded, so a diff after an upgrade or a
        # hardware change shows only what actually changed.
        texts = []
        for _ in range(2):
            with tempfile.TemporaryDirectory() as d:
                self.assertEqual(run_generator(["-d", d]), 0)
                texts.append({p.name: p.read_text() for p in
                              (Path(d) / "run" / "cdi").glob("*.json")})
        self.assertEqual(texts[0], texts[1])

    def test_no_temporary_file_is_left_behind(self):
        # Each spec is written to a .tmp beside it and moved into place, so a
        # runtime watching the directory never sees a half-written file -- and
        # never sees the .tmp either once the run is done.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d]), 0)
            leftover = sorted(p.name for p in
                              (Path(d) / "run" / "cdi").iterdir()
                              if p.suffix == ".tmp")
            self.assertEqual(leftover, [])

    def test_a_stale_spec_is_removed(self):
        # A spec left by an earlier run advertises devices this host no longer
        # has, so a run that finds the class empty takes the file away rather
        # than leaving it to hand a container a node that is not there.
        nonodes = dict.fromkeys(FAKE_NODES, [])
        with tempfile.TemporaryDirectory() as d:
            cdi_dir = Path(d) / "run" / "cdi"
            cdi_dir.mkdir(parents=True)
            stale = cdi_dir / SPEC_FILES["gpu"]
            stale.write_text(json.dumps(gen.build_cdi_spec("gpu", [], [])))

            self.assertEqual(run_generator(["-d", d], fake_nodes=nonodes), 0)

            self.assertFalse(stale.exists(), "stale spec was not removed")

    def test_a_spec_this_tool_did_not_write_is_left_alone(self):
        # Only this tool's own annotation marks a file as ours to remove, so a
        # spec dropped in by hand or by another generator stays put even when
        # its name is one we would write.
        nonodes = dict.fromkeys(FAKE_NODES, [])
        foreign = '{"cdiVersion": "0.7.0", "kind": "qualcomm.com/gpu"}'
        with tempfile.TemporaryDirectory() as d:
            cdi_dir = Path(d) / "run" / "cdi"
            cdi_dir.mkdir(parents=True)
            theirs = cdi_dir / SPEC_FILES["gpu"]
            theirs.write_text(foreign)

            self.assertEqual(run_generator(["-d", d], fake_nodes=nonodes), 0)

            self.assertEqual(theirs.read_text(), foreign)

    def test_a_dry_run_removes_nothing(self):
        # -n reports what it would write and remove; the output directory is
        # left exactly as it was found, a stale spec included.
        nonodes = dict.fromkeys(FAKE_NODES, [])
        with tempfile.TemporaryDirectory() as d:
            cdi_dir = Path(d) / "run" / "cdi"
            cdi_dir.mkdir(parents=True)
            stale = cdi_dir / SPEC_FILES["gpu"]
            stale.write_text(json.dumps(gen.build_cdi_spec("gpu", [], [])))
            before = stale.read_text()

            self.assertEqual(run_generator(["-d", d, "-n"],
                                           fake_nodes=nonodes), 0)

            self.assertEqual([p.name for p in cdi_dir.iterdir()],
                             [SPEC_FILES["gpu"]])
            self.assertEqual(stale.read_text(), before)

    def test_a_host_without_a_dsp_still_gets_its_other_classes(self):
        # No class depends on another. A board with no fastrpc node is still a
        # target for everything that has nothing to do with the DSP, so only
        # the fastrpc specs are left out, for want of a device node.
        nodsp = dict(FAKE_NODES, **NO_FASTRPC_NODES)
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d], fake_nodes=nodsp), 0)
            written = sorted(p.name for p in
                             (Path(d) / "run" / "cdi").glob("*.json"))
            self.assertEqual(written, [name for name in written
                                       if "fastrpc" not in name])
            self.assertIn(SPEC_FILES["gpu"], written)
            self.assertIn(SPEC_FILES["v4l2"], written)
            self.assertIn(SPEC_FILES["dmaheap"], written)

    def test_a_host_with_one_dsp_still_gets_every_class(self):
        # The gate is "no DSP at all": a board with the compute DSP alone, or
        # the audio one alone, is still a target and gets the full set.
        for present, probes in FASTRPC_PROBES.items():
            onedsp = dict(FAKE_NODES, **NO_FASTRPC_NODES)
            for probe in probes:
                onedsp[probe] = FAKE_NODES[probe]
            with tempfile.TemporaryDirectory() as d:
                self.assertEqual(
                    run_generator(["-d", d], fake_nodes=onedsp), 0)
                written = sorted(p.name for p in
                                 (Path(d) / "run" / "cdi").glob("*.json"))
                self.assertIn(SPEC_FILES["gpu"], written, present)
                self.assertIn(SPEC_FILES[present], written, present)

    def test_classes_scopes_the_files_written(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d, "--classes", "fastrpc-cdsp"]), 0)
            written = sorted(p.name for p in
                             (Path(d) / "run" / "cdi").glob("*.json"))
            self.assertEqual(written, [SPEC_FILES["fastrpc-cdsp"]])

    def test_a_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d, "-n"]), 0)
            self.assertFalse((Path(d) / "run" / "cdi").exists())

    def test_classes_leaves_the_specs_it_was_not_asked_for_alone(self):
        # A class left out of --classes is not written and not removed either,
        # so a run scoped to one class cannot clear the specs another run
        # generated. Only a class the run was asked for is reconsidered.
        nonodes = dict.fromkeys(FAKE_NODES, [])
        others = [f for f in FAKE_CDI_FILES
                  if f != SPEC_FILES["fastrpc-cdsp"]]
        with tempfile.TemporaryDirectory() as d:
            cdi_dir = Path(d) / "run" / "cdi"
            cdi_dir.mkdir(parents=True)
            for filename in others:
                (cdi_dir / filename).write_text(
                    json.dumps(gen.build_cdi_spec("gpu", [], [])))

            self.assertEqual(
                run_generator(["-d", d, "--classes", "fastrpc-cdsp"],
                              fake_nodes=nonodes), 0)

            kept = sorted(p.name for p in cdi_dir.glob("*.json"))
            self.assertEqual(kept, sorted(others))

    def _spec(self, destdir, filename):
        return json.loads((Path(destdir) / "run" / "cdi" / filename).read_text())

    def _device_gids(self, spec):
        """Map every device of a spec to the groups it grants."""
        return {device["name"]:
                device["containerEdits"].get("additionalGids", [])
                for device in spec["devices"]}

    def test_no_hook_script_is_written(self):
        # The run writes specs and nothing else. Writing to /bin fails outright
        # on a target whose platform filesystem is read-only, which left the
        # service dead and no CDI files at all; nothing outside the output
        # directory is touched now.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d]), 0)
            self.assertFalse((Path(d) / "bin").exists(),
                             "nothing may be written outside the CDI directory")
            self.assertEqual([p.name for p in Path(d).iterdir()], ["run"])

    def test_generated_files_have_no_hooks(self):
        # No spec may carry a createContainer hook, and none may name the
        # script that used to relax the host nodes to 0666.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d]), 0)
            for filename in NODE_SPEC_FILES:
                spec = self._spec(d, filename)
                self.assertNotIn("hooks", spec.get("containerEdits", {}),
                                 filename)
                self.assertNotIn("vendorhook", json.dumps(spec), filename)

    def test_generated_files_carry_additional_gids(self):
        # Each device grants the groups owning its own nodes, so the container
        # can reach what it is given without any host-side permission change,
        # and grants nothing else. The numbers are the board's: a target under
        # another image numbers these groups differently and the spec follows
        # it, nothing here being compiled in.
        with tempfile.TemporaryDirectory() as d:
            nodegids = {"/dev/video0": 44, "/dev/video1": 44,
                        "/dev/dri/renderD128": 993, "/dev/dri/card0": 993,
                        "/dev/kgsl-3d0": 993,
                        "/dev/dma_heap/system": 992,
                        "/dev/fastrpc-cdsp": 999,
                        "/dev/fastrpc-adsp": 999,
                        "/dev/fastrpc-gdsp0": 999,
                        "/dev/fastrpc-gdsp1": 999}
            self.assertEqual(run_generator(["-d", d], node_gids=nodegids), 0)
            for cdiclass, granted in (("v4l2", [44]), ("gpu", [993]),
                                      ("dmaheap", [992]),
                                      ("fastrpc-cdsp", [999]),
                                      ("fastrpc-adsp", [999]),
                                      ("fastrpc-gdsp", [999])):
                filename = SPEC_FILES[cdiclass]
                granting = self._device_gids(self._spec(d, filename))
                self.assertTrue(granting, filename)
                # One group per class on this host, so every device of the
                # class grants it -- and no device is left granting nothing.
                for name, gids in granting.items():
                    self.assertEqual(gids, granted,
                                     "%s: %s" % (filename, name))

    def test_a_device_grants_only_the_groups_of_its_own_nodes(self):
        # The GPU class spans two groups here: the render node is in 'render'
        # and the card node in 'video'. A container asking for 'renderD128'
        # joins the group owning that node and not the other, which a grant on
        # the spec would have given it whatever it asked for. The catch-alls
        # hand over both nodes and so grant both groups.
        with tempfile.TemporaryDirectory() as d:
            nodegids = {"/dev/dri/renderD128": 993, "/dev/dri/card0": 44,
                        "/dev/kgsl-3d0": 993}
            self.assertEqual(run_generator(["-d", d], node_gids=nodegids), 0)
            granting = self._device_gids(self._spec(d, SPEC_FILES["gpu"]))
            self.assertEqual(granting["renderD128"], [993])
            self.assertEqual(granting["card0"], [44])
            self.assertEqual(granting["kgsl-3d0"], [993])
            self.assertEqual(granting["render:all"], [993])
            self.assertEqual(granting["gpu:all"], [44, 993])

    def test_a_host_whose_nodes_name_no_group(self):
        # Nodes that could not be stat()ed name no group, and nothing stands
        # in for one: no device grants one rather than a number being picked
        # for the container, and the spec itself grants nothing either.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d]), 0)
            spec = self._spec(d, SPEC_FILES["v4l2"])
            self.assertNotIn("additionalGids", spec.get("containerEdits", {}))
            for device in spec["devices"]:
                self.assertNotIn("additionalGids", device["containerEdits"],
                                 device["name"])

    def test_no_spec_grants_a_group_at_the_spec_level(self):
        # The spec level applies to every device in the file, so a grant there
        # would put a container into groups it was handed no path for. Every
        # group is on the device whose paths it owns.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d], node_gids=ALL_NODES_STAT,
                              sockets=FAKE_SOCKETS.values()), 0)
            for path in sorted((Path(d) / "run" / "cdi").glob("*.json")):
                spec = json.loads(path.read_text())
                self.assertNotIn("additionalGids",
                                 spec.get("containerEdits", {}), path.name)

    def test_gid_override_reaches_additional_gids(self):
        # --gid is what names a group for a path that has none of its own, and
        # it reaches every device since it replaces the group of every path.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d, "--gid", "1234"]), 0)
            for cdiclass in ("gpu", "v4l2", "dmaheap"):
                granting = self._device_gids(
                    self._spec(d, SPEC_FILES[cdiclass]))
                self.assertTrue(granting, cdiclass)
                for name, gids in granting.items():
                    self.assertEqual(gids, [1234],
                                     "%s: %s" % (cdiclass, name))

    def test_gid_override_beats_host_node_group(self):
        # It replaces the group read from every path rather than adding to it,
        # so every device grants exactly the one group asked for.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d, "--gid", "1234"],
                              node_gids=ALL_NODES_STAT), 0)
            granting = self._device_gids(self._spec(d, SPEC_FILES["gpu"]))
            self.assertTrue(granting)
            for name, gids in granting.items():
                self.assertEqual(gids, [1234], name)


@unittest.skipIf(CDI_TOOL is None,
                 "cdi tool not found (set CDI_TOOL or put 'cdi' on PATH)")
class ValidationTests(unittest.TestCase):
    """Validate generated CDI JSON with the upstream 'cdi' tool.

    'cdi validate' checks each spec against the CDI JSON schema; it does not
    require the referenced device nodes to exist, so synthetic node lists give
    deterministic results independent of the host hardware.
    """

    def _validate_dir(self, spec_dir):
        """Run 'cdi validate' against spec_dir; return (returncode, output)."""
        proc = subprocess.run(
            [CDI_TOOL, "validate", "--spec-dirs", str(spec_dir)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            universal_newlines=True,
        )
        return proc.returncode, proc.stdout

    def _write_spec(self, spec_dir, cdiclass, spec):
        path = Path(spec_dir) / (SPEC_FILES[cdiclass])
        with open(path, "w") as f:
            json.dump(spec, f)
        return path

    def _assert_valid(self, spec_dir):
        rc, out = self._validate_dir(spec_dir)
        self.assertEqual(rc, 0, "cdi validate reported errors:\n%s" % out)

    def test_gpu_spec_validates(self):
        # The nodes span two groups, so the per-node devices each grant one and
        # the catch-all grants both: a device-level containerEdits.additionalGids
        # the schema has to accept.
        nodes = ["/dev/dri/renderD128", "/dev/dri/renderD129"]
        devices = gen.generate_devicenodes_cdi(
            "renderD", nodes, gidmap={nodes[0]: 110, nodes[1]: 44})
        self.assertTrue(
            all("additionalGids" in d["containerEdits"] for d in devices))
        spec = gen.build_cdi_spec("gpu", devices, [])
        with tempfile.TemporaryDirectory() as d:
            self._write_spec(d, "gpu", spec)
            self._assert_valid(d)

    def test_v4l2_spec_validates(self):
        nodes = ["/dev/video%d" % i for i in range(5)]
        devices = gen.generate_devicenodes_cdi(
            "video", nodes, gidmap={node: 44 for node in nodes})
        spec = gen.build_cdi_spec("v4l2", devices, [])
        with tempfile.TemporaryDirectory() as d:
            self._write_spec(d, "v4l2", spec)
            self._assert_valid(d)

    def test_spec_without_any_group_validates(self):
        # A host whose nodes named no group emits no additionalGids and no gid
        # on the entries, which has to validate just as well.
        nodes = ["/dev/video%d" % i for i in range(5)]
        devices = gen.generate_devicenodes_cdi("video", nodes)
        for device in devices:
            self.assertNotIn("additionalGids", device["containerEdits"])
        spec = gen.build_cdi_spec("v4l2", devices, [])
        with tempfile.TemporaryDirectory() as d:
            self._write_spec(d, "v4l2", spec)
            self._assert_valid(d)

    def test_dmaheap_spec_validates(self):
        devices = gen.generate_devicenodes_cdi(
            "dmaheap-system", ["/dev/dma_heap/system"],
            gidmap={"/dev/dma_heap/system": 1000})
        spec = gen.build_cdi_spec("dmaheap", devices, [])
        with tempfile.TemporaryDirectory() as d:
            self._write_spec(d, "dmaheap", spec)
            self._assert_valid(d)

    def test_fastrpc_spec_with_mounts_validates(self):
        # The one class with a spec-level containerEdits: the firmware mounts
        # belong to every device, while the groups are on the devices.
        nodes = ["/dev/fastrpc-cdsp", "/dev/fastrpc-cdsp-secure"]
        devices = gen.generate_devicenodes_cdi(
            "fastrpc-cdsp", nodes, gidmap={node: 999 for node in nodes})
        mounts = [{"hostPath": "/usr/share/foo/bar/1.0/aarch64/dsp/",
                   "containerPath": "/usr/share/foo/bar/1.0/aarch64/dsp/",
                   "options": ["nosuid", "ro", "bind"]}]
        spec = gen.build_cdi_spec("fastrpc-cdsp", devices, mounts)
        self.assertEqual(list(spec["containerEdits"]), ["mounts"])
        with tempfile.TemporaryDirectory() as d:
            self._write_spec(d, "fastrpc-cdsp", spec)
            self._assert_valid(d)

    def test_socket_spec_with_device_level_env_validates(self):
        # The variables and the groups ride on the devices rather than on the
        # spec, so it is a device-level containerEdits.env and
        # containerEdits.additionalGids the schema has to accept.
        sockets = ["/run/user/1000/wayland-0", "/run/user/1001/wayland-0"]
        devices = gen.generate_sockets_cdi(
            "display", sockets, {sockets[0]: 1000, sockets[1]: 1001})
        self.assertTrue(all("env" in d["containerEdits"] for d in devices))
        self.assertTrue(
            all("additionalGids" in d["containerEdits"] for d in devices))
        spec = gen.build_cdi_spec("display", devices, [])
        with tempfile.TemporaryDirectory() as d:
            self._write_spec(d, "display", spec)
            self._assert_valid(d)

    def test_fastrpc_spec_with_empty_mounts_validates(self):
        # When no DSP firmware is found the generator still emits "mounts": [].
        devices = gen.generate_devicenodes_cdi("fastrpc-adsp", ["/dev/fastrpc-adsp"])
        spec = gen.build_cdi_spec("fastrpc-adsp", devices, [])
        with tempfile.TemporaryDirectory() as d:
            self._write_spec(d, "fastrpc-adsp", spec)
            self._assert_valid(d)

    def test_full_generator_run_validates(self):
        # Drive main() end to end with synthetic device discovery so every class
        # is produced, then validate the whole set of written files together.
        # The sockets are presented too, so the socket-backed specs go through
        # the validator alongside the device-node ones.
        with tempfile.TemporaryDirectory() as d:
            rc = run_generator(["-d", d], sockets=FAKE_SOCKETS.values())

            self.assertEqual(rc, 0)
            cdi_dir = Path(d) / "run" / "cdi"
            written = sorted(p.name for p in cdi_dir.glob("*.json"))
            # Asked of the fixture rather than spelled out, so a class added
            # later is covered here without a second list to keep in step.
            self.assertEqual(written, sorted(FAKE_CDI_FILES))
            self._assert_valid(cdi_dir)

    def test_malformed_spec_is_rejected(self):
        # Negative control: confirm the validator actually fails on a bad spec,
        # so a passing run above means something.
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "qualcomm-bad.json"
            with open(bad, "w") as f:
                # 'devices' must be an array; null is invalid per the schema.
                json.dump({"cdiVersion": gen.CDI_VERSION,
                           "kind": gen.CDI_VENDOR + "/bad",
                           "devices": None}, f)
            rc, out = self._validate_dir(d)
            self.assertNotEqual(rc, 0,
                                "cdi validate unexpectedly accepted a malformed spec:\n%s" % out)


if __name__ == "__main__":
    unittest.main()


class SocketLookupTests(unittest.TestCase):
    """Tests for which host socket each class picks up, and in what order."""

    def _find(self, cdiclass, sockets):
        socketset = set(sockets)

        def fake_glob(pattern, *args, **kwargs):
            return [p for p in socketset if path_matches(pattern, p)]

        with mock.patch.object(gen.glob, "glob", fake_glob), \
                mock.patch.object(gen.os, "stat",
                                  fake_stat({}, {}, socketset)):
            return gen.find_sockets(cdiclass)

    def test_a_class_with_no_socket_is_skipped(self):
        # The server is not running, so there is nothing for the container to
        # connect to; this is the socket equivalent of an empty node glob.
        for cdiclass in ("audio", "camera", "display"):
            self.assertEqual(self._find(cdiclass, []), [], cdiclass)

    def test_the_per_user_socket_is_the_fallback(self):
        for cdiclass, path in FAKE_SOCKETS.items():
            self.assertEqual(self._find(cdiclass, [path]), [path], cdiclass)

    def test_a_system_wide_socket_wins_over_the_per_user_one(self):
        # A host exposing both contributes only the system-wide socket: the
        # first pattern that matches anything wins and the fallback is skipped.
        for cdiclass, systempath in FAKE_SYSTEM_SOCKETS.items():
            both = [systempath, FAKE_SOCKETS[cdiclass]]
            self.assertEqual(self._find(cdiclass, both), [systempath],
                             cdiclass)

    def test_both_audio_families_are_collected(self):
        # PulseAudio and PipeWire are separate groups, so a host running both
        # contributes both; the preference is within a group, not across them.
        found = self._find("audio", ["/run/user/1000/pulse/native",
                                     "/run/user/1000/pipewire-0"])
        self.assertEqual(sorted(found), ["/run/user/1000/pipewire-0",
                                         "/run/user/1000/pulse/native"])

    def test_a_lock_file_is_not_a_socket(self):
        # A compositor keeps a '<socket>.lock' beside every socket it serves,
        # and the class glob matches both. Mounting the lock would hand the
        # container a path no client connects to.
        found = self._find("display", ["/run/user/1000/wayland-0",
                                       "/run/user/1000/wayland-0.lock"])
        self.assertEqual(found, ["/run/user/1000/wayland-0"])

    def test_a_runtime_dir_with_only_a_lock_is_not_a_compositor(self):
        # A leftover lock and no socket means no compositor, so the pattern
        # must not count as matched.
        self.assertEqual(
            self._find("display", ["/run/user/1000/wayland-0.lock"]), [])

    def test_the_pipewire_manager_socket_is_not_mounted(self):
        # '<socket>-manager' is a session manager's interface rather than
        # where a client connects.
        found = self._find("audio", ["/run/user/1000/pipewire-0",
                                     "/run/user/1000/pipewire-0-manager"])
        self.assertEqual(found, ["/run/user/1000/pipewire-0"])

    def test_every_session_is_passed_through(self):
        # Two users logged in means two compositors worth reaching, not one
        # chosen session.
        found = self._find("display", ["/run/user/1001/wayland-0",
                                       "/run/user/1000/wayland-0"])
        self.assertEqual(found, ["/run/user/1000/wayland-0",
                                 "/run/user/1001/wayland-0"])

    def test_sessions_are_ordered_by_uid_and_not_by_path(self):
        # The paths sort as strings, where /run/user/10000 comes before
        # /run/user/1002; the uid is what decides the order.
        found = self._find("display", ["/run/user/10000/wayland-0",
                                       "/run/user/1002/wayland-0"])
        self.assertEqual(found, ["/run/user/1002/wayland-0",
                                 "/run/user/10000/wayland-0"])

    def test_a_system_wide_socket_sorts_ahead_of_any_session(self):
        self.assertIsNone(gen.socket_runtime_uid("/run/wayland-0"))
        self.assertEqual(gen.socket_runtime_uid("/run/user/1000/wayland-0"),
                         1000)
        # A non-numeric component is not a session directory.
        self.assertIsNone(gen.socket_runtime_uid("/run/user/weston/wayland-0"))
        self.assertLess(gen.socket_session_order("/run/wayland-0"),
                        gen.socket_session_order("/run/user/0/wayland-0"))

    def test_a_wildcard_does_not_span_a_directory(self):
        # '/run/user/*/wayland-*' must not match a socket deeper than it says.
        self.assertTrue(gen.glob_matches("/run/user/*/wayland-*",
                                         "/run/user/1000/wayland-0"))
        self.assertFalse(gen.glob_matches("/run/user/*/wayland-*",
                                          "/run/user/1000/sub/wayland-0"))


class SocketMountTests(unittest.TestCase):
    """Tests for where each host socket is mounted inside the container."""

    def _paths(self, sockets):
        return [(m["hostPath"], m["containerPath"])
                for m in gen.generate_mounts_cdi(sockets)]

    def test_a_per_user_socket_is_lifted_to_its_run_path(self):
        # Nothing in the container looks under /run/user/<uid>, and the host
        # uid has no meaning inside it.
        self.assertEqual(
            self._paths(["/run/user/1000/pulse/native"]),
            [("/run/user/1000/pulse/native", "/run/pulse/native")])
        self.assertEqual(
            self._paths(["/run/user/1000/pipewire-0"]),
            [("/run/user/1000/pipewire-0", "/run/pipewire/pipewire-0")])

    def test_the_pipewire_sockets_are_numbered_from_zero(self):
        # Each PipeWire instance numbers its own sockets, so every session
        # called its first one pipewire-0; the container sees a dense sequence.
        hosts = ["/run/user/100%d/pipewire-0" % n for n in range(5)]
        self.assertEqual(
            [container for _, container in self._paths(hosts)],
            ["/run/pipewire/pipewire-%d" % n for n in range(5)])

    def test_a_pipewire_socket_is_renumbered_not_carried_over(self):
        # A host whose only PipeWire socket is pipewire-3 presents it as
        # pipewire-0, so PIPEWIRE_REMOTE names a socket that is mounted.
        self.assertEqual(
            self._paths(["/run/pipewire/pipewire-3"]),
            [("/run/pipewire/pipewire-3", "/run/pipewire/pipewire-0")])

    def test_two_pipewire_sockets_of_one_session_stay_distinct(self):
        self.assertEqual(
            [container for _, container in
             self._paths(["/run/user/1000/pipewire-0",
                          "/run/user/1000/pipewire-1"])],
            ["/run/pipewire/pipewire-0", "/run/pipewire/pipewire-1"])

    def test_a_system_wide_socket_keeps_its_own_path(self):
        self.assertEqual(
            self._paths(["/run/pulse/native"]),
            [("/run/pulse/native", "/run/pulse/native")])
        self.assertEqual(
            self._paths(["/run/cam_server/le_camera_socket"]),
            [("/run/cam_server/le_camera_socket",
              "/run/cam_server/le_camera_socket")])

    def test_the_mounts_are_read_write(self):
        # A unix socket is useless to a client that cannot write to it.
        mount = gen.generate_mounts_cdi(["/run/pulse/native"])[0]
        self.assertEqual(mount["options"], list(gen.SOCKET_MOUNT_OPTIONS))
        self.assertIn("rw", mount["options"])
        self.assertIn("nosuid", mount["options"])
        self.assertIn("noexec", mount["options"])

    def test_the_display_sockets_are_numbered_from_zero(self):
        # The container sees a dense sequence whatever each compositor called
        # its own sockets, so the nth display of the host is wayland-<n-1>
        # inside and WAYLAND_DISPLAY=wayland-0 always names a mounted socket.
        hosts = ["/run/user/1000/wayland-0", "/run/user/1000/wayland-1",
                 "/run/user/1001/wayland-0", "/run/user/1001/wayland-1",
                 "/run/user/1002/wayland-0", "/run/user/1002/wayland-1"]
        self.assertEqual(
            [container for _, container in self._paths(hosts)],
            ["/run/wayland-%d" % n for n in range(6)])

    def test_two_sessions_numbering_from_zero_do_not_collide(self):
        # Each compositor numbers its own sockets, so both call their first
        # one wayland-0; renumbering is what keeps them apart.
        self.assertEqual(
            self._paths(["/run/user/1000/wayland-0",
                         "/run/user/1001/wayland-0"]),
            [("/run/user/1000/wayland-0", "/run/wayland-0"),
             ("/run/user/1001/wayland-0", "/run/wayland-1")])

    def test_a_display_socket_is_renumbered_not_carried_over(self):
        # A compositor that started on wayland-1 has no wayland-0 at all; the
        # container still sees its display as wayland-0.
        self.assertEqual(
            self._paths(["/run/user/1000/wayland-1"]),
            [("/run/user/1000/wayland-1", "/run/wayland-0")])

    def test_a_system_wide_display_socket_is_numbered_too(self):
        self.assertEqual(self._paths(["/run/wayland-0"]),
                         [("/run/wayland-0", "/run/wayland-0")])
        self.assertEqual(self._paths(["/run/wayland-3"]),
                         [("/run/wayland-3", "/run/wayland-0")])

    def test_the_audio_sockets_of_two_sessions_are_suffixed(self):
        # 'native' is a constant, so the uid was all that told the two apart;
        # the second is suffixed rather than shadowing the first.
        self.assertEqual(
            self._paths(["/run/user/1000/pulse/native",
                         "/run/user/1001/pulse/native"]),
            [("/run/user/1000/pulse/native", "/run/pulse/native"),
             ("/run/user/1001/pulse/native", "/run/pulse/native-1")])

    def test_further_audio_sessions_each_get_their_own_suffix(self):
        # 'native' has no number in it to renumber, so the sessions after the
        # first are told apart by the suffix.
        hosts = ["/run/user/100%d/pulse/native" % n for n in range(5)]
        self.assertEqual(
            [c for _, c in self._paths(hosts)],
            ["/run/pulse/native"]
            + ["/run/pulse/native-%d" % n for n in range(1, 5)])

    def test_only_the_basename_is_suffixed(self):
        # The mount point's own name has to be distinct; suffixing the
        # directory would put the socket where the container does not look.
        self.assertEqual(
            gen.unique_container_path("/run/pulse/native",
                                      {"/run/pulse/native"}),
            "/run/pulse/native-1")
        self.assertEqual(
            gen.unique_container_path("/run/pulse/native", set()),
            "/run/pulse/native")

    def test_an_unexpected_collision_is_logged_rather_than_suffixed(self):
        # The camera socket is neither renumbered nor suffixed, so a host that
        # manages to serve one basename twice gets the later mount shadowing
        # the earlier and a warning saying so.
        self.assertFalse(gen.socket_suffixed_on_collision(
            "/run/cam_server/le_camera_socket"))
        self.assertTrue(gen.socket_suffixed_on_collision(
            "/run/user/1000/pulse/native"))
        # The renumbered sockets never reach the collision path at all, and
        # the PulseAudio one is never renumbered.
        for socket in ("/run/user/1000/wayland-0",
                       "/run/user/1000/pipewire-0",
                       "/run/pipewire/pipewire-0"):
            self.assertIsNotNone(gen.socket_renumber_template(socket), socket)
            self.assertFalse(gen.socket_suffixed_on_collision(socket), socket)
        self.assertIsNone(gen.socket_renumber_template(
            "/run/user/1000/pulse/native"))

    def test_no_mount_exposes_a_host_uid_to_the_container(self):
        hosts = ["/run/user/1000/pulse/native", "/run/user/1001/wayland-0",
                 "/run/user/1000/pipewire-0"]
        for _, container in self._paths(hosts):
            self.assertNotIn("/run/user/", container)


class SocketClassTests(unittest.TestCase):
    """End-to-end tests for the camera, audio and display classes."""

    def _spec(self, destdir, filename):
        return json.loads((Path(destdir) / "run" / "cdi" / filename).read_text())

    def _devices(self, spec):
        return {d["name"]: d["containerEdits"].get("mounts", [])
                for d in spec["devices"]}

    def test_each_socket_class_is_written_when_its_server_runs(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d], sockets=FAKE_SOCKETS.values()), 0)
            for cdiclass in ("camera", "audio", "display"):
                spec = self._spec(d, SPEC_FILES[cdiclass])
                self.assertEqual(spec["kind"],
                                 gen.class_vendor(cdiclass) + "/" + cdiclass)

    def test_a_socket_class_is_skipped_when_its_server_does_not_run(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d], sockets=[]), 0)
            written = {p.name for p in (Path(d) / "run" / "cdi").glob("*.json")}
            for cdiclass in ("camera", "audio", "display"):
                self.assertNotIn(SPEC_FILES[cdiclass], written, cdiclass)

    def test_a_socket_class_carries_no_device_nodes(self):
        # The socket is the whole resource; the mount rides on the device
        # entry, so asking for the device is what bind-mounts it.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d], sockets=FAKE_SOCKETS.values()), 0)
            for cdiclass in ("camera", "audio", "display"):
                spec = self._spec(d, SPEC_FILES[cdiclass])
                for device in spec["devices"]:
                    self.assertNotIn("deviceNodes", device["containerEdits"],
                                     cdiclass)
                    self.assertTrue(device["containerEdits"]["mounts"],
                                    cdiclass)

    def test_one_socket_is_named_after_its_class(self):
        # Which is every ordinary target, so 'linux.org/display=display' is
        # still what a stock image asks for.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d], sockets=FAKE_SOCKETS.values()), 0)
            for cdiclass in ("camera", "audio", "display"):
                named = self._devices(self._spec(d, SPEC_FILES[cdiclass]))
                self.assertEqual(sorted(named),
                                 sorted([cdiclass, cdiclass + ":all"]),
                                 cdiclass)
                self.assertEqual(
                    named[cdiclass][0]["containerPath"],
                    CONTAINER_SOCKETS[cdiclass], cdiclass)

    def test_several_displays_are_named_one_device_each(self):
        # A container asking for a display is asking for one of them, not for
        # every display on the machine.
        sockets = ["/run/user/1000/wayland-0", "/run/user/1001/wayland-0"]
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d, "-C", "display"], sockets=sockets), 0)
            named = self._devices(self._spec(d, SPEC_FILES["display"]))
            self.assertEqual(sorted(named),
                             ["display0", "display1", "display:all"])
            self.assertEqual(named["display0"][0]["containerPath"],
                             "/run/wayland-0")
            self.assertEqual(named["display1"][0]["containerPath"],
                             "/run/wayland-1")
            # The catch-all carries every socket of the class at once.
            self.assertEqual(
                [m["containerPath"] for m in named["display:all"]],
                ["/run/wayland-0", "/run/wayland-1"])

    def test_the_device_index_follows_session_order(self):
        # display0 is the lowest-uid session's, so which device a stock image
        # gets does not depend on the order the sockets were found in.
        sockets = ["/run/user/1001/wayland-0", "/run/user/1000/wayland-0"]
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d, "-C", "display"], sockets=sockets), 0)
            named = self._devices(self._spec(d, SPEC_FILES["display"]))
            self.assertEqual(named["display0"][0]["hostPath"],
                             "/run/user/1000/wayland-0")
            self.assertEqual(named["display1"][0]["hostPath"],
                             "/run/user/1001/wayland-0")

    def test_the_camera_class_names_its_one_socket_after_the_class(self):
        # Its server has one system-wide socket and no sessions to tell apart,
        # so the class name is already the name of the only device there is.
        self.assertNotIn("camera", gen.SOCKET_PER_MOUNT_CLASSES)

    def test_a_socket_group_reaches_additional_gids(self):
        # A socket is mounted with the host's permissions on it and a mount
        # carries no gid or mode of its own the way a deviceNodes entry does,
        # so joining the group owning it is the only way in -- and the grant is
        # on the device that mounts it, as for a device node.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d], sockets=FAKE_SOCKETS.values(),
                              node_gids={FAKE_SOCKETS["audio"]: 29,
                                         FAKE_SOCKETS["display"]: 1000,
                                         FAKE_SOCKETS["camera"]: 1002}), 0)
            for cdiclass, granted in (("audio", [29]), ("display", [1000]),
                                      ("camera", [1002])):
                granting = {device["name"]:
                            device["containerEdits"].get("additionalGids", [])
                            for device in
                            self._spec(d, SPEC_FILES[cdiclass])["devices"]}
                self.assertTrue(granting, cdiclass)
                # One socket per class on this host, so every device of the
                # class hands it over and grants its group.
                for name, gids in granting.items():
                    self.assertEqual(gids, granted,
                                     "%s: %s" % (cdiclass, name))

    def test_a_socket_device_grants_only_its_own_session_group(self):
        # Two sessions in two groups: asking for 'display0' joins the group
        # owning that session's socket and not the other's, which a grant on
        # the spec would have given it whatever it asked for. ':all' hands over
        # both sockets and so grants both.
        sockets = ["/run/user/1000/wayland-0", "/run/user/1001/wayland-0"]
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d, "-C", "display"], sockets=sockets,
                              node_gids={sockets[0]: 1000,
                                         sockets[1]: 1001}), 0)
            granting = {device["name"]:
                        device["containerEdits"].get("additionalGids", [])
                        for device in
                        self._spec(d, SPEC_FILES["display"])["devices"]}
            self.assertEqual(granting["display0"], [1000])
            self.assertEqual(granting["display1"], [1001])
            self.assertEqual(granting["display:all"], [1000, 1001])

    def test_a_socket_that_named_no_group_grants_none(self):
        # Nothing stands in for a group that could not be read off the socket.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d, "-C", "display"],
                              sockets=[FAKE_SOCKETS["display"]]), 0)
            for device in self._spec(d, SPEC_FILES["display"])["devices"]:
                self.assertNotIn("additionalGids", device["containerEdits"],
                                 device["name"])

    def test_no_generated_spec_mounts_under_run_user(self):
        # The host uid must not appear inside the container, under any class.
        sockets = ["/run/user/1000/pulse/native", "/run/user/1000/wayland-0",
                   "/run/cam_server/le_camera_socket"]
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d], sockets=sockets), 0)
            for path in sorted((Path(d) / "run" / "cdi").glob("*.json")):
                spec = json.loads(path.read_text())
                for device in spec["devices"]:
                    for mount in device["containerEdits"].get("mounts", []):
                        self.assertNotIn("/run/user/", mount["containerPath"],
                                         path.name)


class SocketEnvTests(unittest.TestCase):
    """Tests for the variables a socket device points its clients at."""

    def setUp(self):
        # The generator's own environment takes priority over the derived
        # value, so clear the four it reads before deriving anything.
        for name in ("PULSE_SERVER", "PIPEWIRE_REMOTE", "WAYLAND_DISPLAY",
                     "XDG_RUNTIME_DIR"):
            patcher = mock.patch.dict(os.environ, {}, clear=False)
            patcher.start()
            self.addCleanup(patcher.stop)
            os.environ.pop(name, None)

    def _device_env(self, cdiclass, sockets):
        """Map every device of a class to the variables it carries."""
        return {device["name"]: device["containerEdits"].get("env", [])
                for device in gen.generate_sockets_cdi(cdiclass, sockets)}

    def test_a_socket_names_itself_to_its_clients(self):
        # The value is the container path the socket was mounted at, which is
        # what the device hands over.
        self.assertEqual(
            gen.socket_env_entries("/run/pulse/native"),
            ["PULSE_SERVER=unix:/run/pulse/native", "XDG_RUNTIME_DIR=/run"])
        self.assertEqual(
            gen.socket_env_entries("/run/pipewire/pipewire-0"),
            ["PIPEWIRE_REMOTE=/run/pipewire/pipewire-0",
             "XDG_RUNTIME_DIR=/run"])
        # WAYLAND_DISPLAY is the basename and XDG_RUNTIME_DIR the directory it
        # was mounted in; a client resolves the one against the other, so the
        # two together name exactly the socket the device hands over.
        self.assertEqual(
            gen.socket_env_entries("/run/wayland-0"),
            ["WAYLAND_DISPLAY=wayland-0", "XDG_RUNTIME_DIR=/run"])

    def test_a_socket_that_names_no_variable_carries_none(self):
        # The camera socket is named by no variable, so its device gets none at
        # all -- not even the runtime directory.
        self.assertEqual(
            gen.socket_env_entries("/run/cam_server/le_camera_socket"), [])
        self.assertEqual(self._device_env("camera",
                                          ["/run/cam_server/le_camera_socket"]),
                         {"camera": [], "camera:all": []})
        for device in gen.generate_sockets_cdi(
                "camera", ["/run/cam_server/le_camera_socket"]):
            self.assertNotIn("env", device["containerEdits"], device["name"])

    def test_each_device_carries_the_index_of_the_socket_it_mounts(self):
        # Two sessions, two displays: the device for each names its own socket,
        # so asking for 'display1' is what sets WAYLAND_DISPLAY=wayland-1 and
        # neither container is told about the other session's compositor.
        # ':all' hands over both and so names neither.
        self.assertEqual(
            self._device_env("display", ["/run/user/1000/wayland-0",
                                         "/run/user/1001/wayland-0"]),
            {"display0": ["WAYLAND_DISPLAY=wayland-0",
                          "XDG_RUNTIME_DIR=/run"],
             "display1": ["WAYLAND_DISPLAY=wayland-1",
                          "XDG_RUNTIME_DIR=/run"],
             "display:all": ["XDG_RUNTIME_DIR=/run"]})

    def test_the_index_is_the_container_side_one(self):
        # The sockets are numbered from zero on the container side, so the
        # value names what was mounted rather than what the host called it: a
        # compositor that started on wayland-1 is still wayland-0 inside, and
        # that is the index its device is named with too.
        self.assertEqual(
            self._device_env("display", ["/run/user/1000/wayland-1"]),
            {"display": ["WAYLAND_DISPLAY=wayland-0",
                         "XDG_RUNTIME_DIR=/run"],
             "display:all": ["XDG_RUNTIME_DIR=/run"]})

    def test_a_suffixed_pulse_socket_is_named_by_its_own_device(self):
        # 'native' has no number to renumber, so the second session is
        # suffixed; the device mounting it names that suffixed path.
        self.assertEqual(
            self._device_env("audio", ["/run/user/1000/pulse/native",
                                       "/run/user/1001/pulse/native"]),
            {"audio0": ["PULSE_SERVER=unix:/run/pulse/native",
                        "XDG_RUNTIME_DIR=/run"],
             "audio1": ["PULSE_SERVER=unix:/run/pulse/native-1",
                        "XDG_RUNTIME_DIR=/run"],
             "audio:all": ["XDG_RUNTIME_DIR=/run"]})

    def test_a_device_names_only_the_family_it_mounts(self):
        # A host running both sound servers has a device for each, and neither
        # is told about the other: no PIPEWIRE_REMOTE on the PulseAudio device.
        self.assertEqual(
            self._device_env("audio", ["/run/user/1000/pulse/native",
                                       "/run/user/1000/pipewire-0"]),
            {"audio0": ["PULSE_SERVER=unix:/run/pulse/native",
                        "XDG_RUNTIME_DIR=/run"],
             "audio1": ["PIPEWIRE_REMOTE=/run/pipewire/pipewire-0",
                        "XDG_RUNTIME_DIR=/run"],
             "audio:all": ["XDG_RUNTIME_DIR=/run"]})

    def test_the_catchall_names_no_socket_it_hands_over(self):
        # It mounts every socket, so a variable on it could only name one of
        # them and say nothing of the rest -- and the one it named would be
        # find_sockets() order, the lowest session rather than the one the
        # container wants, with nothing on the device to say a choice had been
        # made. So it mounts them and names none.
        for cdiclass, sockets in (
                ("display", ["/run/user/1000/wayland-0",
                             "/run/user/1001/wayland-0",
                             "/run/user/1002/wayland-0"]),
                ("audio", ["/run/user/1000/pulse/native",
                           "/run/user/1000/pipewire-0"])):
            env = self._device_env(cdiclass, sockets)[cdiclass + ":all"]
            for variable in ("WAYLAND_DISPLAY", "PULSE_SERVER",
                             "PIPEWIRE_REMOTE"):
                self.assertNotIn(variable, [e.partition("=")[0] for e in env],
                                 cdiclass)

    def test_the_catchall_still_names_the_runtime_directory(self):
        # The one variable that is not a choice between the sockets: it is the
        # directory all of them were mounted in, the same value whichever is
        # used, and a client resolving a relative name set on the command line
        # still needs it to land on the mount.
        self.assertEqual(
            self._device_env("display", ["/run/user/1000/wayland-0",
                                         "/run/user/1001/wayland-0"]
                             )["display:all"],
            ["XDG_RUNTIME_DIR=/run"])
        self.assertEqual(
            gen.runtime_dir_only(["WAYLAND_DISPLAY=wayland-0",
                                  "PIPEWIRE_REMOTE=/run/pipewire/pipewire-0",
                                  "XDG_RUNTIME_DIR=/run"]),
            ["XDG_RUNTIME_DIR=/run"])

    def test_a_single_socket_class_still_names_it_on_its_own_device(self):
        # The ':all' naming nothing is not a socket going unnamed: the device
        # that hands over just that socket names it, and on a host with one
        # server that device is the plain class name a stock image asks for.
        env = self._device_env("display", ["/run/user/1000/wayland-0"])
        self.assertEqual(env["display"], ["WAYLAND_DISPLAY=wayland-0",
                                          "XDG_RUNTIME_DIR=/run"])
        self.assertEqual(env["display:all"], ["XDG_RUNTIME_DIR=/run"])

    def test_merging_keeps_the_first_value_per_variable(self):
        # For the single device of a class that is not per-mount: a variable
        # holds one value, so the first socket wins -- the system-wide one,
        # else the lowest session's. XDG_RUNTIME_DIR comes last whichever
        # socket contributed it, the directory being the same for all of them.
        self.assertEqual(
            gen.merge_env_entries([
                gen.socket_env_entries("/run/wayland-0"),
                gen.socket_env_entries("/run/wayland-1"),
                gen.socket_env_entries("/run/pipewire/pipewire-0")]),
            ["WAYLAND_DISPLAY=wayland-0",
             "PIPEWIRE_REMOTE=/run/pipewire/pipewire-0",
             "XDG_RUNTIME_DIR=/run"])

    def test_the_host_environment_takes_priority(self):
        # For a target whose servers listen somewhere this does not expect. An
        # override is the host's answer for the whole run, so every device
        # naming that variable carries it.
        with mock.patch.dict(os.environ, {
                "PULSE_SERVER": "tcp:192.0.2.1:4713",
                "PIPEWIRE_REMOTE": "my-remote",
                "WAYLAND_DISPLAY": "wayland-9",
                "XDG_RUNTIME_DIR": "/custom/run"}):
            self.assertEqual(
                gen.socket_env_entries("/run/pulse/native"),
                ["PULSE_SERVER=tcp:192.0.2.1:4713",
                 "XDG_RUNTIME_DIR=/custom/run"])
            # The override reaches the devices that name the variable, and the
            # ':all' that names no socket is not given one by it either.
            self.assertEqual(
                self._device_env("display", ["/run/user/1000/wayland-0",
                                             "/run/user/1001/wayland-0"]),
                {"display0": ["WAYLAND_DISPLAY=wayland-9",
                              "XDG_RUNTIME_DIR=/custom/run"],
                 "display1": ["WAYLAND_DISPLAY=wayland-9",
                              "XDG_RUNTIME_DIR=/custom/run"],
                 "display:all": ["XDG_RUNTIME_DIR=/custom/run"]})

    def test_no_spec_sets_a_variable_of_its_own(self):
        # Every variable is on the device that mounts the socket it names, so
        # no spec of any class carries a top-level containerEdits.env.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d], sockets=FAKE_SOCKETS.values()), 0)
            for path in sorted((Path(d) / "run" / "cdi").glob("*.json")):
                spec = json.loads(path.read_text())
                self.assertNotIn("env", spec.get("containerEdits", {}),
                                 path.name)

    def test_only_the_socket_classes_carry_variables(self):
        # No other class names a socket, so no device of one sets anything.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d], sockets=FAKE_SOCKETS.values()), 0)
            for cdiclass in ("gpu", "v4l2", "dmaheap", "camera"):
                spec = json.loads((Path(d) / "run" / "cdi"
                                   / SPEC_FILES[cdiclass]).read_text())
                for device in spec["devices"]:
                    self.assertNotIn("env", device["containerEdits"],
                                     "%s: %s" % (cdiclass, device["name"]))

    def test_the_generated_devices_carry_the_variables(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d], sockets=FAKE_SOCKETS.values()), 0)
            audio = json.loads((Path(d) / "run" / "cdi"
                                / SPEC_FILES["audio"]).read_text())
            display = json.loads((Path(d) / "run" / "cdi"
                                  / SPEC_FILES["display"]).read_text())
            for spec, cdiclass, entries in (
                    (audio, "audio", ["PULSE_SERVER=unix:/run/pulse/native",
                                      "XDG_RUNTIME_DIR=/run"]),
                    (display, "display", ["WAYLAND_DISPLAY=wayland-0",
                                          "XDG_RUNTIME_DIR=/run"])):
                # One socket on this host, so the class-named device names it;
                # ':all' hands the same socket over but names no socket either
                # way, keeping only the runtime directory.
                named = {device["name"]: device["containerEdits"]["env"]
                         for device in spec["devices"]}
                self.assertEqual(named[cdiclass], entries)
                self.assertEqual(named[cdiclass + ":all"],
                                 ["XDG_RUNTIME_DIR=/run"])

    def test_the_container_edits_of_a_socket_device_are_in_struct_order(self):
        # env, mounts, additionalGids -- the order the ContainerEdits struct
        # declares the fields in, so the field a reader is after is where the
        # struct says rather than wherever it happened to be added.
        for device in gen.generate_sockets_cdi(
                "audio", ["/run/pulse/native"],
                {"/run/pulse/native": 29}):
            self.assertEqual(list(device["containerEdits"]),
                             ["env", "mounts", "additionalGids"],
                             device["name"])

class DspArchQueryTests(unittest.TestCase):
    """Tests for the architecture the DSP itself reports."""

    def test_the_ioctl_request_matches_the_kernel_macro(self):
        # _IOWR('R', 13, struct fastrpc_ioctl_capability) as
        # include/uapi/asm-generic/ioctl.h encodes it: direction in the top
        # bits, then the payload size, the type and the number.
        request = gen.iowr_request('R', 13, gen.CAP_STRUCT.size)
        self.assertEqual(request, gen.FASTRPC_IOCTL_GET_DSP_INFO)
        self.assertEqual(request & 0xff, 13)
        self.assertEqual((request >> 8) & 0xff, ord('R'))
        self.assertEqual((request >> 16) & 0x3fff, gen.CAP_STRUCT.size)
        self.assertEqual(request >> 30, 3)  # read | write

    def test_the_payload_is_the_capability_struct(self):
        # struct fastrpc_ioctl_capability is seven __u32: domain, attribute_id,
        # capability and four reserved words.
        self.assertEqual(gen.CAP_STRUCT.size, 7 * 4)

    def test_every_dsp_class_names_a_node_and_a_domain(self):
        # One entry per class rather than two mappings keyed alike, so a class
        # cannot be given the one without the other.
        for dspclass in ("fastrpc-cdsp", "fastrpc-adsp", "fastrpc-gdsp"):
            devnode, domain = gen.FASTRPC_DSPS[dspclass]
            self.assertTrue(devnode.startswith("/dev/fastrpc-"), dspclass)
            self.assertIsInstance(domain, int)

    def test_an_absent_node_reports_no_architecture(self):
        with mock.patch.object(gen.os.path, "exists", lambda path: False):
            self.assertIsNone(gen.get_dsp_arch_version("fastrpc-cdsp"))
        # A class with no fastrpc node of its own is no different.
        self.assertIsNone(gen.get_dsp_arch_version("gpu"))

    def test_a_node_that_refuses_to_open_reports_no_architecture(self):
        # EBUSY/ENODEV while the DSP is still coming up, which is when the
        # boot-time service runs, and EACCES for a run that is not root. The
        # OSError must not escape and cost every other class its spec.
        for err in (OSError(16, "Device or resource busy"),
                    OSError(19, "No such device"),
                    OSError(13, "Permission denied")):
            with mock.patch.object(gen.os.path, "exists", lambda path: True), \
                    mock.patch.object(gen.os, "open",
                                      mock.Mock(side_effect=err)):
                self.assertIsNone(gen.get_dsp_arch_version("fastrpc-cdsp"),
                                  err)

    def test_a_rejected_query_reports_no_architecture(self):
        with mock.patch.object(gen.os.path, "exists", lambda path: True), \
                mock.patch.object(gen.os, "open", lambda *a, **k: 7), \
                mock.patch.object(gen.os, "close", lambda fd: None), \
                mock.patch.object(gen.fcntl, "ioctl",
                                  mock.Mock(side_effect=OSError(25, "ENOTTY"))):
            self.assertIsNone(gen.get_dsp_arch_version("fastrpc-cdsp"))

    def test_the_reported_version_is_the_third_word(self):
        # The domain and the attribute go in, the capability comes back.
        def fake_ioctl(fd, request, payload, mutate):
            domain, attribute = gen.CAP_STRUCT.unpack(payload)[:2]
            self.assertEqual(domain, gen.FASTRPC_DSPS["fastrpc-cdsp"][1])
            self.assertEqual(attribute, gen.ARCH_VER)
            return gen.CAP_STRUCT.pack(domain, attribute, 0x73, 0, 0, 0, 0)

        with mock.patch.object(gen.os.path, "exists", lambda path: True), \
                mock.patch.object(gen.os, "open", lambda *a, **k: 7), \
                mock.patch.object(gen.os, "close", lambda fd: None), \
                mock.patch.object(gen.fcntl, "ioctl", fake_ioctl):
            self.assertEqual(gen.get_dsp_arch_version("fastrpc-cdsp"), 0x73)

    def test_the_version_names_the_architecture_directory(self):
        # 0x73 is a v73 Hexagon, so the tree built for it is
        # /usr/share/hexagon-dsp/hexagon/v73/dsp.
        wanted = gen.DSP_ARCH_DIR + "/v73/dsp"
        with mock.patch.object(gen, "get_dsp_arch_version", lambda c: 0x73), \
                mock.patch.object(gen.os.path, "isdir",
                                  lambda path: path == wanted):
            self.assertEqual(gen.get_dsp_arch_dir("fastrpc-cdsp"), wanted)

    def test_a_host_without_that_tree_falls_through(self):
        with mock.patch.object(gen, "get_dsp_arch_version", lambda c: 0x73), \
                mock.patch.object(gen.os.path, "isdir", lambda path: False):
            self.assertIsNone(gen.get_dsp_arch_dir("fastrpc-cdsp"))

    def test_a_dsp_that_did_not_answer_falls_through(self):
        with mock.patch.object(gen, "get_dsp_arch_version", lambda c: None):
            self.assertIsNone(gen.get_dsp_arch_dir("fastrpc-cdsp"))


class DspFaultToleranceTests(unittest.TestCase):
    """The firmware search must not cost another class its spec."""

    def test_a_dsp_node_it_cannot_open_still_writes_every_spec(self):
        # A fastrpc node returning EBUSY/ENODEV while the DSP is still coming
        # up is exactly what the boot-time service meets, and EACCES is what a
        # run that is not root meets. Letting the OSError escape from inside
        # the firmware search would abort the whole generation.
        real_open = os.open

        for err in (OSError(16, "EBUSY"), OSError(19, "ENODEV"),
                    OSError(13, "EACCES")):
            def refuse(path, *args, **kwargs):
                # Only the DSP node refuses; the directory fsync the atomic
                # write does must still go through.
                if str(path).startswith("/dev/fastrpc-"):
                    raise err
                return real_open(path, *args, **kwargs)

            with tempfile.TemporaryDirectory() as d:
                with mock.patch.object(gen.os, "open", refuse):
                    self.assertEqual(run_generator(["-d", d]), 0, err)
                written = sorted(p.name for p in
                                 (Path(d) / "run" / "cdi").glob("*.json"))
                self.assertIn(SPEC_FILES["gpu"], written, err)
                self.assertIn(SPEC_FILES["fastrpc-cdsp"], written, err)


class DspBoardConfTests(unittest.TestCase):
    """Tests for the hexagon-dsp board configuration."""

    RB3 = "Qualcomm Technologies, Inc. Robotics RB3gen2"
    CONF = """
machines:
  %s:
    DSP_LIBRARY_PATH: qcm6490/Thundercomm/RB3gen2/dsp
""" % RB3

    def _parse(self, text, path="/usr/share/qcom/conf.d/board.yaml"):
        with mock.patch("builtins.open",
                        lambda *a, **k: io.StringIO(text)):
            return gen.parse_dsp_conf(path)

    def test_the_machines_map_is_read(self):
        self.assertEqual(
            self._parse(self.CONF),
            {self.RB3: {"DSP_LIBRARY_PATH":
                        "qcm6490/Thundercomm/RB3gen2/dsp"}})

    def test_other_sections_are_passed_over(self):
        # What else an image keeps in there is none of this tool's business.
        text = self.CONF + "\nsomething_else:\n  anything: 1\n"
        self.assertIn(self.RB3, self._parse(text))

    def test_settings_are_returned_as_text(self):
        # A bare number or a bare 'yes' is YAML's to type, not this
        # generator's to carry a non-string through.
        text = "machines:\n  Board:\n    DSP_LIBRARY_PATH: 42\n    OTHER: yes\n"
        self.assertEqual(self._parse(text),
                         {"Board": {"DSP_LIBRARY_PATH": "42",
                                    "OTHER": "True"}})

    def test_a_file_that_is_not_shaped_this_way_is_empty(self):
        for text in ("", "just a string", "- a\n- list\n",
                     "machines: not-a-map\n", "other: {}\n"):
            self.assertEqual(self._parse(text), {}, repr(text))

    def test_unparseable_yaml_does_not_stop_the_run(self):
        # An unreadable configuration costs the second-best answer, not the
        # whole generation.
        self.assertEqual(self._parse("machines:\n  - [unclosed\n"), {})

    def test_an_unreadable_file_is_empty(self):
        with mock.patch("builtins.open",
                        mock.Mock(side_effect=OSError(13, "EACCES"))):
            self.assertEqual(
                gen.parse_dsp_conf("/usr/share/qcom/conf.d/board.yaml"), {})

    def test_the_library_path_resolves_against_its_conf_d(self):
        # The directory holding the conf.d is what the relative path resolves
        # against, so the qcom conf.d gives /usr/share/qcom/<path>.
        conffile = "/usr/share/qcom/conf.d/board.yaml"
        with mock.patch.object(gen.glob, "glob", lambda p: [conffile]), \
                mock.patch("builtins.open",
                           lambda *a, **k: io.StringIO(self.CONF)):
            self.assertEqual(
                gen.read_dsp_library_path(self.RB3,
                                          ["/usr/share/qcom/conf.d"]),
                ("/usr/share/qcom/conf.d",
                 "qcm6490/Thundercomm/RB3gen2/dsp"))
        boarddir = "/usr/share/qcom/qcm6490/Thundercomm/RB3gen2/dsp"
        with mock.patch.object(gen.os.path, "isdir",
                               lambda path: path == boarddir):
            self.assertEqual(
                gen.dsp_firmware_board_dirs(
                    ("/usr/share/qcom/conf.d",
                     "qcm6490/Thundercomm/RB3gen2/dsp"), self.RB3),
                [boarddir])

    def test_a_quoted_machine_name_is_read_as_text(self):
        # Quoting is the parser's to resolve, so a model name in quotes names
        # the same board as one without them.
        quoted = 'machines:\n  "Board, Inc. Thing": {DSP_LIBRARY_PATH: x/dsp}\n'
        self.assertEqual(self._parse(quoted),
                         {"Board, Inc. Thing": {"DSP_LIBRARY_PATH": "x/dsp"}})

    def test_a_board_with_no_entry_names_nothing(self):
        conffile = "/usr/share/qcom/conf.d/board.yaml"
        with mock.patch.object(gen.glob, "glob", lambda p: [conffile]), \
                mock.patch("builtins.open",
                           lambda *a, **k: io.StringIO(self.CONF)):
            self.assertIsNone(
                gen.read_dsp_library_path("Some Other Board",
                                          ["/usr/share/qcom/conf.d"]))

    def test_a_host_with_no_board_name_reads_no_configuration(self):
        self.assertIsNone(gen.read_dsp_library_path(None, gen.DSP_CONF_DIRS))
        self.assertIsNone(gen.read_dsp_library_path("", gen.DSP_CONF_DIRS))

    def test_an_entry_without_the_key_is_passed_over(self):
        text = "machines:\n  %s:\n    OTHER: x\n" % self.RB3
        conffile = "/usr/share/qcom/conf.d/board.yaml"
        with mock.patch.object(gen.glob, "glob", lambda p: [conffile]), \
                mock.patch("builtins.open",
                           lambda *a, **k: io.StringIO(text)):
            self.assertIsNone(
                gen.read_dsp_library_path(self.RB3,
                                          ["/usr/share/qcom/conf.d"]))


class DspSymlinkTests(unittest.TestCase):
    """Tests for the firmware directory the host's own symlinks resolve."""

    def test_a_symlink_resolves_two_levels_up(self):
        # The directory returned is the one the per-DSP sub-directories sit
        # in, so it is the same kind of path a conf.d DSP_LIBRARY_PATH names.
        links = {"/usr/lib/dsp/cdsp/fastrpc_shell_3":
                 "/usr/share/qcom/sa8775p/dsp/cdsp/fastrpc_shell_3"}
        with mock.patch.object(gen.glob, "glob", lambda p: sorted(links)), \
                mock.patch.object(gen.os.path, "realpath",
                                  lambda p: links.get(str(p), str(p))), \
                mock.patch.object(gen.os.path, "exists", lambda p: True):
            self.assertEqual(gen.resolve_dsp_firmware_dirs(),
                             ["/usr/share/qcom/sa8775p/dsp"])

    def test_a_dangling_symlink_is_passed_over(self):
        links = {"/usr/lib/dsp/cdsp/gone": "/usr/share/qcom/x/dsp/cdsp/gone"}
        with mock.patch.object(gen.glob, "glob", lambda p: sorted(links)), \
                mock.patch.object(gen.os.path, "realpath",
                                  lambda p: links.get(str(p), str(p))), \
                mock.patch.object(gen.os.path, "exists", lambda p: False):
            self.assertEqual(gen.resolve_dsp_firmware_dirs(), [])

    def test_a_host_with_no_symlinks_names_nothing(self):
        with mock.patch.object(gen.glob, "glob", lambda p: []):
            self.assertEqual(gen.resolve_dsp_firmware_dirs(), [])
            # Neither answer means no firmware is looked for at all.
            self.assertEqual(gen.dsp_firmware_board_dirs(None, "Board"), [])

    def test_the_directory_is_not_repeated(self):
        links = {"/usr/lib/dsp/cdsp/a": "/usr/share/qcom/x/dsp/cdsp/a",
                 "/usr/lib/dsp/cdsp/b": "/usr/share/qcom/x/dsp/cdsp/b"}
        with mock.patch.object(gen.glob, "glob", lambda p: sorted(links)), \
                mock.patch.object(gen.os.path, "realpath",
                                  lambda p: links.get(str(p), str(p))), \
                mock.patch.object(gen.os.path, "exists", lambda p: True):
            self.assertEqual(gen.resolve_dsp_firmware_dirs(),
                             ["/usr/share/qcom/x/dsp"])


class DspFirmwareOrderTests(unittest.TestCase):
    """Tests for which of the three answers wins."""

    def test_the_architecture_directory_is_asked_first(self):
        with mock.patch.object(gen, "get_dsp_arch_dir",
                               lambda c: "/arch/v73/dsp"), \
                mock.patch.object(gen, "dsp_firmware_board_dirs",
                                  lambda b, m: ["/board/dsp"]):
            self.assertEqual(
                gen.get_firmware_search_dirs("fastrpc-cdsp", None, "Board"),
                ["/arch/v73/dsp", "/board/dsp"])

    def test_the_board_configuration_is_asked_second(self):
        with mock.patch.object(gen, "get_dsp_arch_dir", lambda c: None), \
                mock.patch.object(gen, "dsp_firmware_board_dirs",
                                  lambda b, m: ["/board/dsp"]):
            self.assertEqual(
                gen.get_firmware_search_dirs("fastrpc-cdsp", None, "Board"),
                ["/board/dsp"])

    def test_a_host_where_none_of_the_three_answers_gets_nothing(self):
        # Searching for a directory nothing pointed at would mean finding
        # another board's on an image built for a family of targets, and
        # firmware built for a different SoC is worse than none.
        with mock.patch.object(gen, "get_dsp_arch_dir", lambda c: None), \
                mock.patch.object(gen, "dsp_firmware_board_dirs",
                                  lambda b, m: []):
            self.assertEqual(
                gen.get_firmware_search_dirs("fastrpc-cdsp", None, "Board"),
                [])

    def test_the_symlinks_answer_when_the_configuration_does_not(self):
        with mock.patch.object(gen, "resolve_dsp_firmware_dirs",
                               lambda: ["/linked/dsp"]):
            self.assertEqual(gen.dsp_firmware_board_dirs(None, "Board"),
                             ["/linked/dsp"])
            # And when the configuration names a path that is not there.
            with mock.patch.object(gen.os.path, "isdir", lambda p: False):
                self.assertEqual(
                    gen.dsp_firmware_board_dirs(("/usr/share/qcom/conf.d",
                                                 "gone/dsp"), "Board"),
                    ["/linked/dsp"])


class DeviceModelTests(unittest.TestCase):
    """Tests for the board name read off the devicetree."""

    def test_the_nul_terminator_is_dropped(self):
        with mock.patch("builtins.open",
                        lambda *a, **k: io.StringIO("Board Name\u0000")):
            self.assertEqual(gen.read_device_model(), "Board Name")

    def test_surrounding_whitespace_is_dropped(self):
        with mock.patch("builtins.open",
                        lambda *a, **k: io.StringIO("  Board Name \n\u0000")):
            self.assertEqual(gen.read_device_model(), "Board Name")

    def test_a_host_with_no_model_node_has_no_name(self):
        with mock.patch("builtins.open",
                        mock.Mock(side_effect=FileNotFoundError())):
            self.assertIsNone(gen.read_device_model())

    def test_an_empty_node_has_no_name(self):
        for text in ("", "\u0000", "   \u0000"):
            with mock.patch("builtins.open",
                            lambda *a, **k: io.StringIO(text)):
                self.assertIsNone(gen.read_device_model(), repr(text))


class DspFirmwareFileTests(unittest.TestCase):
    """Tests for the DSP files mounted at the FastRPC lookup path.

    These run against a real directory tree rather than a stubbed glob, so the
    relative sub-path handling is exercised the way it will be on a target.
    """

    def _dspdir(self, *files):
        """Create a host DSP firmware directory holding files, and return it."""
        dspdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, dspdir, ignore_errors=True)
        for name in files:
            path = dspdir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        return str(dspdir) + "/"

    def _mounts(self, dspdirs, cdiclass="fastrpc-cdsp"):
        return {m["containerPath"]: m
                for m in gen.generate_dsp_files_cdi(cdiclass, dspdirs)}

    def test_the_shell_and_its_runtime_are_mounted(self):
        dspdir = self._dspdir("cdsp/fastrpc_shell_3", "cdsp/libc++.so.1",
                              "cdsp/libc++abi.so.1")
        mounts = self._mounts([dspdir])
        self.assertEqual(sorted(mounts),
                         ["/usr/lib/dsp/cdsp/fastrpc_shell_3",
                          "/usr/lib/dsp/cdsp/libc++.so.1",
                          "/usr/lib/dsp/cdsp/libc++abi.so.1"])

    def test_the_shell_is_read_write_and_the_runtime_read_only(self):
        # The shell as the hand-maintained specs this replaces has it; the C++
        # runtime is a library the container loads and never writes.
        dspdir = self._dspdir("cdsp/fastrpc_shell_3", "cdsp/libc++.so.1")
        mounts = self._mounts([dspdir])
        self.assertEqual(
            mounts["/usr/lib/dsp/cdsp/fastrpc_shell_3"]["options"],
            list(gen.DSP_SHELL_MOUNT_OPTIONS))
        self.assertIn("rw",
                      mounts["/usr/lib/dsp/cdsp/fastrpc_shell_3"]["options"])
        self.assertEqual(mounts["/usr/lib/dsp/cdsp/libc++.so.1"]["options"],
                         list(gen.DSP_LIBRARY_MOUNT_OPTIONS))
        self.assertIn("ro",
                      mounts["/usr/lib/dsp/cdsp/libc++.so.1"]["options"])

    def test_only_the_files_are_mounted_and_no_directory(self):
        # The host directory they were found in is not mounted, so what
        # reaches the container is the files its client opens and no more.
        dspdir = self._dspdir("cdsp/fastrpc_shell_3")
        for mount in gen.generate_dsp_files_cdi("fastrpc-cdsp", [dspdir]):
            self.assertFalse(mount["hostPath"].endswith("/"),
                             mount["hostPath"])
            self.assertTrue(Path(mount["hostPath"]).is_file(),
                            mount["hostPath"])

    def test_the_per_dsp_sub_path_is_preserved(self):
        # A multi-DSP target has one firmware directory per DSP, each with its
        # own shell; the client picks the directory from the DSP it opened.
        dspdir = self._dspdir("cdsp/fastrpc_shell_3", "cdsp1/fastrpc_shell_4")
        self.assertEqual(sorted(self._mounts([dspdir])),
                         ["/usr/lib/dsp/cdsp/fastrpc_shell_3",
                          "/usr/lib/dsp/cdsp1/fastrpc_shell_4"])

    def test_a_directory_holding_only_the_second_dsp_is_kept(self):
        # The '*' after the DSP name is a wildcard, so a board whose only
        # compute firmware sits under cdsp1/ is still resolved from it.
        dspdir = self._dspdir("cdsp1/fastrpc_shell_4")
        self.assertEqual(sorted(self._mounts([dspdir])),
                         ["/usr/lib/dsp/cdsp1/fastrpc_shell_4"])

    def test_an_unsigned_shell_keeps_its_own_name(self):
        dspdir = self._dspdir("cdsp/fastrpc_shell_unsigned_3")
        self.assertEqual(sorted(self._mounts([dspdir])),
                         ["/usr/lib/dsp/cdsp/fastrpc_shell_unsigned_3"])

    def test_a_glob_with_no_match_is_skipped(self):
        # A board carrying only the shell gets only that.
        dspdir = self._dspdir("cdsp/fastrpc_shell_3")
        self.assertEqual(sorted(self._mounts([dspdir])),
                         ["/usr/lib/dsp/cdsp/fastrpc_shell_3"])

    def test_each_class_takes_its_own_dsp_firmware(self):
        # One host directory holds the firmware of every DSP; the class
        # decides which sub-directories it is given.
        dspdir = self._dspdir("cdsp/fastrpc_shell_3", "adsp/fastrpc_shell_0",
                              "gdsp0/fastrpc_shell_5")
        self.assertEqual(sorted(self._mounts([dspdir], "fastrpc-cdsp")),
                         ["/usr/lib/dsp/cdsp/fastrpc_shell_3"])
        self.assertEqual(sorted(self._mounts([dspdir], "fastrpc-adsp")),
                         ["/usr/lib/dsp/adsp/fastrpc_shell_0"])
        self.assertEqual(sorted(self._mounts([dspdir], "fastrpc-gdsp")),
                         ["/usr/lib/dsp/gdsp0/fastrpc_shell_5"])

    def test_a_class_with_no_firmware_globs_mounts_nothing(self):
        dspdir = self._dspdir("cdsp/fastrpc_shell_3")
        self.assertEqual(gen.generate_dsp_files_cdi("gpu", [dspdir]), [])

    def test_a_directory_holding_no_firmware_is_passed_over(self):
        # Searched in order, and the first directory holding this class's
        # firmware is the one it is mounted from; a second would put two
        # mounts on one container path.
        empty = self._dspdir("adsp/fastrpc_shell_0")
        real = self._dspdir("cdsp/fastrpc_shell_3")
        self.assertEqual(sorted(self._mounts([empty, real])),
                         ["/usr/lib/dsp/cdsp/fastrpc_shell_3"])

    def test_only_the_first_matching_directory_is_used(self):
        first = self._dspdir("cdsp/fastrpc_shell_3")
        second = self._dspdir("cdsp/fastrpc_shell_3")
        mounts = gen.generate_dsp_files_cdi("fastrpc-cdsp", [first, second])
        self.assertEqual(len(mounts), 1)
        self.assertTrue(mounts[0]["hostPath"].startswith(first))

    def test_a_host_with_no_firmware_directory_mounts_nothing(self):
        # Nothing is looked for past what the board pointed at.
        self.assertEqual(gen.generate_dsp_files_cdi("fastrpc-cdsp", []), [])

    def test_every_class_resolved_by_main_has_firmware_globs(self):
        # DSP_FIRMWARE_FILES is what says which classes have DSP firmware at
        # all, so there is no second list to keep in step.
        self.assertEqual(sorted(gen.DSP_FIRMWARE_FILES),
                         sorted(c for c in gen.KNOWN_CLASSES
                                if c.startswith("fastrpc-")))


class DspFirmwareSpecTests(unittest.TestCase):
    """End-to-end tests for the firmware a generated fastrpc spec carries."""

    RB3 = "Qualcomm Technologies, Inc. Robotics RB3gen2"

    def test_a_board_with_no_firmware_still_gets_its_dsp_nodes(self):
        # The class's spec carries its device nodes without the firmware.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d, "-C", "fastrpc-cdsp"]), 0)
            spec = json.loads((Path(d) / "run" / "cdi"
                               / SPEC_FILES["fastrpc-cdsp"]).read_text())
            self.assertTrue(spec["devices"])
            self.assertNotIn("mounts", spec.get("containerEdits", {}))

    def test_no_spec_carries_the_devicetree_model_any_more(self):
        # The /run/device-model mount and MACHINE_NAME are gone: the board
        # name is read to resolve the firmware directory, not handed to the
        # container.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d], devicetree=self.RB3,
                              sockets=FAKE_SOCKETS.values()), 0)
            for path in sorted((Path(d) / "run" / "cdi").glob("*.json")):
                text = path.read_text()
                self.assertNotIn("MACHINE_NAME", text, path.name)
                self.assertNotIn("device-model", text, path.name)

    def test_no_spec_mounts_a_usr_share_directory(self):
        # The old /usr/share/*/*/*/*/dsp/ glob mounted whole directories, and
        # on an image built for a family of targets, every board's.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d], devicetree=self.RB3), 0)
            for path in sorted((Path(d) / "run" / "cdi").glob("*.json")):
                spec = json.loads(path.read_text())
                for mount in spec.get("containerEdits", {}).get("mounts", []):
                    self.assertFalse(mount["containerPath"].startswith(
                        "/usr/share/"), mount)

    def test_only_the_fastrpc_specs_carry_firmware(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d], devicetree=self.RB3,
                              sockets=FAKE_SOCKETS.values()), 0)
            for cdiclass in ("gpu", "v4l2", "dmaheap"):
                spec = json.loads((Path(d) / "run" / "cdi"
                                   / SPEC_FILES[cdiclass]).read_text())
                self.assertNotIn("mounts", spec.get("containerEdits", {}),
                                 cdiclass)


class NodeEntryTests(unittest.TestCase):
    """Tests for the gid and mode a deviceNodes entry carries."""

    def test_device_nodes_carry_the_path_gid_and_mode(self):
        # A node entry names the path, the group that owns the node and the
        # mode to create it with, and nothing else: the runtime fills in the
        # type and major/minor from the host node it resolves.
        devices = gen.generate_devicenodes_cdi(
            "video", ["/dev/video0", "/dev/video1"],
            gidmap={"/dev/video0": 44, "/dev/video1": 1002})
        named = {d["name"]: d["containerEdits"]["deviceNodes"]
                 for d in devices}
        self.assertEqual(named["video0"],
                         [{"path": "/dev/video0", "gid": 44,
                           "fileMode": gen.DEVICE_NODE_FILE_MODE}])
        # The gid is per node, so a class spanning two groups names both.
        self.assertEqual(named["video1"],
                         [{"path": "/dev/video1", "gid": 1002,
                           "fileMode": gen.DEVICE_NODE_FILE_MODE}])

    def test_the_catchall_carries_the_same_entries(self):
        devices = gen.generate_devicenodes_cdi(
            "video", ["/dev/video0"], gidmap={"/dev/video0": 44})
        named = {d["name"]: d["containerEdits"]["deviceNodes"]
                 for d in devices}
        self.assertEqual(named["video:all"], named["video0"])

    def test_the_file_mode_is_group_readable_and_writable(self):
        # The group bits are the point: the container user opens the node as a
        # member of the group named next to it, so a mode without them would
        # hand it a node it still could not open. Nothing for others.
        self.assertEqual(gen.DEVICE_NODE_FILE_MODE, 0o660)
        self.assertEqual(gen.DEVICE_NODE_FILE_MODE & 0o060, 0o060)
        self.assertEqual(gen.DEVICE_NODE_FILE_MODE & 0o007, 0)

    def test_the_file_mode_is_emitted_as_a_decimal(self):
        # JSON has no octal literal and the runtimes parse these as strict
        # JSON, so the mode is the decimal number a mode really is.
        spec = gen.build_cdi_spec(
            "v4l2",
            gen.generate_devicenodes_cdi("video", ["/dev/video0"],
                                         gidmap={"/dev/video0": 44}),
            [])
        text = json.dumps(spec)
        self.assertIn('"fileMode": 432', json.dumps(spec, indent=2))
        self.assertNotIn("0660", text)

    def test_a_node_without_a_resolved_gid_carries_no_gid(self):
        # Nothing stands in for a group that could not be read; the node keeps
        # the mode and names no group.
        devices = gen.generate_devicenodes_cdi("video", ["/dev/video0"])
        entries = [n for d in devices
                   for n in d["containerEdits"]["deviceNodes"]]
        self.assertTrue(entries)
        for entry in entries:
            self.assertEqual(list(entry), ["path", "fileMode"])

    def test_no_node_entry_names_a_uid(self):
        # The group is what access is expressed through; naming an owner would
        # hand the node to a user the spec has no business choosing.
        devices = gen.generate_devicenodes_cdi(
            "video", ["/dev/video0"], gidmap={"/dev/video0": 44})
        for d in devices:
            for entry in d["containerEdits"]["deviceNodes"]:
                self.assertNotIn("uid", entry)

    def test_node_entries_are_not_aliased(self):
        # Each emitted node needs its own dict; a shared one would let a later
        # mutation leak across every device in the spec.
        devices = gen.generate_devicenodes_cdi(
            "video", ["/dev/video0", "/dev/video1"])
        emitted = [n for d in devices
                   for n in d["containerEdits"]["deviceNodes"]]
        self.assertEqual(len({id(n) for n in emitted}), len(emitted))

    def test_the_entry_gid_is_the_one_the_device_grants(self):
        # The gid on a node and the groups its device grants are the same
        # groups, so the container joins exactly the groups of the nodes it is
        # handed -- on every device, the per-node ones and the catch-all alike.
        gidmap = {"/dev/video0": 44, "/dev/video1": 1002}
        devices = gen.generate_devicenodes_cdi("video",
                                               sorted(gidmap), gidmap=gidmap)
        self.assertEqual(sorted(d["name"] for d in devices),
                         ["video0", "video1", "video:all"])
        for device in devices:
            edits = device["containerEdits"]
            named = {entry["gid"] for entry in edits["deviceNodes"]}
            self.assertEqual(named, set(edits["additionalGids"]),
                             device["name"])

    def test_the_container_edits_of_a_node_device_are_in_struct_order(self):
        # deviceNodes before additionalGids, the order the ContainerEdits
        # struct declares the fields in.
        for device in gen.generate_devicenodes_cdi(
                "video", ["/dev/video0"], gidmap={"/dev/video0": 44}):
            self.assertEqual(list(device["containerEdits"]),
                             ["deviceNodes", "additionalGids"],
                             device["name"])

    def test_the_generated_files_carry_the_host_node_gid(self):
        with tempfile.TemporaryDirectory() as d:
            nodegids = {"/dev/video0": 44, "/dev/video1": 44,
                        "/dev/dri/renderD128": 110, "/dev/dri/card0": 44,
                        "/dev/kgsl-3d0": 110,
                        "/dev/dma_heap/system": 1000}
            self.assertEqual(run_generator(["-d", d], node_gids=nodegids), 0)
            gpu = json.loads((Path(d) / "run" / "cdi"
                              / SPEC_FILES["gpu"]).read_text())
            named = {e["path"]: e for dev in gpu["devices"]
                     for e in dev["containerEdits"]["deviceNodes"]}
            self.assertEqual(named["/dev/dri/renderD128"]["gid"], 110)
            self.assertEqual(named["/dev/dri/card0"]["gid"], 44)
            for entry in named.values():
                self.assertEqual(entry["fileMode"],
                                 gen.DEVICE_NODE_FILE_MODE)

    def test_the_gid_override_reaches_the_node_entries(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d, "--gid", "1234"],
                              node_gids=ALL_NODES_STAT), 0)
            for filename in NODE_SPEC_FILES:
                spec = json.loads((Path(d) / "run" / "cdi"
                                   / filename).read_text())
                for dev in spec["devices"]:
                    for entry in dev["containerEdits"]["deviceNodes"]:
                        self.assertEqual(entry["gid"], 1234, filename)

    def test_a_root_owned_node_carries_no_gid_in_the_file(self):
        # Reachable only by a container running as root; --gid is what names a
        # group for such a path.
        with tempfile.TemporaryDirectory() as d:
            nodegids = {node: 0 for nodes in FAKE_NODES.values()
                        for node in nodes}
            self.assertEqual(run_generator(["-d", d], node_gids=nodegids), 0)
            spec = json.loads((Path(d) / "run" / "cdi"
                               / SPEC_FILES["v4l2"]).read_text())
            self.assertNotIn("additionalGids", spec.get("containerEdits", {}))
            self.assertTrue(spec["devices"])
            for dev in spec["devices"]:
                # No group on the device either: a root-owned node has none to
                # grant, so nothing stands in for one at either level.
                self.assertNotIn("additionalGids", dev["containerEdits"],
                                 dev["name"])
                for entry in dev["containerEdits"]["deviceNodes"]:
                    self.assertNotIn("gid", entry)
                    self.assertEqual(entry["fileMode"],
                                     gen.DEVICE_NODE_FILE_MODE)
