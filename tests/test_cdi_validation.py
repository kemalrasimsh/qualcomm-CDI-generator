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
import importlib.util
import json
import logging
import os
import shutil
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
    "/dev/video*": ["/dev/video0", "/dev/video1"],
    "/dev/dma_heap/*system": ["/dev/dma_heap/system"],
    "/dev/fastrpc-cdsp*": ["/dev/fastrpc-cdsp", "/dev/fastrpc-cdsp-secure"],
    "/dev/fastrpc-adsp*": ["/dev/fastrpc-adsp"],
    "/usr/share/*/*/*/*/dsp/": [],
}


def fake_stat(gids, fake_nodes=FAKE_NODES):
    """Return an os.stat replacement reporting controlled device node groups.

    The generator reads the owning group of the nodes it probes, and some of
    those paths (notably /dev/dri/renderD128) really do exist on a developer
    machine with whatever group that host happens to use. Stat the synthetic
    node list from a fixed mapping instead, so the resolved group is the one the
    test asked for rather than the test machine's.

    gids maps a node path to the gid to report; any other synthetic node raises
    OSError as if it were absent, which is what the generator sees on a host
    where the class has no nodes. Every unrelated path (the temporary output
    directory, anything pathlib stats internally) goes to the real os.stat.
    """
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        key = os.fspath(path) if isinstance(path, (str, os.PathLike)) else path

        if key in gids:
            st = mock.Mock()
            st.st_gid = gids[key]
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


def run_generator(extra_argv, fake_nodes=FAKE_NODES, node_gids=None):
    """Run main() with synthetic device discovery into a fresh argv.

    find_devicenodes is replaced with controlled node lists and the direct
    glob.glob() devicetree probe is stubbed empty, so the run does not depend
    on the host hardware. node_gids maps node paths to the group to report for
    them; nodes left out of it stat as absent, so no group is named for them at
    all.

    Returns main()'s exit code.
    """
    real_find = gen.find_devicenodes

    def fake_find(deviceglob):
        # Controlled lists for known probes; fall back to the real glob for
        # anything unexpected so a typo surfaces as a test error.
        return list(fake_nodes[deviceglob]) if deviceglob in fake_nodes \
            else real_find(deviceglob)

    real_glob = gen.glob.glob

    def fake_glob(pattern, *args, **kwargs):
        if pattern == "/sys/firmware/devicetree/base/model":
            return []
        return real_glob(pattern, *args, **kwargs)

    with mock.patch.object(gen, "find_devicenodes", fake_find), \
            mock.patch.object(gen.glob, "glob", fake_glob), \
            mock.patch.object(gen.os, "stat",
                              fake_stat(node_gids or {}, fake_nodes)), \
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
        spec = gen.build_cdi_spec("gpu", [], [], [])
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
        spec = gen.build_cdi_spec("gpu", [], [], [])
        self.assertNotIn("hooks", spec.get("containerEdits", {}))

    def test_additional_gids_emitted(self):
        spec = gen.build_cdi_spec("v4l2", [], [], [], [44])
        self.assertEqual(spec.get("containerEdits", {})["additionalGids"], [44])

    def test_additional_gids_omitted_when_empty(self):
        # An empty list must not leave a bare "additionalGids": [] behind.
        for gids in (None, []):
            spec = gen.build_cdi_spec("gpu", [], [], [], gids)
            self.assertNotIn("additionalGids", spec.get("containerEdits", {}))

    def test_additional_gids_are_the_groups_that_were_read(self):
        # The supplementary groups are the ones read off the class's paths, a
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

    def test_additional_gids_grants_every_group_of_a_mixed_class(self):
        # additionalGids is a spec-level array while the gid is per node, so a
        # class spanning several groups must grant all of them. Granting only
        # the most common one leaves the differing nodes unopenable.
        self.assertEqual(gen.node_additional_gids([44, 1002, 44]),
                         [44, 1002])
        # Order is stable and a root gid is still dropped from the set.
        self.assertEqual(gen.node_additional_gids([1002, 0, 44]),
                         [44, 1002])

    def test_additional_gids_drops_root(self):
        # The runtime skips a 0 gid, so emitting it would be a no-op entry.
        # A class can end up empty that way, nothing being granted on top of
        # what its paths are owned by.
        self.assertEqual(gen.node_additional_gids(0), [])
        self.assertEqual(gen.node_additional_gids([0]), [])

    def test_nothing_is_granted_beyond_the_groups_read(self):
        # A spec names the groups owning the paths the class hands over and no
        # group picked for the container. It is also what makes --gid a
        # replacement rather than an addition.
        self.assertEqual(gen.node_additional_gids([4242]), [4242])

    def test_no_group_is_invented_for_any_class(self):
        # There is no per-class fallback of any kind: what a spec grants is
        # what was read off the host paths, so a class whose paths named no
        # group grants nothing and the container joins nothing for it. This
        # holds for every class alike -- none of them has a group of its own
        # compiled in here or looked up by name.
        with mock.patch.object(gen.os, "stat", fake_stat({})):
            for cdiclass in gen.known_classes:
                gidmap = gen.node_gid_map(cdiclass, ["/dev/video0"])
                self.assertEqual(gidmap, {}, cdiclass)
                self.assertEqual(
                    gen.node_additional_gids(list(gidmap.values())), [],
                    cdiclass)

    def test_mounts_only_for_fastrpc(self):
        mounts = [{"hostPath": "/x", "containerPath": "/x", "options": ["ro", "bind"]}]
        gpu = gen.build_cdi_spec("gpu", [], [], mounts)
        self.assertNotIn("mounts", gpu["containerEdits"])
        cdsp = gen.build_cdi_spec("fastrpc-cdsp", [], [], mounts)
        self.assertEqual(cdsp["containerEdits"]["mounts"], mounts)

    def test_mount_none_placeholders_filtered(self):
        # main() pre-allocates the mount list with None placeholders; build_cdi_spec
        # must strip them so the emitted spec never contains null mount entries.
        mounts = [None, {"hostPath": "/x", "containerPath": "/x", "options": ["ro", "bind"]}, None]
        cdsp = gen.build_cdi_spec("fastrpc-cdsp", [], [], mounts)
        self.assertEqual(len(cdsp["containerEdits"]["mounts"]), 1)
        self.assertNotIn(None, cdsp["containerEdits"]["mounts"])

    def test_env_passthrough(self):
        env = ["MACHINE_NAME=Synthetic Board"]
        spec = gen.build_cdi_spec("fastrpc-adsp", [], env, [])
        self.assertEqual(spec["containerEdits"]["env"], env)

    def test_single_unnamed_node_has_no_index(self):
        # A lone node without a trailing number should not gain a '0' suffix.
        devices = gen.generate_devicenodes_cdi("dmaheap-system", ["/dev/dma_heap/system"])
        names = [d["name"] for d in devices]
        self.assertIn("dmaheap-system", names)
        self.assertIn("dmaheap-system:all", names)

    def test_secure_sibling_folded_into_parent(self):
        # /dev/fastrpc-cdsp-secure must ride along with its non-secure parent
        # rather than producing an independent top-level entry.
        nodes = ["/dev/fastrpc-cdsp", "/dev/fastrpc-cdsp-secure"]
        devices = gen.generate_devicenodes_cdi("fastrpc-cdsp", nodes)
        named = {d["name"]: d for d in devices}
        # No entry should be named after the -secure node directly.
        self.assertNotIn("fastrpc-cdsp-secure", named)
        parent = named["fastrpc-cdsp"]
        paths = [n["path"] for n in parent["containerEdits"]["deviceNodes"]]
        self.assertIn("/dev/fastrpc-cdsp", paths)
        self.assertIn("/dev/fastrpc-cdsp-secure", paths)

    def test_legacy_monolithic_cdi_removed(self):
        # An old single-file qualcomm.json left in /run/cdi must be removed so it
        # cannot define stale/conflicting devices alongside the per-class files.
        with tempfile.TemporaryDirectory() as d:
            cdi_dir = Path(d) / "run" / "cdi"
            cdi_dir.mkdir(parents=True)
            legacy = cdi_dir / "qualcomm.json"
            legacy.write_text('{"cdiVersion": "0.6.0", "kind": "qualcomm.com/legacy"}')

            rc = run_generator(["-d", d])

            self.assertEqual(rc, 0)
            self.assertFalse(legacy.exists(), "legacy monolithic CDI was not removed")
            # The per-class files use a different name and must still be written.
            self.assertTrue((cdi_dir / "qualcomm-gpu.json").is_file())

    def test_legacy_monolithic_cdi_preserved_on_dry_run(self):
        # A dry run reports what it would remove but must not touch the file.
        with tempfile.TemporaryDirectory() as d:
            cdi_dir = Path(d) / "run" / "cdi"
            cdi_dir.mkdir(parents=True)
            legacy = cdi_dir / "qualcomm.json"
            legacy.write_text("{}")

            rc = run_generator(["-d", d, "-n"])

            self.assertEqual(rc, 0)
            self.assertTrue(legacy.exists(), "dry run must not remove the legacy CDI")

    def _spec(self, destdir, filename):
        return json.loads((Path(destdir) / "run" / "cdi" / filename).read_text())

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
            for path in sorted((Path(d) / "run" / "cdi").glob("*.json")):
                spec = json.loads(path.read_text())
                self.assertNotIn("hooks", spec.get("containerEdits", {}),
                                 path.name)
                self.assertNotIn("vendorhook", json.dumps(spec), path.name)

    def test_generated_files_carry_additional_gids(self):
        # Each class grants the groups owning its own nodes, so the container
        # can reach what it is given without any host-side permission change,
        # and grants nothing else. The numbers are the board's: a target under
        # another image numbers these groups differently and the spec follows
        # it, nothing here being compiled in.
        with tempfile.TemporaryDirectory() as d:
            nodegids = {"/dev/video0": 44, "/dev/video1": 44,
                        "/dev/dri/renderD128": 993,
                        "/dev/dma_heap/system": 992,
                        "/dev/fastrpc-cdsp": 999,
                        "/dev/fastrpc-cdsp-secure": 999,
                        "/dev/fastrpc-adsp": 999}
            self.assertEqual(run_generator(["-d", d], node_gids=nodegids), 0)
            for cdiclass, granted in (("v4l2", [44]), ("gpu", [993]),
                                      ("dmaheap", [992]),
                                      ("fastrpc-cdsp", [999]),
                                      ("fastrpc-adsp", [999])):
                filename = "qualcomm-%s.json" % cdiclass
                spec = self._spec(d, filename)
                self.assertEqual(spec["containerEdits"]["additionalGids"],
                                 granted, filename)

    def test_a_host_whose_nodes_name_no_group(self):
        # Nodes that could not be stat()ed name no group, and nothing stands
        # in for one: the spec grants none rather than a number picked for the
        # container.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d]), 0)
            spec = self._spec(d, "qualcomm-v4l2.json")
            self.assertNotIn("additionalGids", spec["containerEdits"])

    def test_gid_override_reaches_additional_gids(self):
        # --gid is what names a group for a path that has none of its own.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(run_generator(["-d", d, "--gid", "1234"]), 0)
            for cdiclass in ("gpu", "v4l2", "dmaheap"):
                spec = self._spec(d, "qualcomm-%s.json" % cdiclass)
                self.assertEqual(spec["containerEdits"]["additionalGids"],
                                 [1234], cdiclass)

    def test_gid_override_beats_host_node_group(self):
        # It replaces the group read from every path rather than adding to it,
        # so the spec grants exactly the one group asked for.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                run_generator(["-d", d, "--gid", "1234"],
                              node_gids=ALL_NODES_STAT), 0)
            spec = self._spec(d, "qualcomm-gpu.json")
            self.assertEqual(spec["containerEdits"]["additionalGids"], [1234])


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
        path = Path(spec_dir) / ("qualcomm-%s.json" % cdiclass)
        with open(path, "w") as f:
            json.dump(spec, f)
        return path

    def _assert_valid(self, spec_dir):
        rc, out = self._validate_dir(spec_dir)
        self.assertEqual(rc, 0, "cdi validate reported errors:\n%s" % out)

    def test_gpu_spec_validates(self):
        nodes = ["/dev/dri/renderD128", "/dev/dri/renderD129"]
        devices = gen.generate_devicenodes_cdi("renderD", nodes)
        spec = gen.build_cdi_spec("gpu", devices, [], [])
        with tempfile.TemporaryDirectory() as d:
            self._write_spec(d, "gpu", spec)
            self._assert_valid(d)

    def test_v4l2_spec_validates(self):
        nodes = ["/dev/video%d" % i for i in range(5)]
        devices = gen.generate_devicenodes_cdi("video", nodes)
        spec = gen.build_cdi_spec("v4l2", devices, [], [])
        with tempfile.TemporaryDirectory() as d:
            self._write_spec(d, "v4l2", spec)
            self._assert_valid(d)

    def test_dmaheap_spec_validates(self):
        devices = gen.generate_devicenodes_cdi("dmaheap-system", ["/dev/dma_heap/system"])
        spec = gen.build_cdi_spec("dmaheap", devices, [], [])
        with tempfile.TemporaryDirectory() as d:
            self._write_spec(d, "dmaheap", spec)
            self._assert_valid(d)

    def test_fastrpc_spec_with_mounts_and_env_validates(self):
        nodes = ["/dev/fastrpc-cdsp", "/dev/fastrpc-cdsp-secure"]
        devices = gen.generate_devicenodes_cdi("fastrpc-cdsp", nodes)
        mounts = [{"hostPath": "/usr/share/foo/bar/1.0/aarch64/dsp/",
                   "containerPath": "/usr/share/foo/bar/1.0/aarch64/dsp/",
                   "options": ["nosuid", "ro", "bind"]}]
        env = ["MACHINE_NAME=Synthetic Board"]
        spec = gen.build_cdi_spec("fastrpc-cdsp", devices, env, mounts)
        with tempfile.TemporaryDirectory() as d:
            self._write_spec(d, "fastrpc-cdsp", spec)
            self._assert_valid(d)

    def test_fastrpc_spec_with_empty_mounts_validates(self):
        # When no DSP firmware is found the generator still emits "mounts": [].
        devices = gen.generate_devicenodes_cdi("fastrpc-adsp", ["/dev/fastrpc-adsp"])
        spec = gen.build_cdi_spec("fastrpc-adsp", devices, [], [])
        with tempfile.TemporaryDirectory() as d:
            self._write_spec(d, "fastrpc-adsp", spec)
            self._assert_valid(d)

    def test_full_generator_run_validates(self):
        # Drive main() end to end with synthetic device discovery so every class
        # is produced, then validate the whole set of written files together.
        with tempfile.TemporaryDirectory() as d:
            rc = run_generator(["-d", d])

            self.assertEqual(rc, 0)
            cdi_dir = Path(d) / "run" / "cdi"
            written = sorted(p.name for p in cdi_dir.glob("*.json"))
            self.assertEqual(written, [
                "qualcomm-dmaheap.json",
                "qualcomm-fastrpc-adsp.json",
                "qualcomm-fastrpc-cdsp.json",
                "qualcomm-gpu.json",
                "qualcomm-v4l2.json",
            ])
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
