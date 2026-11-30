"""Contract tests for the accessibility helper scripts.

These tests are headless: they never import ``gi``, never touch X11/D-Bus and
never capture pixels. They exercise the pure pieces of
``scripts/linux-accessibility.py`` through duck-typed node objects, and check
the macOS helper's source contract (and typecheck it when ``swiftc`` exists).
"""
import importlib.util
import contextlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
LINUX_HELPER = ROOT / "scripts" / "linux-accessibility.py"
MACOS_HELPER = ROOT / "scripts" / "macos-accessibility.swift"


def load_helper():
    spec = importlib.util.spec_from_file_location("linux_accessibility", LINUX_HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helper = load_helper()


class FakeAtspi:
    class StateType:
        FOCUSED = "FOCUSED"
        ACTIVE = "ACTIVE"
        PROTECTED = "PROTECTED"
        DEFUNCT = "DEFUNCT"

    class CoordType:
        SCREEN = 0


class FakeStateSet:
    def __init__(self, states):
        self.states = set(states)

    def contains(self, state):
        return state in self.states


class FakeText:
    def __init__(self, text):
        self.text = text

    def get_character_count(self):
        return len(self.text)

    def get_text(self, start, end):
        return self.text[start:end]


class FakeNode:
    def __init__(self, role, name="", text=None, states=(), children=(), bounds=None, pid=None):
        self.role = role
        self.name = name
        self.text = text
        self.states = states
        self.children = list(children)
        self.bounds = bounds
        self.pid = pid

    def get_role_name(self):
        return self.role

    def get_name(self):
        return self.name

    def get_text_iface(self):
        return FakeText(self.text) if self.text is not None else None

    def get_state_set(self):
        return FakeStateSet(self.states)

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, index):
        return self.children[index]

    def get_extents(self, coord_type):
        return self.bounds

    def get_process_id(self):
        return self.pid


class FakeBounds:
    def __init__(self, x, y, width, height):
        self.x = x
        self.y = y
        self.width = width
        self.height = height


class LazyActivationNode(FakeNode):
    """Chromium-like node: children appear only after a native accessor call."""

    def __init__(self, *args, lazy_children=(), relation_targets=(), **kwargs):
        super().__init__(*args, **kwargs)
        self._pending = list(lazy_children)
        self.relation_targets = list(relation_targets)
        self.activation_calls = []

    def _publish(self):
        if self._pending:
            self.children = list(self._pending)
            self._pending = []

    def get_relation_set(self):
        self.activation_calls.append("get_relation_set")
        self._publish()
        # Relation targets are deliberately unrelated objects. The helper
        # must discard them rather than widen the authorized read scope.
        return [("labelled", self.relation_targets)] if self.relation_targets else []

    def get_child_count(self):
        return len(self.children)


def native_node(role, path, bus=":1.42", **kwargs):
    node = FakeNode(role, **kwargs)
    node.app = types.SimpleNamespace(bus_name=bus)
    node.path = path
    return node


class DelayedDocument(FakeNode):
    """Empty document whose renderer text appears after N readiness reads."""

    def __init__(self, *args, pending=(), delay=3, **kwargs):
        super().__init__(*args, **kwargs)
        self._pending_text = list(pending)
        self._delay = delay
        self._reads = 0

    def get_child_count(self):
        self._reads += 1
        if self._reads >= self._delay and self._pending_text:
            self.children = list(self._pending_text)
            self._pending_text = []
        return len(self.children)


def sample_desktop():
    paragraph = FakeNode("paragraph", text="Find two numbers that sum to a target")
    entry = FakeNode("entry", name="Answer", text="", states=("FOCUSED",))
    image = FakeNode("image", name="Chart", bounds=FakeBounds(10, 20, 300, 200))
    password = FakeNode("password text", name="Secret", text="hunter2")
    app = FakeNode(
        "frame",
        name="Firefox",
        pid=4321,
        states=("ACTIVE",),
        children=[paragraph, entry, image, password],
    )
    return FakeNode("desktop", children=[app]), app


class ArgumentParsingTests(unittest.TestCase):
    def test_module_import_does_not_require_gi(self):
        real_import = __import__

        def reject_gi(name, *args, **kwargs):
            if name == "gi" or name.startswith("gi."):
                raise AssertionError("importing the helper must not load gi")
            return real_import(name, *args, **kwargs)

        spec = importlib.util.spec_from_file_location("linux_accessibility_no_gi", LINUX_HELPER)
        module = importlib.util.module_from_spec(spec)
        with mock.patch("builtins.__import__", reject_gi):
            spec.loader.exec_module(module)

    def test_defaults_are_tree_mode(self):
        args = helper.parse_args([])
        self.assertEqual(args.mode, "tree")
        self.assertEqual(args.max_nodes, 800)
        self.assertEqual(args.max_depth, 20)
        self.assertEqual(args.max_chars, 32000)

    def test_flags_are_honoured(self):
        args = helper.parse_args(
            ["--mode", "text", "--max-nodes", "5", "--max-depth", "2", "--max-chars", "99"]
        )
        self.assertEqual(args.mode, "text")
        self.assertEqual(args.max_nodes, 5)
        self.assertEqual(args.max_depth, 2)
        self.assertEqual(args.max_chars, 99)

    def test_negative_bounds_are_clamped(self):
        args = helper.parse_args(["--max-nodes", "-1", "--max-depth", "-3", "--max-chars", "-9"])
        self.assertEqual((args.max_nodes, args.max_depth, args.max_chars), (0, 0, 0))

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(SystemExit):
            helper.parse_args(["--mode", "bogus"])


class ClassificationTests(unittest.TestCase):
    def test_image_roles(self):
        for role in ("image", "canvas", "graphic", "icon", "chart", "drawing", "figure", "image button"):
            self.assertTrue(helper.role_is_image(role), role)
        for role in ("push button", "entry", "label", ""):
            self.assertFalse(helper.role_is_image(role), role)

    def test_protected_roles(self):
        self.assertTrue(helper.role_is_protected("password text"))
        self.assertTrue(helper.role_is_protected("secure entry"))
        self.assertTrue(helper.role_is_protected("entry", True))
        self.assertFalse(helper.role_is_protected("entry"))
        self.assertFalse(helper.role_is_protected("label", False))

    def test_bounds_normalisation(self):
        self.assertEqual(helper.normalize_bounds((1, 2, 3, 4)), [1, 2, 3, 4])
        self.assertEqual(helper.normalize_bounds(FakeBounds(5, 6, 7, 8)), [5, 6, 7, 8])
        self.assertIsNone(helper.normalize_bounds(None))
        self.assertIsNone(helper.normalize_bounds((0, 0, 0, 4)))
        self.assertIsNone(helper.normalize_bounds((0, 0, -3, 4)))
        self.assertIsNone(helper.normalize_bounds(("x", 0, 1, 1)))
        self.assertIsNone(helper.normalize_bounds((0, 0, float("inf"), 1)))


class TreeShapeTests(unittest.TestCase):
    def test_json_shape_and_parent_linkage(self):
        desktop, _ = sample_desktop()
        payload = helper.extract_tree(desktop, FakeAtspi, helper.parse_args([]))
        self.assertEqual(
            set(payload),
            {"schema", "source", "app", "pid", "truncated", "node_count", "nodes"},
        )
        self.assertEqual(payload["schema"], 1)
        self.assertEqual(payload["source"], "atspi")
        self.assertEqual(payload["app"], "Firefox")
        self.assertEqual(payload["pid"], 4321)
        self.assertEqual(payload["node_count"], len(payload["nodes"]))
        self.assertEqual(payload["node_count"], 5)

        nodes = payload["nodes"]
        self.assertEqual([node["id"] for node in nodes], [1, 2, 3, 4, 5])
        self.assertIsNone(nodes[0]["parent"])
        for node in nodes[1:]:
            self.assertEqual(node["parent"], 1)
        for node in nodes:
            self.assertEqual(
                set(node),
                {"id", "parent", "role", "name", "text", "focused", "bounds", "image", "protected"},
            )

    def test_image_flag_and_bounds(self):
        desktop, _ = sample_desktop()
        payload = helper.extract_tree(desktop, FakeAtspi, helper.parse_args([]))
        image = next(node for node in payload["nodes"] if node["role"] == "image")
        self.assertTrue(image["image"])
        self.assertEqual(image["bounds"], [10, 20, 300, 200])
        paragraph = next(node for node in payload["nodes"] if node["role"] == "paragraph")
        self.assertFalse(paragraph["image"])
        self.assertIsNone(paragraph["bounds"])

    def test_protected_nodes_carry_no_text(self):
        desktop, _ = sample_desktop()
        payload = helper.extract_tree(desktop, FakeAtspi, helper.parse_args([]))
        password = next(node for node in payload["nodes"] if node["role"] == "password text")
        self.assertTrue(password["protected"])
        self.assertEqual(password["text"], "")

    def test_protected_state_suppresses_text_on_regular_role(self):
        field = FakeNode("entry", text="sensitive value", states=("PROTECTED",))
        app = FakeNode("frame", states=("ACTIVE",), children=[field])
        payload = helper.extract_tree(
            FakeNode("desktop", children=[app]), FakeAtspi, helper.parse_args([])
        )
        protected = payload["nodes"][1]
        self.assertTrue(protected["protected"])
        self.assertEqual(protected["text"], "")

    def test_focused_node_and_ancestors_are_marked(self):
        desktop, _ = sample_desktop()
        payload = helper.extract_tree(desktop, FakeAtspi, helper.parse_args([]))
        by_id = {node["id"]: node for node in payload["nodes"]}
        focused = [node for node in payload["nodes"] if node["focused"]]
        self.assertEqual({node["role"] for node in focused}, {"frame", "entry"})
        self.assertTrue(by_id[1]["focused"])

    def test_max_nodes_truncates(self):
        desktop, _ = sample_desktop()
        payload = helper.extract_tree(
            desktop, FakeAtspi, helper.parse_args(["--max-nodes", "2"])
        )
        self.assertEqual(payload["node_count"], 2)
        self.assertTrue(payload["truncated"])

    def test_max_chars_truncates_text(self):
        desktop, app = sample_desktop()
        # Keep the app label from consuming the content budget in this test.
        app.name = ""
        payload = helper.extract_tree(
            desktop, FakeAtspi, helper.parse_args(["--max-chars", "5"])
        )
        paragraph = next(node for node in payload["nodes"] if node["role"] == "paragraph")
        self.assertEqual(paragraph["text"], "Find ")
        self.assertLessEqual(
            sum(len(node["name"]) + len(node["text"]) for node in payload["nodes"]), 5
        )
        self.assertTrue(payload["truncated"])

    def test_max_chars_also_bounds_node_names(self):
        app = FakeNode("frame", name="Long application name", states=("ACTIVE",))
        desktop = FakeNode("desktop", children=[app])
        payload = helper.extract_tree(
            desktop, FakeAtspi, helper.parse_args(["--max-chars", "3"])
        )
        self.assertEqual(payload["app"], "Lon")
        self.assertEqual(payload["nodes"][0]["name"], "Lon")
        self.assertTrue(payload["truncated"])

    def test_preorder_and_parent_ids_for_nested_nodes(self):
        leaf = FakeNode("label", name="leaf")
        branch = FakeNode("group", name="branch", children=[leaf])
        app = FakeNode("frame", states=("ACTIVE",), children=[branch])
        desktop = FakeNode("desktop", children=[app])
        nodes = helper.extract_tree(desktop, FakeAtspi, helper.parse_args([]))["nodes"]
        self.assertEqual([node["role"] for node in nodes], ["frame", "group", "label"])
        self.assertEqual([node["parent"] for node in nodes], [None, 1, 2])

    def test_multiple_focused_flags_resolve_to_one_path(self):
        first = FakeNode("entry", states=("FOCUSED",))
        second = FakeNode("entry", states=("FOCUSED",))
        app = FakeNode("frame", states=("ACTIVE",), children=[first, second])
        nodes = helper.extract_tree(
            FakeNode("desktop", children=[app]), FakeAtspi, helper.parse_args([])
        )["nodes"]
        self.assertEqual([node["focused"] for node in nodes], [True, True, False])

    def test_deepest_focus_wins_over_ancestor_focus_flags(self):
        leaf = FakeNode("entry", states=("FOCUSED",))
        first_branch = FakeNode("group", states=("FOCUSED",))
        second_branch = FakeNode("group", children=[leaf])
        app = FakeNode(
            "frame", states=("ACTIVE", "FOCUSED"), children=[first_branch, second_branch]
        )
        nodes = helper.extract_tree(
            FakeNode("desktop", children=[app]), FakeAtspi, helper.parse_args([])
        )["nodes"]
        self.assertEqual([node["focused"] for node in nodes], [True, False, True, True])

    def test_child_limit_marks_tree_truncated(self):
        app = FakeNode(
            "frame",
            states=("ACTIVE",),
            children=[FakeNode("label", name=str(index)) for index in range(helper.MAX_CHILDREN + 1)],
        )
        payload = helper.extract_tree(
            FakeNode("desktop", children=[app]), FakeAtspi, helper.parse_args([])
        )
        self.assertEqual(payload["node_count"], helper.MAX_CHILDREN + 1)
        self.assertTrue(payload["truncated"])

    def test_max_depth_truncates(self):
        desktop, _ = sample_desktop()
        payload = helper.extract_tree(
            desktop, FakeAtspi, helper.parse_args(["--max-depth", "0"])
        )
        self.assertEqual(payload["node_count"], 1)
        self.assertTrue(payload["truncated"])

    def test_no_foreground_application_yields_empty_tree(self):
        empty_desktop = FakeNode("desktop", children=[])
        payload = helper.extract_tree(empty_desktop, FakeAtspi, helper.parse_args([]))
        self.assertEqual(payload["node_count"], 0)
        self.assertEqual(payload["nodes"], [])
        self.assertEqual(payload["app"], "")


class OwnWindowTests(unittest.TestCase):
    def test_own_window_raises(self):
        app = FakeNode("frame", name="SocketStream", pid=99, states=("ACTIVE",))
        desktop = FakeNode("desktop", children=[app])
        with self.assertRaises(helper.OwnWindowError):
            helper.extract_tree(desktop, FakeAtspi, helper.parse_args([]))

    def test_own_window_by_pid(self):
        import os

        app = FakeNode("frame", name="Firefox", pid=4242, states=("ACTIVE",))
        desktop = FakeNode("desktop", children=[app])
        previous = os.environ.get("SOCKET_STREAM_GUI_PID")
        os.environ["SOCKET_STREAM_GUI_PID"] = "4242"
        try:
            with self.assertRaises(helper.OwnWindowError):
                helper.extract_tree(desktop, FakeAtspi, helper.parse_args([]))
        finally:
            if previous is None:
                os.environ.pop("SOCKET_STREAM_GUI_PID", None)
            else:
                os.environ["SOCKET_STREAM_GUI_PID"] = previous


class MainExitCodeTests(unittest.TestCase):
    @staticmethod
    def run_with_atspi(desktop):
        gi = types.ModuleType("gi")
        gi.require_version = lambda *_args: None
        repository = types.ModuleType("gi.repository")

        def get_desktop(_index):
            if isinstance(desktop, BaseException):
                raise desktop
            return desktop

        repository.Atspi = types.SimpleNamespace(
            StateType=FakeAtspi.StateType,
            CoordType=FakeAtspi.CoordType,
            get_desktop=get_desktop,
        )
        gi.repository = repository
        with mock.patch.dict(sys.modules, {"gi": gi, "gi.repository": repository}):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = helper.main([])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_success_exit_code_zero(self):
        code, stdout, _stderr = self.run_with_atspi(FakeNode("desktop"))
        self.assertEqual(code, 0)
        self.assertEqual(__import__("json").loads(stdout)["nodes"], [])

    def test_backend_unavailable_exit_code_two(self):
        with mock.patch.dict(sys.modules, {"gi": None}):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(helper.main([]), 2)

    def test_read_failure_exit_code_three(self):
        code, _stdout, stderr = self.run_with_atspi(RuntimeError("broken backend"))
        self.assertEqual(code, 3)
        self.assertIn("AT-SPI read failed", stderr)

    def test_own_window_exit_code_four(self):
        app = FakeNode("frame", name="SocketStream", states=("ACTIVE",))
        code, _stdout, _stderr = self.run_with_atspi(FakeNode("desktop", children=[app]))
        self.assertEqual(code, 4)


class LegacyTextModeTests(unittest.TestCase):
    def test_text_mode_is_newline_joined(self):
        paragraph = FakeNode("paragraph", text="Find two numbers that sum to a target")
        label = FakeNode("label", name="Label text")
        app = FakeNode("frame", name="Firefox", pid=1, states=("ACTIVE",), children=[paragraph, label])
        desktop = FakeNode("desktop", children=[app])
        text = helper.extract(desktop, FakeAtspi)
        self.assertEqual(text, "Find two numbers that sum to a target\nLabel text")

    def test_text_mode_skips_protected(self):
        password = FakeNode("password text", name="Secret", text="hunter2")
        app = FakeNode("frame", name="Firefox", pid=1, states=("ACTIVE",), children=[password])
        desktop = FakeNode("desktop", children=[app])
        self.assertEqual(helper.extract(desktop, FakeAtspi), "")

    def test_text_mode_without_foreground_is_empty(self):
        desktop = FakeNode("desktop", children=[])
        self.assertEqual(helper.extract(desktop, FakeAtspi), "")


def _desktop_with_selected(frame, *other_apps):
    return FakeNode("desktop", children=[FakeNode("application", children=[frame]), *other_apps])


def _chrome_identity(frame, name="Google Chrome"):
    frame.app = FakeNode("application", name=name)
    return frame


class LazyChromiumHydrationTests(unittest.TestCase):
    """Production cold-Chrome evidence: one node, zero expected text markers."""

    def setUp(self):
        patcher = mock.patch.object(helper.time, "sleep")
        self.sleep_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def test_cold_chrome_exposes_page_markers_after_one_scoped_wake(self):
        first = FakeNode("paragraph", text="QUESTION_MARKER_ONE what is the time complexity")
        second = FakeNode("paragraph", text="QUESTION_MARKER_TWO explain the invariant")
        doc = FakeNode("document web", name="Practice page", children=[first, second])
        frame = _chrome_identity(LazyActivationNode(
            "frame", name="Google Chrome", states=("ACTIVE",), lazy_children=[doc]))
        tree = helper.extract_tree(_desktop_with_selected(frame), FakeAtspi, helper.parse_args([]))
        payload = json.dumps(tree)
        self.assertIn("QUESTION_MARKER_ONE", payload)
        self.assertIn("QUESTION_MARKER_TWO", payload)
        self.assertGreater(tree["node_count"], 1)
        self.assertFalse(tree["truncated"])
        self.assertEqual(frame.activation_calls, ["get_relation_set"])
        # The document was complete as soon as the tree was woken.
        self.sleep_mock.assert_not_called()

    def test_cold_chrome_waits_for_text_that_publishes_late(self):
        marker = FakeNode("paragraph", text="LATE_HYDRATED_QUESTION explain this algorithm")
        doc = DelayedDocument("document web", pending=[marker], delay=3)
        frame = _chrome_identity(LazyActivationNode(
            "frame", states=("ACTIVE",), lazy_children=[doc]))
        tree = helper.extract_tree(_desktop_with_selected(frame), FakeAtspi, helper.parse_args([]))
        self.assertIn("LATE_HYDRATED_QUESTION", json.dumps(tree))
        self.assertFalse(tree["truncated"])
        self.assertEqual(self.sleep_mock.call_count, helper.HYDRATION_MIN_ATTEMPTS)

    def test_activation_is_scoped_to_the_verified_window(self):
        selected = LazyActivationNode("frame", states=("ACTIVE",), lazy_children=[
            FakeNode("document web", children=[FakeNode("paragraph", text="SELECTED_QUESTION")])])
        background = LazyActivationNode("frame", lazy_children=[
            FakeNode("document web", children=[FakeNode("paragraph", text="BACKGROUND_PRIVATE")])])
        desktop = FakeNode("desktop", children=[
            FakeNode("application", children=[selected]),
            FakeNode("application", children=[background]),
        ])
        payload = json.dumps(helper.extract_tree(desktop, FakeAtspi, helper.parse_args([])))
        self.assertIn("SELECTED_QUESTION", payload)
        self.assertNotIn("BACKGROUND_PRIVATE", payload)
        self.assertEqual(selected.activation_calls, ["get_relation_set"])
        self.assertEqual(background.activation_calls, [])

    def test_relation_targets_are_discarded(self):
        unrelated = FakeNode("paragraph", text="RELATION_TARGET_PRIVATE")
        doc = FakeNode("document web", children=[FakeNode("paragraph", text="question")])
        frame = LazyActivationNode("frame", states=("ACTIVE",), lazy_children=[doc],
                                   relation_targets=[unrelated])
        payload = json.dumps(helper.extract_tree(
            _desktop_with_selected(frame), FakeAtspi, helper.parse_args([])))
        self.assertNotIn("RELATION_TARGET_PRIVATE", payload)

    def test_activation_retries_are_bounded_when_tree_stays_empty(self):
        frame = _chrome_identity(LazyActivationNode("frame", states=("ACTIVE",)))
        frame.get_relation_set = mock.Mock(side_effect=frame._publish)
        helper.extract_tree(_desktop_with_selected(frame), FakeAtspi, helper.parse_args([]))
        self.assertEqual(frame.get_relation_set.call_count, helper.AX_ACTIVATION_ATTEMPTS)

    def test_one_failed_signal_does_not_abort_the_read(self):
        doc = FakeNode("document web", children=[FakeNode("paragraph", text="still readable")])
        frame = LazyActivationNode("frame", states=("ACTIVE",), lazy_children=[doc])
        frame.get_relation_set = mock.Mock(side_effect=RuntimeError("defunct proxy"))
        frame.get_attributes = frame._publish
        tree = helper.extract_tree(_desktop_with_selected(frame), FakeAtspi, helper.parse_args([]))
        self.assertIn("still readable", json.dumps(tree))

    def test_text_mode_wakes_the_selected_window(self):
        doc = FakeNode("document web", children=[FakeNode("paragraph", text="two sum")])
        frame = LazyActivationNode("frame", states=("ACTIVE",), lazy_children=[doc])
        text = helper.extract(_desktop_with_selected(frame), FakeAtspi)
        self.assertIn("two sum", text)
        self.assertEqual(frame.activation_calls, ["get_relation_set"])

    def test_cold_no_publication_is_reported_partial_not_complete(self):
        frame = _chrome_identity(LazyActivationNode("frame", states=("ACTIVE",)))
        tree = helper.extract_tree(_desktop_with_selected(frame), FakeAtspi, helper.parse_args([]))
        self.assertEqual(tree["node_count"], 1)
        self.assertTrue(tree["truncated"])
        self.assertEqual(self.sleep_mock.call_count, helper.HYDRATION_ATTEMPTS)

    def test_empty_document_beside_chrome_controls_is_partial(self):
        toolbar = [FakeNode("push button", name=f"tool {index}") for index in range(5)]
        doc = FakeNode("document web", children=[])
        frame = _chrome_identity(LazyActivationNode(
            "frame", states=("ACTIVE",), lazy_children=[*toolbar, doc]))
        tree = helper.extract_tree(_desktop_with_selected(frame), FakeAtspi, helper.parse_args([]))
        self.assertEqual(tree["node_count"], 7)
        self.assertTrue(tree["truncated"])

    def test_chromium_readiness_ignores_control_labels(self):
        doc = FakeNode("document web", children=[FakeNode("button", name="Toolbar action")])
        self.assertEqual(helper.document_readiness(doc, FakeAtspi, require_text=True), "busy")

    def test_warm_read_never_sleeps(self):
        doc = FakeNode("document web", children=[FakeNode("paragraph", text="question")])
        frame = LazyActivationNode("frame", states=("ACTIVE",), children=[doc])
        cold, browser, settled = helper.hydrate_selected_window(frame, FakeAtspi, 800)
        self.assertFalse(cold)
        self.assertTrue(browser)
        self.assertFalse(settled)
        self.sleep_mock.assert_not_called()

    def test_no_activation_on_protected_defunct_or_zero_budget_roots(self):
        for role, states in (("frame", ("PROTECTED",)), ("frame", ("DEFUNCT",)), (None, ())):
            with self.subTest(role=role, states=states):
                frame = LazyActivationNode(role, states=states)
                self.assertEqual(helper.hydrate_selected_window(frame, FakeAtspi, 800),
                                 (False, False, False))
                self.assertEqual(frame.activation_calls, [])
        frame = LazyActivationNode("frame", states=("ACTIVE",))
        self.assertEqual(helper.hydrate_selected_window(frame, FakeAtspi, 0),
                         (False, False, False))
        self.assertEqual(frame.activation_calls, [])
        self.sleep_mock.assert_not_called()

    def test_browser_budget_reaches_page_text_behind_a_wide_toolbar(self):
        deep = FakeNode("panel")
        for _ in range(900):
            deep = FakeNode("filler", children=[deep])
        doc = FakeNode("document web", name="Practice page",
                       children=[FakeNode("paragraph", text="THE_QUESTION_TEXT")])
        frame = _chrome_identity(FakeNode("frame", states=("ACTIVE",), children=[deep, doc]))
        tree = helper.extract_tree(_desktop_with_selected(frame), FakeAtspi,
                                   helper.parse_args(["--max-nodes", "5"]))
        self.assertIn("THE_QUESTION_TEXT", json.dumps(tree))
        self.assertEqual(tree["node_count"], 5)
        self.assertTrue(tree["truncated"])

    def test_nonbrowser_keeps_depth_first_budget_selection(self):
        root = FakeNode("panel")
        deep = root
        for _ in range(900):
            node = FakeNode("filler")
            deep.children.append(node)
            deep = node
        deep.children.append(FakeNode("paragraph", text="DEEP_TARGET"))
        frame = FakeNode("frame", states=("ACTIVE",), children=[
            root, FakeNode("paragraph", text="LATE_TARGET")])
        dfs = helper.build_tree(frame, FakeAtspi, 5, 20, 1000, breadth_first=False)
        bfs = helper.build_tree(frame, FakeAtspi, 5, 20, 1000, breadth_first=True)
        self.assertNotIn("LATE_TARGET", json.dumps(dfs))
        self.assertIn("LATE_TARGET", json.dumps(bfs))

    def test_breadth_first_emission_stays_in_source_reading_order(self):
        first = FakeNode("push button", name="first")
        doc = FakeNode("document web", children=[FakeNode("paragraph", text="question")])
        last = FakeNode("push button", name="last")
        frame = FakeNode("frame", states=("ACTIVE",), children=[first, doc, last])
        nodes = helper.build_tree(frame, FakeAtspi, 20, 20, 1000,
                                  breadth_first=True)["nodes"]
        self.assertEqual([node["role"] for node in nodes],
                         ["frame", "push button", "document web", "paragraph", "push button"])
        self.assertEqual([node["name"] for node in nodes if node["role"] == "push button"],
                         ["first", "last"])
        self.assertEqual([node["parent"] for node in nodes], [None, 1, 1, 3, 1])

    def test_protected_node_issues_no_component_call(self):
        secret = FakeNode("password text", name="SECRET_NAME", text="SECRET_TEXT")
        secret.get_extents = mock.Mock(side_effect=AssertionError("component read"))
        frame = FakeNode("frame", states=("ACTIVE",), children=[secret])
        tree = helper.build_tree(frame, FakeAtspi, 20, 20, 1000, breadth_first=True)
        self.assertIsNone(tree["nodes"][1]["bounds"])
        secret.get_extents.assert_not_called()


class WaylandForegroundTests(unittest.TestCase):
    def test_gnome_decoration_mirrors_do_not_shadow_the_application_tree(self):
        for mirror in helper.COMPOSITOR_APPLICATIONS:
            with self.subTest(mirror=mirror):
                decoration = FakeNode("application", name=mirror, children=[
                    FakeNode("frame", name="Browser", states=("ACTIVE",))])
                frame = FakeNode("frame", name="Browser", states=("ACTIVE",),
                                 children=[FakeNode("paragraph", text="Native Wayland question")])
                desktop = FakeNode("desktop", children=[
                    decoration, FakeNode("application", children=[frame])])
                self.assertIs(helper.select_foreground(desktop, FakeAtspi), frame)
                self.assertEqual(helper.extract(desktop, FakeAtspi), "Native Wayland question")

    def test_active_mirror_does_not_promote_stale_background_focus(self):
        for mirror_name in helper.COMPOSITOR_APPLICATIONS:
            for active_level in ("application", "frame"):
                for mode in ("text", "tree"):
                    with self.subTest(mirror=mirror_name, active_level=active_level, mode=mode):
                        stale = FakeNode("entry", text="SYNTHETIC_BACKGROUND_PRIVATE",
                                         states=("FOCUSED",))
                        stale.get_text_iface = mock.Mock(wraps=stale.get_text_iface)
                        background = FakeNode("frame", name="Background", children=[stale])
                        mirror_frame = FakeNode(
                            "frame", states=("ACTIVE",) if active_level == "frame" else ())
                        mirror = FakeNode(
                            "application", name=mirror_name, children=[mirror_frame],
                            states=("ACTIVE",) if active_level == "application" else ())
                        desktop = FakeNode("desktop", children=[
                            mirror, FakeNode("application", name="Background app",
                                             children=[background])])
                        with self.assertRaisesRegex(RuntimeError, "Choose question window"):
                            if mode == "text":
                                helper.extract(desktop, FakeAtspi)
                            else:
                                helper.extract_tree(desktop, FakeAtspi, helper.parse_args([]))
                        stale.get_text_iface.assert_not_called()

    def test_active_mirror_preserves_independent_active_application(self):
        current = FakeNode("frame", text="Current application content")
        active_app = FakeNode("application", states=("ACTIVE",), children=[current])
        mirror = FakeNode("application", name="gnome-shell", states=("ACTIVE",))
        background = FakeNode("application", children=[
            FakeNode("frame", children=[FakeNode("entry", states=("FOCUSED",),
                                                 text="Background content")])])
        desktop = FakeNode("desktop", children=[mirror, background, active_app])
        self.assertIs(helper.select_foreground(desktop, FakeAtspi), current)
        self.assertEqual(helper.extract(desktop, FakeAtspi), "Current application content")

    def test_explicit_target_ignores_a_compositor_mirror(self):
        target = native_node("frame", "/window/selected", children=[
            FakeNode("paragraph", text="Explicitly selected question")])
        mirror = FakeNode("application", name="gnome-shell", children=[
            FakeNode("frame", states=("ACTIVE",))])
        desktop = FakeNode("desktop", children=[mirror,
                                                FakeNode("application", children=[target])])
        with mock.patch.dict(os.environ,
                             {"SOCKET_STREAM_ATSPI_TARGET": helper.window_identity(target)}):
            self.assertIs(helper.select_foreground(desktop, FakeAtspi), target)
            self.assertEqual(helper.extract(desktop, FakeAtspi), "Explicitly selected question")

    def test_explicit_target_does_not_match_a_compositor_mirror(self):
        mirror = native_node("frame", "/window/1", states=("ACTIVE",))
        app = FakeNode("application", name="gnome-shell", children=[mirror])
        with mock.patch.dict(os.environ,
                             {"SOCKET_STREAM_ATSPI_TARGET": helper.window_identity(mirror)}):
            with self.assertRaisesRegex(RuntimeError, "Selected question window is unavailable"):
                helper.select_foreground(FakeNode("desktop", children=[app]), FakeAtspi)

    def test_unreadable_active_window_blocks_stale_background_focus(self):
        unavailable = FakeNode("frame", name="Unreadable active window", states=("ACTIVE",))
        unavailable.get_role_name = mock.Mock(side_effect=RuntimeError("native role unavailable"))
        unavailable.get_name = mock.Mock(wraps=unavailable.get_name)
        stale = FakeNode("entry", text="SYNTHETIC_BACKGROUND_PRIVATE", states=("FOCUSED",))
        stale.get_text_iface = mock.Mock(wraps=stale.get_text_iface)
        desktop = FakeNode("desktop", children=[
            FakeNode("application", children=[unavailable]),
            FakeNode("application", children=[FakeNode("frame", children=[stale])])])
        with self.assertRaisesRegex(RuntimeError, "Choose question window"):
            helper.extract_tree(desktop, FakeAtspi, helper.parse_args([]))
        unavailable.get_name.assert_not_called()
        stale.get_text_iface.assert_not_called()

    def test_defunct_active_frame_and_application_are_ignored(self):
        gone = FakeNode("frame", states=("ACTIVE", "DEFUNCT"), text="stale")
        active = FakeNode("frame", states=("ACTIVE",), text="current")
        gone_app = FakeNode("application", states=("ACTIVE", "DEFUNCT"), children=[gone])
        desktop = FakeNode("desktop", children=[gone_app, FakeNode("application", children=[gone, active])])
        self.assertIs(helper.select_foreground(desktop, FakeAtspi), active)

    def test_panel_focused_refuses_instead_of_reading_stale_background(self):
        own = FakeNode("frame", name="SocketStream — Practice Answer", states=("ACTIVE",))
        stale = FakeNode("entry", text="SYNTHETIC_BACKGROUND_PRIVATE", states=("FOCUSED",))
        stale.get_text_iface = mock.Mock(wraps=stale.get_text_iface)
        background = FakeNode("frame", states=("ACTIVE",), children=[stale])
        desktop = FakeNode("desktop", children=[
            FakeNode("application", name="python3", children=[own]),
            FakeNode("application", children=[background])])
        with self.assertRaises(helper.OwnWindowError):
            helper.extract_tree(desktop, FakeAtspi, helper.parse_args([]))
        stale.get_text_iface.assert_not_called()

    def test_pinned_external_target_still_works_while_panel_is_focused(self):
        own = FakeNode("frame", name="SocketStream — Practice Answer", states=("ACTIVE",))
        target = native_node("frame", "/window/selected", children=[
            FakeNode("paragraph", text="Selected question")])
        desktop = FakeNode("desktop", children=[
            FakeNode("application", name="python3", children=[own]),
            FakeNode("application", children=[target])])
        with mock.patch.dict(os.environ,
                             {"SOCKET_STREAM_ATSPI_TARGET": helper.window_identity(target)}):
            self.assertIs(helper.select_foreground(desktop, FakeAtspi), target)
            self.assertEqual(helper.extract(desktop, FakeAtspi), "Selected question")

    def test_inactive_panel_does_not_block_the_active_question(self):
        own = FakeNode("frame", name="SocketStream — Practice Answer")
        target = FakeNode("frame", states=("ACTIVE",), children=[
            FakeNode("paragraph", text="Current question")])
        desktop = FakeNode("desktop", children=[
            FakeNode("application", name="python3", children=[own]),
            FakeNode("application", children=[target])])
        self.assertEqual(helper.extract(desktop, FakeAtspi), "Current question")


@unittest.skipUnless(MACOS_HELPER.is_file(), "macOS helper is not part of this package")
class MacOsHelperSourceTests(unittest.TestCase):
    def test_source_declares_the_same_flags_and_source_tag(self):
        source = MACOS_HELPER.read_text(encoding="utf-8")
        for flag in ("--mode", "--max-nodes", "--max-depth", "--max-chars"):
            self.assertIn(flag, source)
        self.assertIn('"source": "ax"', source)
        self.assertIn('"schema": 1', source)
        self.assertIn("AXProtectedContent", source)
        self.assertIn("roleIsProtected", source)

    def test_helper_exit_codes_remain_compatible(self):
        source = MACOS_HELPER.read_text(encoding="utf-8")
        for code in (0, 2, 3, 4):
            self.assertIn(f"return {code}", source)
        self.assertIn("exit(runMacOSAccessibility(CommandLine.arguments))", source)

    @unittest.skipUnless(shutil.which("swiftc"), "swiftc is not installed")
    def test_typechecks(self):
        result = subprocess.run(
            ["swiftc", "-typecheck", str(MACOS_HELPER)],
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
