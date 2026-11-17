"""Pure unit tests for the direct-Start and explicit-Capture changes.

No GTK, display or CLI is required: ``linux-gtk.py`` imports headless and the
start/capture descriptions are module-level pure functions. The controller
methods are checked by parsing the source so a reintroduced confirmation dialog
fails the suite.
"""
import ast
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "apps/socket_stream_desktop/ui"
GTK_SOURCE = (UI / "linux-gtk.py").read_text(encoding="utf-8")
WORKSPACE_SOURCE = (UI / "workspace_ui.py").read_text(encoding="utf-8")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GTK = _load("gtk_shell_direct_start", UI / "linux-gtk.py")


def _function_source(name):
    tree = ast.parse(GTK_SOURCE)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(GTK_SOURCE, node)
    raise AssertionError(f"function {name} not found")


class ConversationStartArgsTests(unittest.TestCase):
    def test_audio_pipeline_adds_conversation_only_when_requested(self):
        legacy = GTK.live_start_args(True, False, "mock")
        self.assertNotIn("--conversation", legacy)
        grouped = GTK.live_start_args(True, False, "mock", conversation=True)
        self.assertIn("--conversation", grouped)
        # Legacy defaults are otherwise unchanged.
        self.assertEqual(legacy[:7], ["audio-live", "--authorized", "--source", "system",
                                      "--stt", "moonshine", "--speaker-role"])

    def test_conversation_with_screen_keeps_one_audio_pipeline(self):
        combined = GTK.live_start_args(True, True, "mock", conversation=True)
        self.assertEqual(combined[0], "audio-live")
        self.assertIn("--conversation", combined)
        self.assertIn("--read-screen", combined)
        self.assertNotIn("observe-live", combined)

    def test_screen_only_pipeline_never_gets_conversation(self):
        screen = GTK.live_start_args(False, True, "mock")
        self.assertNotIn("--conversation", screen)
        with self.assertRaisesRegex(ValueError, "grouping needs audio"):
            GTK.live_start_args(False, True, "mock", conversation=True)

    def test_conversation_pause_is_validated_and_forwarded(self):
        args = GTK.live_start_args(True, False, "mock", conversation=True,
                                   conversation_pause_ms=5000)
        self.assertIn("--conversation-pause-ms", args)
        self.assertEqual(args[args.index("--conversation-pause-ms") + 1], "5000")
        for value in (499, 10001, "soon"):
            with self.assertRaisesRegex(ValueError, "Conversation pause"):
                GTK.live_start_args(True, False, "mock", conversation=True,
                                    conversation_pause_ms=value)

    def test_empty_selection_still_gated(self):
        with self.assertRaisesRegex(ValueError, "Select audio"):
            GTK.live_start_args(False, False, "mock", conversation=True)


class StartDescriptionTests(unittest.TestCase):
    def test_conversation_mode_is_described_honestly(self):
        text = GTK.start_description(True, False, "mock", conversation=True)
        self.assertIn("AI conversation grouping is on", text)
        self.assertIn("rolling transcripts", text)
        self.assertIn("bounded memory", text)
        self.assertIn("no raw audio is uploaded", text)
        self.assertNotIn("three completed turns", text)

    def test_legacy_mode_describes_bounded_turn_context(self):
        text = GTK.start_description(True, False, "mock", conversation=False)
        self.assertIn("three completed turns", text)
        self.assertNotIn("rolling transcripts", text)

    def test_screen_only_is_labelled_as_not_grouped(self):
        text = GTK.start_description(False, True, "mock")
        self.assertIn("not grouped into an AI conversation yet", text)
        self.assertIn("each screen question is answered on its own", text)

    def test_selected_window_stays_text_only(self):
        text = GTK.start_description(False, True, "mock", window_title="Practice fixture")
        self.assertIn("Practice fixture", text)
        self.assertIn("no screenshots or OCR", text)

    def test_foreground_ocr_scope_is_stated(self):
        off = GTK.start_description(False, True, "mock", force_ocr=False)
        self.assertIn("local OCR and screenshots are off", off)
        on = GTK.start_description(False, True, "mock", force_ocr=True)
        self.assertIn("may use local OCR when enabled", on)

    def test_fallback_and_scope_are_stated(self):
        text = GTK.start_description(True, True, "mock", fallback_profile="Cloud B")
        self.assertIn("Cloud B", text)
        self.assertIn("Only the currently selected sources are used", text)

    def test_empty_selection_raises(self):
        with self.assertRaisesRegex(ValueError, "Select audio"):
            GTK.start_description(False, False, "mock")


class ConversationHintTests(unittest.TestCase):
    def test_grouping_on_describes_rolling_transcripts(self):
        text = GTK.conversation_hint_text(True)
        self.assertIn("rolling transcripts", text)
        self.assertIn("bounded memory", text)
        self.assertIn("no raw audio upload", text)
        self.assertNotIn("three completed turns", text)

    def test_grouping_off_describes_bounded_turn_context(self):
        text = GTK.conversation_hint_text(False)
        self.assertIn("three completed turns", text)
        self.assertIn("no raw audio upload", text)
        self.assertNotIn("rolling transcripts", text)

    def test_screen_only_hint_says_not_grouped(self):
        text = GTK.conversation_hint_text(True, audio=False)
        self.assertIn("not grouped into a conversation yet", text)

    def test_update_start_button_refreshes_the_hint(self):
        source = _function_source("update_start_button")
        self.assertIn("conversation_hint_text", source)
        self.assertIn("conversation_hint", source)


class ManualCaptureArgsTests(unittest.TestCase):
    def test_foreground_ocr_off_forces_text_only(self):
        args = GTK.manual_capture_args("mock")
        self.assertEqual(args, ["ask", "--read-screen", "--authorized",
                                "--no-vision", "--no-ocr-images",
                                "--provider", "mock"])
        self.assertNotIn("--allow-ocr", args)
        self.assertNotIn("--portal", args)

    def test_ocr_fallback_only_when_configured(self):
        args = GTK.manual_capture_args("mock", force_ocr=True)
        self.assertIn("--allow-ocr", args)
        self.assertNotIn("--no-ocr-images", args)
        self.assertNotIn("--no-vision", args)

    def test_portal_only_when_configured(self):
        self.assertIn("--portal", GTK.manual_capture_args("mock", portal=True))

    def test_selected_window_is_text_only_and_ignores_fallbacks(self):
        args = GTK.manual_capture_args("mock", selected_window=True, force_ocr=True, portal=True)
        self.assertIn("--no-vision", args)
        self.assertIn("--no-ocr-images", args)
        self.assertNotIn("--allow-ocr", args)
        self.assertNotIn("--portal", args)

    def test_ocr_off_pins_pixels_off_even_with_config_region_ocr(self):
        # A saved config with ocr.enabled && a11y.ocr_images would otherwise
        # enable region OCR; --no-ocr-images overrides it and --no-vision stops
        # the screenshot attachment, so the "off" description stays true.
        for args in (GTK.manual_capture_args("mock"),
                     GTK.manual_capture_args("mock", portal=True),
                     GTK.manual_capture_args("mock", selected_window=True)):
            self.assertIn("--no-ocr-images", args)
            self.assertIn("--no-vision", args)
            self.assertNotIn("--allow-ocr", args)
            self.assertNotIn("--ocr-images", args)

    def test_description_describes_policy(self):
        self.assertIn("no screenshots or OCR",
                      GTK.manual_capture_description(True, "Practice fixture", False))
        self.assertIn("Local OCR and screenshots are off",
                      GTK.manual_capture_description(False, "", False))
        self.assertIn("may run if no text is readable",
                      GTK.manual_capture_description(False, "", True))


class LiveScreenOcrBoundaryTests(unittest.TestCase):
    """Screen pipelines must pin pixels off when the OCR checkbox is off."""

    def test_live_screen_with_ocr_off_pins_pixels_off(self):
        for args in (GTK.live_start_args(False, True, "mock"),
                     GTK.live_start_args(True, True, "mock")):
            self.assertIn("--no-ocr-images", args)
            self.assertIn("--no-vision", args)
            self.assertNotIn("--allow-ocr", args)

    def test_live_screen_with_ocr_on_permits_pixels(self):
        on = GTK.live_start_args(False, True, "mock", force_ocr=True)
        self.assertIn("--allow-ocr", on)
        self.assertNotIn("--no-ocr-images", on)
        self.assertNotIn("--no-vision", on)

    def test_audio_only_pipeline_is_unaffected_by_the_ocr_flags(self):
        args = GTK.live_start_args(True, False, "mock")
        self.assertNotIn("--no-ocr-images", args)
        self.assertNotIn("--no-vision", args)


class ControllerSourceTests(unittest.TestCase):
    def test_start_has_no_confirmation_dialog(self):
        source = _function_source("start")
        self.assertNotIn("self.confirmation(", source)
        self.assertNotIn("Start selected sources?", source)
        # The gates that must remain are still present.
        self.assertIn("start_if_consented", source)
        self.assertIn("check_sources", source)
        self.assertIn("start_description", source)
        self.assertIn("conversation", source)

    def test_manual_capture_has_no_confirmation_dialog(self):
        source = _function_source("manual_capture")
        self.assertNotIn("self.confirmation(", source)
        self.assertIn("manual_capture_args", source)
        self.assertIn("manual_capture_description", source)
        self.assertIn("read-screen", source)

    def test_start_gate_still_requires_a_selected_source(self):
        # live_start_args raises before any process is started.
        with self.assertRaises(ValueError):
            GTK.live_start_args(False, False, "mock")

    def test_workspace_exposes_public_conversation_checkbox(self):
        self.assertIn("app.conversation_check = Gtk.CheckButton", WORKSPACE_SOURCE)
        self.assertIn("AI conversation grouping", WORKSPACE_SOURCE)
        self.assertIn("app.conversation_check.set_active(True)", WORKSPACE_SOURCE)
        self.assertIn("app.conversation_check.connect(\"toggled\", app.update_start_button)",
                      WORKSPACE_SOURCE)

    def test_workspace_exposes_global_shortcut_status(self):
        self.assertIn("app.global_status", WORKSPACE_SOURCE)

    def test_use_model_gate_precedes_start(self):
        source = _function_source("start_from_panel")
        self.assertIn("Use model", source)
        self.assertIn("self.start()", source)


if __name__ == "__main__":
    unittest.main()
