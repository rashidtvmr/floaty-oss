import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/socket_stream_desktop/ui"))
from source_preflight import check_sources, screen_backend, portal_expected, _probe

X11 = {"DISPLAY": ":0", "XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}
GNOME_WAYLAND = {"WAYLAND_DISPLAY": "wayland-0", "XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}
SWAY_WAYLAND = {"WAYLAND_DISPLAY": "wayland-1", "XDG_CURRENT_DESKTOP": "sway"}


class SourcePreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        worker = self.root / "target/native-helpers/moonshine/socket_stream_moonshine/socket_stream_moonshine"
        worker.parent.mkdir(parents=True)
        worker.write_text("fixture")
        worker.chmod(0o700)
        helper = self.root / "scripts/linux-portal-capture.py"
        helper.parent.mkdir(parents=True)
        helper.write_text("fixture")
        self.calls = []

    def probe(self, args, **kwargs):
        self.calls.append(args)
        self.assertLessEqual(kwargs["timeout"], 3)
        if args[:3] == ["pactl", "list", "short"]:
            output = "1 mic0 fixture\n2 sink0.monitor fixture\n"
        elif args[-1] == "get-default-sink":
            output = "sink0\n"
        elif args[-1] == "get-default-source":
            output = "mic0\n"
        else:
            output = ""
        return SimpleNamespace(returncode=0, stdout=output)

    def test_selected_audio_checks_devices_without_capture(self):
        errors, notes = check_sources(True, False, "system", "default", self.root,
                                      run=self.probe, which=lambda _: "/fixture", env=X11)
        self.assertEqual(errors, [])
        self.assertTrue(any("not a permission grant" in note for note in notes))
        self.assertTrue(all(args[0] == "pactl" for args in self.calls))

    def test_unselected_audio_dependencies_do_not_block_screen(self):
        errors, _ = check_sources(False, True, "microphone", "default", self.root,
                                  run=self.probe, which=lambda _: "/fixture", env=X11)
        self.assertEqual(errors, [])
        # AT-SPI import probe plus the accessibility bus probe; no capture.
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("getDesktop", " ".join(self.calls[0]))

    def test_missing_device_and_timeout_are_actionable_without_recording(self):
        errors, _ = check_sources(True, False, "microphone", "missing", self.root,
                                  run=self.probe, which=lambda _: "/fixture", env=X11)
        self.assertIn("Audio options", " ".join(errors))

        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired("fixture", 3)

        errors, _ = check_sources(True, False, "microphone", "default", self.root,
                                  run=timeout, which=lambda _: "/fixture", env=X11)
        self.assertIn("timed out", " ".join(errors))

    def test_no_sources_does_not_probe(self):
        errors, _ = check_sources(False, False, "microphone", "default", self.root,
                                  run=self.probe, which=lambda _: None, env=X11)
        self.assertTrue(errors)
        self.assertEqual(self.calls, [])

    def test_real_probe_bounds_output_and_time_without_sensor_access(self):
        with self.assertRaises(OSError):
            _probe([sys.executable, "-c", "print('x' * 100000)"], timeout=2)
        with self.assertRaises(subprocess.TimeoutExpired):
            _probe([sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.05)

    def test_gnome_wayland_without_grim_selects_portal(self):
        self.assertEqual(screen_backend(GNOME_WAYLAND, which=lambda _: None), "portal")
        # grim existing does not bypass GNOME's compositor-wide portal rule.
        self.assertEqual(screen_backend(GNOME_WAYLAND, which=lambda _: "/bin/grim"), "portal")
        self.assertTrue(portal_expected(GNOME_WAYLAND, which=lambda _: None))
        self.assertFalse(portal_expected(X11, which=lambda _: "/bin/import"))

    def test_sway_with_grim_keeps_direct_capture(self):
        self.assertEqual(screen_backend(SWAY_WAYLAND, which=lambda name: "/bin/grim"
                                        if name == "grim" else None), "grim")
        self.assertFalse(portal_expected(SWAY_WAYLAND, which=lambda _: "/bin/grim"))

    def test_portal_session_checks_pipewire_stack_and_scope_note(self):
        def which(name):
            return None if name == "grim" else f"/fixture/{name}"

        errors, notes = check_sources(False, True, "microphone", "default", self.root,
                                      run=self.probe, which=which, env=GNOME_WAYLAND)
        self.assertEqual(errors, [])
        self.assertTrue(any("only the window or monitor you pick" in note for note in notes))
        # Readiness only: no capture helper process was started.
        self.assertFalse(any("linux-portal-capture.py" in " ".join(args) for args in self.calls))

    def test_missing_portal_stack_is_reported_before_session_start(self):
        def missing_run(args, **kwargs):
            self.calls.append(args)
            return SimpleNamespace(returncode=1, stdout="")

        errors, _ = check_sources(False, True, "microphone", "default", self.root,
                                  run=missing_run, which=lambda name: None
                                  if name in ("gdbus", "gst-inspect-1.0") else "/fixture",
                                  env=GNOME_WAYLAND)
        joined = " ".join(errors)
        self.assertIn("gdbus", joined)
        self.assertIn("GStreamer", joined)
        self.assertIn("ScreenCast helper", joined)

    def test_missing_portal_helper_is_reported(self):
        (self.root / "scripts/linux-portal-capture.py").unlink()
        errors, _ = check_sources(False, True, "microphone", "default", self.root,
                                  run=self.probe, which=lambda name: None
                                  if name == "grim" else f"/fixture/{name}",
                                  env=GNOME_WAYLAND)
        self.assertIn("capture helper", " ".join(errors))

    def test_ocr_readiness_only_when_ocr_enabled(self):
        def which(name):
            return None if name == "tesseract" else f"/fixture/{name}"

        errors, _ = check_sources(False, True, "microphone", "default", self.root,
                                  run=self.probe, which=which, env=X11, ocr=False)
        self.assertEqual(errors, [])
        errors, _ = check_sources(False, True, "microphone", "default", self.root,
                                  run=self.probe, which=which, env=X11, ocr=True)
        self.assertIn("SOCKET_STREAM_TESSERACT", " ".join(errors))

    def test_explicit_tesseract_override_counts_as_ready(self):
        def which(name):
            if name == "/opt/private/bin/tesseract":
                return name
            if name in ("tesseract", "magick", "convert"):
                return None
            return f"/fixture/{name}"

        env = dict(X11, SOCKET_STREAM_TESSERACT="/opt/private/bin/tesseract")
        errors, notes = check_sources(False, True, "microphone", "default", self.root,
                                      run=self.probe, which=which, env=env, ocr=True)
        self.assertEqual(errors, [])
        self.assertTrue(any("ImageMagick" in note for note in notes))

    def test_no_screenshot_backend_is_an_error_not_a_silent_downgrade(self):
        errors, _ = check_sources(False, True, "microphone", "default", self.root,
                                  run=self.probe, which=lambda _: None,
                                  env={"XDG_CURRENT_DESKTOP": "unknown"})
        self.assertIn("No working screenshot backend", " ".join(errors))


if __name__ == "__main__":
    unittest.main()
