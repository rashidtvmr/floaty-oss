"""Bounded readback of the application's own X11/XWayland panel identity."""
import ast
import re
import shutil
import subprocess

from overlay_guard import panel_identity_matches
from source_preflight import _probe as bounded_probe


def read_panel_identity(xid, pid, *, run=bounded_probe, which=shutil.which):
    """Return matching/mismatching/unknown without reading any other window.

    The GTK caller supplies its own realized XID and current process ID. Missing
    native Wayland readback stays unknown; an applied app-ID hint is not proof.
    """
    if type(xid) is not int or not 0 < xid < 2**32:
        return None
    if type(pid) is not int or not 0 < pid < 2**31:
        return None
    tool = which("xprop")
    if not tool:
        return None
    try:
        result = run([tool, "-id", f"0x{xid:x}", "_NET_WM_PID", "WM_CLASS"], timeout=0.4)
        text = result.stdout
        if result.returncode != 0 or not isinstance(text, str) or len(text) > 4096:
            return None
        owners = re.findall(r"^_NET_WM_PID\(CARDINAL\) = ([0-9]+)\s*$", text, re.MULTILINE)
        classes = re.findall(r"^WM_CLASS\(STRING\) = (.+)$", text, re.MULTILINE)
        if len(owners) != 1 or int(owners[0]) != pid or len(classes) != 1:
            return None
        observed = ast.literal_eval("(" + classes[0] + ")")
        return panel_identity_matches(wm_class=observed)
    except (AttributeError, OSError, subprocess.SubprocessError, ValueError, TypeError, SyntaxError):
        return None
