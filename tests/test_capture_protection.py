"""Fresh protection evidence, recovery choices, and optional sharing fallback."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

UI = Path(__file__).resolve().parents[1] / "apps/socket_stream_desktop/ui"
if str(UI) not in sys.path:
    sys.path.insert(0, str(UI))

import capture_rules as rules
import overlay_guard as guard


class CaptureProtectionTests(unittest.TestCase):
    def status(self, **changes):
        fields = dict(backend="gnome", supported=True, configured=True,
                      verified=False, detail="fixture", deployed=True,
                      runtime_active=True, runtime_state="active",
                      packages_compatible=True, config_validated=True,
                      startup_guard="ready")
        fields.update(changes)
        return rules.RuleStatus(**fields)

    def test_current_renderer_requires_observed_matching_identity(self):
        for identity, state in ((None, "identity_unknown"), (False, "identity_mismatch"),
                                (True, "active")):
            with self.subTest(identity=identity):
                protection = guard.capture_protection(self.status(), identity_matches=identity)
                self.assertEqual(protection.state, state)
                self.assertIs(protection.mechanism_active, identity is True)
                self.assertFalse(protection.verified)

    def test_identity_uses_class_not_instance_and_requires_valid_observations(self):
        self.assertTrue(guard.panel_identity_matches(wm_class=("different", "socket_stream_overlay")))
        self.assertFalse(guard.panel_identity_matches(wm_class=("socket_stream_overlay", "Other")))
        self.assertTrue(guard.panel_identity_matches(wayland_app_id="socket_stream_overlay"))
        self.assertFalse(guard.panel_identity_matches(wayland_app_id="Other"))
        observations = (
            {}, {"wm_class": "socket_stream_overlay"}, {"wm_class": ()},
            {"wm_class": ("instance", b"socket_stream_overlay")},
            {"wayland_app_id": True}, {"wayland_app_id": b"socket_stream_overlay"},
            {"wm_class": ("instance", "socket_stream_overlay"), "wayland_app_id": "Other"},
        )
        for observed in observations:
            with self.subTest(observed=observed):
                self.assertIsNone(guard.panel_identity_matches(**observed))

    def test_stale_and_pending_observations_cannot_retain_protection(self):
        for options, state in (({"stale": True}, "stale"), ({"checking": True}, "checking")):
            protection = guard.capture_protection(self.status(verified=True), identity_matches=True, **options)
            self.assertEqual(protection.state, state)
            self.assertFalse(protection.mechanism_active)
            self.assertFalse(protection.verified)
        self.assertEqual(guard.capture_protection(None).state, "checking")

    def test_recovery_distinguishes_runtime_package_guard_and_login_failures(self):
        cases = (
            ({"packages_compatible": False, "supported": False}, "package_mismatch", "rebuild-runtime"),
            ({"runtime_active": False, "restart_required": True}, "login_required", "login"),
            ({"runtime_active": False, "fallback_latched": True, "startup_guard": "blocked"}, "rearm_required", "setup"),
            ({"runtime_active": False, "fallback_latched": True, "startup_guard": "pending", "can_install": False}, "guard_pending", "check"),
            ({"runtime_active": False, "configured": False}, "setup_required", "setup"),
            ({"runtime_active": False, "supported": False, "deployed": False, "runtime_state": "unknown"}, "runtime_missing", "install-runtime"),
            ({"runtime_active": False, "supported": False, "runtime_state": "unsupported"}, "unavailable", "share-window"),
        )
        for changed, state, action in cases:
            with self.subTest(state=state):
                protection = guard.capture_protection(self.status(**changed), identity_matches=True)
                self.assertEqual((protection.state, protection.recovery_action), (state, action))
                self.assertFalse(protection.mechanism_active)

    def test_failed_probe_does_not_claim_runtime_absence(self):
        failed = rules.RuleStatus("gnome", False, False, False, "unavailable probe")
        self.assertEqual(guard.capture_protection(failed).state, "unknown")

    def test_configured_activation_alone_does_not_prove_current_protection(self):
        protection = guard.capture_protection(self.status(runtime_active=False), identity_matches=True)
        self.assertEqual(protection.state, "unknown")
        self.assertFalse(protection.mechanism_active)

    def test_non_gnome_rule_recovery_ignores_old_verification(self):
        for supported, configured, state, action in (
                (True, False, "setup_required", "setup"),
                (True, True, "unknown", "check"),
                (False, True, "unavailable", "share-window")):
            with self.subTest(state=state):
                protection = guard.capture_protection({
                    "backend": "kde", "supported": supported, "configured": configured,
                    "config_validated": False, "verified": True,
                }, identity_matches=True)
                payload = json.loads(json.dumps(protection.as_dict()))
                self.assertEqual((payload["state"], payload["recovery_action"]), (state, action))
                self.assertFalse(payload["mechanism_active"])
                self.assertFalse(payload["verified"])

    def test_configured_rule_and_explicit_share_verification_remain_separate(self):
        for verified in (False, True):
            protection = guard.capture_protection(self.status(backend="niri", verified=verified), identity_matches=True)
            self.assertEqual(protection.state, "rule_configured")
            self.assertTrue(protection.mechanism_active)
            self.assertIs(protection.verified, verified)


class OptionalSharingFallbackTests(unittest.TestCase):
    def test_default_preserves_visibility_and_explicit_hide_always_wins(self):
        for active in (True, False, None):
            for checked in (True, False):
                self.assertFalse(guard.should_hide(None, active, False, share_checked=checked))
                self.assertTrue(guard.should_hide(None, active, True, protection_active=True,
                                                 hide_when_unprotected=True, share_checked=checked))

    def test_opted_in_fallback_requires_checked_idle_or_current_protection_to_release(self):
        for active, checked, hidden in ((True, True, True), (None, False, True),
                                       (False, False, True), (False, True, False)):
            self.assertIs(guard.should_hide(None, active, False,
                hide_when_unprotected=True, share_checked=checked), hidden)
        self.assertFalse(guard.should_hide(None, None, False, hide_when_unprotected=True,
                                         protection_active=True, share_checked=False))

    def test_probe_failure_after_a_share_keeps_the_fallback_hidden(self):
        observations = iter((True, None, False))
        watcher = guard.ScreenShareWatcher(probe=lambda: next(observations))
        self.assertEqual(watcher.status()["state"], "unknown")
        hidden, states = [], []
        for _ in range(3):
            active = watcher.poll()
            status = watcher.status()
            hidden.append(guard.should_hide(None, active, False, hide_when_unprotected=True,
                                            share_checked=status["checked"]))
            states.append(status["state"])
        self.assertEqual(hidden, [True, True, False])
        self.assertEqual(states, ["active", "unknown", "idle"])


class PipeWireSharingTests(unittest.TestCase):
    def node(self, media_class, **properties):
        return {"info": {"props": {"media.class": media_class, **properties}}}

    def test_screen_sources_and_both_video_directions_are_recognized(self):
        for kind in ("Video/Source", "Stream/Input/Video", "Stream/Output/Video"):
            self.assertTrue(guard._pipewire_share_state([self.node(kind, **{"media.role": "Screen"})]))
        self.assertTrue(guard._pipewire_share_state([
            self.node("Video/Source", **{"media.name": "Screen Cast"})]))

    def test_camera_capture_is_not_a_screen_share_and_ambiguous_video_is_unknown(self):
        self.assertFalse(guard._pipewire_share_state([
            self.node("Video/Source", **{"media.role": "Camera", "media.name": "Camera Capture"})]))
        self.assertFalse(guard._pipewire_share_state([self.node("Audio/Source")]))
        self.assertFalse(guard._pipewire_share_state([]))
        for value in ({}, ["malformed"], [self.node("Video/Source")]):
            self.assertIsNone(guard._pipewire_share_state(value))
        self.assertTrue(guard._pipewire_share_state([
            self.node("Video/Source"), self.node("Video/Source", **{"media.role": "Screen"})]))

    def test_unavailable_invalid_or_timed_out_probes_are_unknown(self):
        private = "generated private detail"
        cases = (
            (None, subprocess.CompletedProcess([], 0, "[]", "")),
            ("/fixture/pw-dump", subprocess.CompletedProcess([], 1, "[]", private)),
            ("/fixture/pw-dump", subprocess.CompletedProcess([], 0, "{bad", "")),
            ("/fixture/pw-dump", subprocess.CompletedProcess([], 0, None, "")),
            ("/fixture/pw-dump", OSError(private)),
            ("/fixture/pw-dump", subprocess.TimeoutExpired(private, 0.4)),
        )
        for tool, result in cases:
            with self.subTest(tool=tool, result=type(result).__name__):
                outcome = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
                with patch.dict(guard.os.environ, {}, clear=True), \
                        patch.object(guard.shutil, "which", return_value=tool), \
                        patch.object(guard.subprocess, "run", **outcome) as run:
                    watcher = guard.ScreenShareWatcher()
                    self.assertIsNone(watcher.poll())
                    self.assertFalse(watcher.status()["checked"])
                    self.assertEqual(watcher.status()["state"], "unknown")
                    self.assertNotIn(private, watcher.status()["detail"])
                    if tool is None:
                        run.assert_not_called()

    def test_valid_probe_metadata_is_bounded_in_time_and_can_report_idle(self):
        for value, active in (([], False), ([self.node("Video/Source", **{"media.role": "Screen"})], True)):
            with patch.dict(guard.os.environ, {}, clear=True), \
                    patch.object(guard.shutil, "which", return_value="/fixture/pw-dump"), \
                    patch.object(guard.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(value), "")) as run:
                watcher = guard.ScreenShareWatcher()
                self.assertIs(watcher.poll(), active)
                self.assertTrue(watcher.status()["checked"])
                self.assertEqual(run.call_args.kwargs["timeout"], 0.4)


if __name__ == "__main__":
    unittest.main()
