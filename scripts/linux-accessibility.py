#!/usr/bin/env python3
"""One-shot AT-SPI extraction from the active/focused application.

Two output modes:

* ``--mode text`` (legacy) prints the same newline-joined text blob as before.
* ``--mode tree`` (default) prints one bounded JSON object, schema 1, as
  specified in ``docs/A11Y-TREE-SHORTCUTS.md`` section 1.2.

Requires python3-gi, gir1.2-atspi-2.0, and a user D-Bus session.
This helper does not capture pixels or request/bypass OS permissions.
"""
import argparse
import json
import os
import signal
import sys
import time

# Legacy text-mode bounds (kept byte-for-byte compatible).
MAX_NODES = 250
MAX_CHARS = 60_000
MAX_DEPTH = 8
MAX_CHILDREN = 80
PROTECTED_ROLES = ("password", "secure")

# Tree-mode defaults and classification.
DEFAULT_TREE_NODES = 800
DEFAULT_TREE_DEPTH = 20
DEFAULT_TREE_CHARS = 32_000
IMAGE_ROLE_TOKENS = ("image", "canvas", "graphic", "icon", "chart", "drawing", "figure")
STRUCTURAL_ROLES = ("panel", "filler", "separator", "scroll pane", "unknown")
COMPOSITOR_APPLICATIONS = frozenset(("gnome-shell", "gnome shell", "mutter-x11-frames"))

# Chromium exports its AT-SPI tree lazily: a native client must touch one of
# these accessors on the object before its children appear on the bus. Call
# them only on the already-verified selected window, for the side effect;
# their return values are discarded so no relation target or attribute value
# can widen the read scope. See ax_platform_node_auralinux.cc (Chrome 150).
AX_ACTIVATION_METHODS = ("get_relation_set", "get_attributes")
AX_ACTIVATION_ATTEMPTS = 3

# A browser's page text sits deep behind a very wide toolbar/tree, so the
# node budget is collected breadth-first. The pending queue is capped so a
# wide fanout cannot force unbounded child IPC before the budget is reached.
BFS_WORK_LIMIT = 4096

# Lazy Chromium exposes browser controls, then a web document, then its page
# text. Live evidence showed a document present at ~133 ms but a marker still
# missing until a further ~400 ms. Settle only cold reads; warm reads never
# sleep. Total settle stays inside the helper's four-second deadline.
HYDRATION_ATTEMPTS = 10
HYDRATION_DELAY = 0.055
HYDRATION_MIN_ATTEMPTS = 8
HYDRATION_SCAN_NODES = 160
HYDRATION_SCAN_DEPTH = 24
HYDRATION_TEXT_LIMIT = 512
HYDRATION_DOC_SCAN_NODES = 48
HYDRATION_DOC_DEPTH = 8
HYDRATION_MIN_TEXT_CHARS = 64
HYDRATION_MIN_TEXT_NODES = 1
# A cold/degraded Chromium tree can take ~10.6s for a useful 381-node read.
# Keep cancellation bounded, but leave time for content serialization rather
# than returning a toolbar-only partial result at the old four-second cutoff.
LINUX_READ_DEADLINE_SECONDS = 16.0
DOCUMENT_TEXT_ROLES = ("paragraph", "static", "text", "label", "heading",
                       "article", "caption", "list item", "blockquote",
                       "content", "description")

# Application identity comes only from the already-selected window's own
# AT-SPI application object. Window titles and other windows are never used.
CHROMIUM_APPLICATIONS = frozenset(("chrome", "google chrome", "chromium",
                                   "chromium-browser", "chrome browser"))


class OwnWindowError(RuntimeError):
    """The user is focused on SocketStream, not the practice application."""


class ReadDeadline(BaseException):
    """A process-wide deadline that per-node best-effort reads cannot swallow."""


def has_state(node, state, atspi):
    try:
        return bool(node.get_state_set().contains(getattr(atspi.StateType, state)))
    except Exception:
        return False


def children(node):
    try:
        count = max(0, min(int(node.get_child_count()), MAX_CHILDREN))
    except Exception:
        return
    for index in range(count):
        try:
            child = node.get_child_at_index(index)
        except Exception:
            continue
        if child is not None:
            yield child


def focused_descendant(node, atspi, depth=0, visited=None, max_depth=MAX_DEPTH, max_nodes=MAX_NODES):
    """Find the focused widget without reading any text from other widgets."""
    if visited is None:
        visited = {}
    if node is None or depth > max_depth or len(visited) >= max_nodes:
        return None
    if not remember_node(node, visited):
        return None
    role = safe_role(node, fallback=None)
    if role is None or has_state(node, "DEFUNCT", atspi) or role_is_protected(role, has_state(node, "PROTECTED", atspi)):
        return None
    if has_state(node, "FOCUSED", atspi):
        return node
    for child in children(node):
        result = focused_descendant(child, atspi, depth + 1, visited, max_depth, max_nodes)
        if result is not None:
            return result
    return None


# --- Pure classification helpers (unit tested without gi) -------------------


def role_is_image(role):
    """True for image, canvas, graphic, icon, chart or drawing roles."""
    role = (role or "").lower()
    return any(token in role for token in IMAGE_ROLE_TOKENS)


def role_is_protected(role, protected_state=False):
    """True for password/secure roles or an explicit PROTECTED state."""
    role = (role or "").lower()
    return bool(protected_state) or any(token in role for token in PROTECTED_ROLES)


def _number(source, name, index):
    value = getattr(source, name, None)
    if value is None:
        try:
            value = source[index]
        except (TypeError, IndexError, KeyError):
            return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def normalize_bounds(extents):
    """Normalise an extents object/tuple to ``[x, y, w, h]`` or ``None``."""
    if extents is None:
        return None
    x = _number(extents, "x", 0)
    y = _number(extents, "y", 1)
    width = _number(extents, "width", 2)
    height = _number(extents, "height", 3)
    if None in (x, y, width, height) or width <= 0 or height <= 0:
        return None
    # Native Wayland apps can expose an undefined global position using
    # G_MININT. Such coordinates must never become a screen OCR region.
    if abs(x) >= 2 ** 30 or abs(y) >= 2 ** 30:
        return None
    return [x, y, width, height]


# --- Node accessors ---------------------------------------------------------


def safe_role(node, fallback=""):
    try:
        return (node.get_role_name() or "").strip().lower() or fallback
    except Exception:
        return fallback


def safe_name(node, fallback=""):
    try:
        return str(node.get_name() or "").strip()
    except Exception:
        return fallback


def text_content(text_iface, count, atspi=None):
    # PyGObject may expose Accessible.get_text() (the interface getter) on the
    # same wrapper as Text.get_text(start, end). Dispatch the Text method
    # explicitly instead of accidentally calling the zero-argument getter.
    read = getattr(getattr(atspi, "Text", None), "get_text", None)
    return read(text_iface, 0, count) if callable(read) else text_iface.get_text(0, count)


def safe_text(node, atspi=None, limit=DEFAULT_TREE_CHARS, truncation=None):
    parts = []
    clipped = False
    try:
        text_iface = node.get_text_iface()
    except Exception:
        text_iface = None
        if truncation is not None:
            truncation["truncated"] = True
    if text_iface is not None:
        try:
            count_text = getattr(getattr(atspi, "Text", None), "get_character_count", None)
            available = max(0, int(count_text(text_iface) if callable(count_text)
                                   else text_iface.get_character_count()))
            count = max(0, min(available, limit))
            clipped = count < available
            if clipped and truncation is not None:
                truncation["truncated"] = True
            if count:
                parts.append(str(text_content(text_iface, count, atspi)))
        except Exception:
            if truncation is not None:
                truncation["truncated"] = True
    if clipped and parts:
        return parts[0]  # Preserve whitespace at a budget boundary/code prefix.
    return " ".join(part.strip() for part in parts if part and part.strip()).strip()


def safe_extents(node, atspi):
    try:
        component = node.get_component_iface() if hasattr(node, "get_component_iface") else node
        if component is None:
            return None
        read = getattr(getattr(atspi, "Component", None), "get_extents", None)
        return (read(component, atspi.CoordType.SCREEN) if callable(read)
                else component.get_extents(atspi.CoordType.SCREEN))
    except Exception:
        return None


def safe_pid(node):
    try:
        return int(node.get_process_id())
    except Exception:
        return None


def is_own_window(app, window, atspi=None):
    """Identify the capture GUI without reading any descendant content."""
    gui_pid = os.environ.get("SOCKET_STREAM_GUI_PID", "")
    # PID identity settles the question before any label read.
    if gui_pid.isdecimal() and safe_pid(app) == int(gui_pid):
        return True
    # App identity is enough to recognise the capture GUI even when its own
    # window is protected; no window title is read for that decision.
    app_name = safe_name(app).lower()
    if "socket_stream" in app_name or "socketstream" in app_name:
        return True
    # No window-label probe on a protected/defunct/unreadable window.
    if atspi is not None and (has_state(window, "PROTECTED", atspi)
                              or has_state(window, "DEFUNCT", atspi)):
        return False
    if safe_role(window, fallback=None) is None:
        return False
    return safe_name(window).lower().startswith(("socketstream", "socket_stream"))


def select_foreground(desktop, atspi):
    """Return the active/focused application, or ``None``.

    Raises :class:`OwnWindowError` when SocketStream itself is foreground.
    """
    # GNOME exposes frame mirrors for its decorations. They are not the
    # application's content tree and can share its ACTIVE state. Apply the
    # same exclusion as the explicit-window picker, on both XWayland and
    # native Wayland. Keep excluded mirrors as foreground evidence: when an
    # app's bridge is unavailable, its active mirror must not promote a
    # background application's stale FOCUSED widget to the capture target.
    # No X11 active-window query is needed.
    applications = []
    compositor_applications = []
    target = os.environ.get("SOCKET_STREAM_ATSPI_TARGET")
    pinned_bus = None
    if target is not None:
        try:
            identity = json.loads(target)
            pinned_bus = identity[0] if (isinstance(identity, list) and len(identity) == 2
                                         and isinstance(identity[0], str)
                                         and identity[0].startswith(":")) else None
        except (TypeError, ValueError, IndexError):
            pinned_bus = None
        if pinned_bus is None:
            raise RuntimeError("Selected question window is unavailable. Stop and choose the window again; no other window was read.")
    for app in children(desktop):
        # Bus identity is local proxy metadata. Avoid remote state/name/child
        # calls to unrelated applications when the caller pinned a window.
        bus = getattr(getattr(app, "app", None), "bus_name", None)
        if target is not None and bus and bus != pinned_bus:
            continue
        if has_state(app, "DEFUNCT", atspi):
            continue
        if safe_name(app).lower() in COMPOSITOR_APPLICATIONS:
            compositor_applications.append(app)
        else:
            applications.append(app)

    def focused(node):
        return focused_descendant(node, atspi, max_depth=DEFAULT_TREE_DEPTH, max_nodes=DEFAULT_TREE_NODES) is not None

    # AT-SPI commonly puts ACTIVE on the top-level frame, not its application.
    # Prefer that frame over stale FOCUSED widgets in background applications,
    # and read only that window, never all of an application's open windows.
    top_level = [(app, node, safe_role(node, fallback=None)) for app in applications for node in children(app)
                 if not has_state(node, "DEFUNCT", atspi)]
    frames = [(app, node) for app, node, role in top_level if role in ("frame", "window", "dialog")]
    active_frames = [(app, frame) for app, frame in frames if has_state(frame, "ACTIVE", atspi)]
    active_applications = [app for app in applications if has_state(app, "ACTIVE", atspi)]
    if target is None:
        # Dropping an active window because its role lookup failed would
        # again make a background widget's stale focus look authoritative.
        # Its unreadable metadata also prevents safely resolving ambiguity
        # against another ACTIVE window. Explicit pinned targets remain safe.
        unavailable_active_apps = [app for app, node, role in top_level
                                   if role is None and has_state(node, "ACTIVE", atspi)]
        # The GUI can be active while another application retains stale
        # ACTIVE/FOCUSED flags. Refuse before that focus can win a tie-break.
        # A user-pinned different window intentionally bypasses this guard.
        own_active = (any(is_own_window(app, frame, atspi) for app, frame in active_frames)
                      or any(is_own_window(app, app, atspi) for app in active_applications)
                      or any(is_own_window(app, frame, atspi) for app, frame in frames
                             if app in active_applications)
                      # Only application identity is safe to inspect when
                      # the child's role is unavailable. Preserve exit 4's
                      # no-OCR boundary without reading that child's name.
                      or any(is_own_window(app, app, atspi) for app in unavailable_active_apps))
        if own_active:
            raise OwnWindowError("SocketStream is foreground")
        if unavailable_active_apps:
            raise RuntimeError("Active window accessibility metadata is unavailable. "
                               "Stop and use Choose question window, then Start again; "
                               "no other window was read.")
    if target is not None:
        candidates = [(app, frame) for app, frame in frames if window_identity(frame) == target]
        if len(candidates) != 1:
            raise RuntimeError("Selected question window is unavailable. Stop and choose the window again; no other window was read.")
    elif active_frames:
        # ACTIVE is authoritative when exactly one application frame reports it.
        # Do not recursively walk its entire tree merely to rediscover focus;
        # that walk can issue hundreds of synchronous calls on a cold browser.
        # Focus arbitration remains for the ambiguous multi-frame case, where
        # stale ACTIVE flags must still not select an arbitrary window.
        candidates = (active_frames if len(active_frames) == 1 else
                      [(app, frame) for app, frame in active_frames if focused(frame)])
        if len(active_frames) > 1 and not candidates:
            candidates = active_frames
    else:
        eligible = active_applications
        if not eligible:
            if any(has_state(app, "ACTIVE", atspi) or any(
                not has_state(frame, "DEFUNCT", atspi)
                and safe_role(frame, fallback=None) in (None, "frame", "window", "dialog")
                and has_state(frame, "ACTIVE", atspi) for frame in children(app)
            ) for app in compositor_applications):
                raise RuntimeError("The active window has no readable application accessibility tree. "
                                   "Stop and use Choose question window, then Start again; "
                                   "no background window was read.")
            eligible = [app for app in applications if focused(app)]
        candidates = []
        for app in eligible:
            frames = [node for node in children(app) if safe_role(node) in ("frame", "window", "dialog")
                      and not has_state(node, "DEFUNCT", atspi)]
            focused_frames = [frame for frame in frames if focused(frame)]
            if len(focused_frames) == 1:
                candidates.append((app, focused_frames[0]))
            elif len(frames) == 1:
                candidates.append((app, frames[0]))
            elif frames:
                raise RuntimeError("Multiple application windows are available. Focus the intended question window and retry.")
            else:
                # Some toolkits expose a flat application tree with no window
                # nodes; there is no known multi-window subtree to traverse.
                candidates.append((app, app))
    if not candidates:
        return None
    if len(candidates) != 1:
        raise RuntimeError("Multiple accessible windows report focus/active state. Stop and use Choose question window, then Start again.")
    app, selected = candidates[0]

    # The GUI passes its own PID to the capture child; avoid recursively
    # interpreting the assistant's own output as a user question.
    if is_own_window(app, selected, atspi):
        raise OwnWindowError("SocketStream is foreground")
    return selected


def window_identity(frame):
    """Native AT-SPI identity, stable across GI wrappers and helper processes.

    ``Atspi.Object.app.bus_name`` and ``Atspi.Object.path`` identify the
    exported D-Bus object. A PID, title, traversal index or Python object ID
    is not a substitute: none identifies a particular accessibility object.
    """
    try:
        bus = getattr(getattr(frame, "app", None), "bus_name", None)
        path = getattr(frame, "path", None)
    except Exception:
        return None
    if (not isinstance(bus, str) or not bus.startswith(":") or len(bus) > 255
            or not isinstance(path, str) or not path.startswith("/") or len(path) > 2048):
        return None
    return json.dumps([bus, path], separators=(",", ":"))


def activate_accessibility_tree(node, attempts=AX_ACTIVATION_ATTEMPTS):
    """Wake a lazily built Chromium AT-SPI tree on the verified window.

    Chromium only publishes its accessibility children after a native client
    calls an accessor such as ``get_relation_set`` or ``get_attributes`` on
    the object. Those methods are invoked for their side effect only; their
    return values are discarded, so a relation target or attribute value can
    never expand the authorized read scope.

    A bounded retry re-checks the child count after each signal, because the
    first signal can arrive while the renderer bridge is still initializing.
    Returns the number of activation calls issued (zero when the native
    accessors are absent, e.g. on a duck-typed fixture).

    The caller must pass the window already verified by ``select_foreground``;
    this helper never discovers or reads another window.
    """
    methods = [method for method in (getattr(node, name, None)
                                     for name in AX_ACTIVATION_METHODS)
               if callable(method)]
    if not methods:
        return 0
    calls = 0
    for _attempt in range(max(1, attempts)):
        for method in methods:
            try:
                method()
                calls += 1
            except Exception:
                pass
            # Re-read on the same native wrapper: child count is fresh after
            # each signal, and an empty relation/attribute result is fine.
            try:
                if node.get_child_count() > 0:
                    return calls
            except Exception:
                return calls
    return calls


def activation_allowed(node, atspi, max_nodes):
    """Only a live, readable window with a budget may be woken."""
    if max_nodes <= 0:
        return False
    if (has_state(node, "PROTECTED", atspi)
            or has_state(node, "DEFUNCT", atspi)
            or safe_role(node, fallback=None) is None):
        return False
    return True


def selected_app_name(node):
    """AT-SPI app label of the already-selected window, or ``None``.

    The window title is never read for inference, and no other application is
    inspected.
    """
    try:
        app = node.get_application()
    except Exception:
        return None
    if app is None:
        return None
    return safe_name(app, fallback="").strip().lower() or None


def chromium_selected(node, name=None):
    if name is None:
        name = selected_app_name(node)
    if name is None:
        return False
    return name in CHROMIUM_APPLICATIONS or name.startswith(("chrome", "chromium"))


def document_text_volume(document, atspi):
    """Bounded text volume inside one web-document branch."""
    seen = set()
    queue = [(document, 0)]
    cursor = 0
    chars = 0
    text_nodes = 0
    while cursor < len(queue) and len(seen) < HYDRATION_DOC_SCAN_NODES:
        current, depth = queue[cursor]
        cursor += 1
        if current is None or depth > HYDRATION_DOC_DEPTH:
            continue
        identity = window_identity(current)
        key = ("atspi", identity) if identity is not None else ("python", id(current))
        if key in seen:
            continue
        seen.add(key)
        role = safe_role(current, fallback=None)
        if role is None or role_is_protected(role, has_state(current, "PROTECTED", atspi)):
            continue
        if any(token in role for token in DOCUMENT_TEXT_ROLES):
            value = safe_text(current, atspi, HYDRATION_TEXT_LIMIT).strip()
            if value:
                chars += len(value)
                text_nodes += 1
        for child in tree_children(current, {"truncated": False}):
            queue.append((child, depth + 1))
    return chars, text_nodes


def document_readiness(node, atspi, require_text=False):
    """Return ``none``, ``busy`` or ``ready`` for the web-document branch.

    For Chromium a short or empty document branch is not readiness: real
    renderer text must be present deeper than browser chrome. Other toolkits
    keep the original shallow presence rule.
    """
    state = {"truncated": False}
    seen = set()
    queue = [(node, 0)]
    cursor = 0
    found = False
    while cursor < len(queue) and len(seen) < HYDRATION_SCAN_NODES:
        current, depth = queue[cursor]
        cursor += 1
        if current is None or depth > HYDRATION_SCAN_DEPTH:
            continue
        identity = window_identity(current)
        key = ("atspi", identity) if identity is not None else ("python", id(current))
        if key in seen:
            continue
        seen.add(key)
        role = safe_role(current, fallback=None)
        if role is None:
            continue
        if (role_is_protected(role, has_state(current, "PROTECTED", atspi))
                or has_state(current, "DEFUNCT", atspi)):
            continue
        if "document" in role:
            found = True
            if not has_state(current, "BUSY", atspi):
                if require_text:
                    chars, text_nodes = document_text_volume(current, atspi)
                    if (chars >= HYDRATION_MIN_TEXT_CHARS
                            or text_nodes >= HYDRATION_MIN_TEXT_NODES):
                        return "ready"
                else:
                    try:
                        populated = current.get_child_count() > 0
                    except Exception:
                        populated = False
                    if populated or bool(safe_text(current, atspi, HYDRATION_TEXT_LIMIT).strip()):
                        return "ready"
        for child in tree_children(current, state):
            queue.append((child, depth + 1))
    return "busy" if found else "none"


def wait_for_renderer(node, atspi, attempts=HYDRATION_ATTEMPTS,
                      delay=HYDRATION_DELAY, minimum=HYDRATION_MIN_ATTEMPTS,
                      require_text=False, sleep=None):
    """Settle a cold selected browser before the real traversal.

    A document can appear before its page text is complete, so even an early
    ``ready`` look gets the bounded minimum settle. Warm reads never call this
    function; total delay stays inside the four-second helper deadline.
    """
    if sleep is None:
        sleep = time.sleep
    settled = False
    for attempt in range(max(1, attempts)):
        sleep(delay)
        if attempt + 1 >= max(1, minimum):
            if document_readiness(node, atspi, require_text=require_text) == "ready":
                settled = True
                break
    return settled


def hydrate_selected_window(node, atspi, max_nodes, sleep=None):
    """Wake the verified window; classify cold browser reads.

    Returns ``(cold, browser, settled)``. Browser identity comes only from the
    selected window's own AT-SPI application object, so a window with some
    native chrome children is still recognised as a cold renderer. Native
    trees keep their original depth-first budget selection.
    """
    if not activation_allowed(node, atspi, max_nodes):
        return (False, False, False)
    identity = selected_app_name(node)
    chromium = chromium_selected(node, identity)
    unknown = (identity is None and any(
        callable(getattr(node, name, None)) for name in AX_ACTIVATION_METHODS))
    try:
        root_children = node.get_child_count()
    except Exception:
        root_children = 0
    activate_accessibility_tree(node)
    readiness = document_readiness(node, atspi, require_text=chromium)
    if chromium:
        # Native chrome children do not prove the renderer is live.
        cold = readiness != "ready"
    elif unknown:
        cold = root_children == 0 or readiness == "none"
    else:
        cold = root_children == 0
    settled = (wait_for_renderer(node, atspi, require_text=chromium, sleep=sleep)
               if cold else False)
    browser = chromium or readiness != "none"
    return (cold, browser, settled)


def remember_node(node, visited):
    """Deduplicate native objects; retain fallback wrappers to prevent id reuse."""
    identity = window_identity(node)
    key = ("atspi", identity) if identity is not None else ("python", id(node))
    if key in visited:
        return False
    visited[key] = node
    return True


def list_windows(desktop, atspi):
    """List window labels/identities only; never traverse their text widgets."""
    result = []
    for app in children(desktop):
        app_name = safe_name(app)
        # GNOME exposes compositor decoration mirrors as frames in addition to
        # the application's real accessibility tree. They contain no app text.
        if app_name.lower() in COMPOSITOR_APPLICATIONS or has_state(app, "DEFUNCT", atspi):
            continue
        if "socketstream" in app_name.lower() or "socket_stream" in app_name.lower():
            continue
        for frame in children(app):
            identity = window_identity(frame)
            if safe_role(frame) not in ("frame", "window", "dialog") or identity is None:
                continue
            if has_state(frame, "PROTECTED", atspi) or has_state(frame, "DEFUNCT", atspi):
                continue
            if safe_pid(app) == os.getpid() or str(safe_pid(app)) == os.environ.get("SOCKET_STREAM_GUI_PID"):
                continue
            title = safe_name(frame)[:200]
            if title.lower().startswith(("socketstream", "socket_stream")):
                continue
            result.append({"id": identity, "title": title or "Untitled window", "application": app_name[:100]})
    return result


def mark_focused_ancestors(nodes):
    """Mark the deepest focused node and its ancestors as focused."""
    by_id = {node["id"]: node for node in nodes}

    def depth(node):
        result = 0
        parent = node["parent"]
        while parent is not None and parent in by_id:
            result += 1
            parent = by_id[parent]["parent"]
        return result

    focused_node = max(
        (node for node in nodes if node["focused"]),
        key=depth,
        default=None,
    )
    for node in nodes:
        node["focused"] = False
    if focused_node is None:
        return

    focused_node["focused"] = True
    parent = focused_node["parent"]
    while parent is not None:
        ancestor = by_id.get(parent)
        if ancestor is None:
            break
        ancestor["focused"] = True
        parent = ancestor["parent"]


def tree_children(node, state):
    """Yield bounded tree children and report when the child cap omits any."""
    try:
        count = max(0, int(node.get_child_count()))
    except Exception:
        state["truncated"] = True
        return
    if count > MAX_CHILDREN:
        state["truncated"] = True
    for index in range(min(count, MAX_CHILDREN)):
        try:
            child = node.get_child_at_index(index)
        except Exception:
            state["truncated"] = True
            continue
        if child is not None:
            yield child


def build_tree(selected, atspi, max_nodes, max_depth, max_chars, breadth_first=True):
    """Build the schema-1 tree payload for one application node.

    Browsers collect breadth-first so deep page text survives a wide toolbar;
    native/non-browser trees keep the original depth-first budget selection.
    Emission is always source pre-order over retained nodes, keeping parent
    pointers and the downstream "last focused node is the focus target"
    convention valid.
    """
    state = {"truncated": False, "chars": 0}
    visited = {}
    collected = []  # raw entries in discovery order

    def collect(node, parent_index, depth, sibling_order=0):
        if node is None:
            return None
        if depth > max_depth or len(collected) >= max_nodes:
            state["truncated"] = True
            return None
        if not remember_node(node, visited) or has_state(node, "DEFUNCT", atspi):
            return None
        role = safe_role(node, fallback=None)
        if role is None:
            # Native AT-SPI has no PROTECTED state flag: role is the gate.
            state["truncated"] = True
            return None
        protected = role_is_protected(role, has_state(node, "PROTECTED", atspi))
        name = "" if protected else safe_name(node, fallback=None)
        if name is None:
            # Do not turn a transient lookup failure into an authoritative
            # empty label; omit the subtree until a later read recovers.
            state["truncated"] = True
            return None
        index = len(collected)
        collected.append({
            "node": node,
            "parent_index": parent_index,
            "sibling_order": sibling_order,
            "role": role,
            "name": name,
            "protected": protected,
            "focused": has_state(node, "FOCUSED", atspi),
            # A protected node is an opaque leaf: no Component call.
            "bounds": None if protected else normalize_bounds(safe_extents(node, atspi)),
            "image": role_is_image(role),
            "stable_id": window_identity(node),
        })
        return (index, not protected)

    if breadth_first:
        queue = [(selected, None, 0, 0)]
        cursor = 0
        enqueued = 0
        while cursor < len(queue) and len(collected) < max_nodes:
            node, parent_index, depth, order = queue[cursor]
            cursor += 1
            outcome = collect(node, parent_index, depth, sibling_order=order)
            if outcome is None:
                continue
            index, expandable = outcome
            if not expandable:
                continue
            if len(collected) >= max_nodes:
                state["truncated"] = True
                break
            # Truly bounded work: a wide fanout cannot force more child IPC
            # than the cap, regardless of how many queue entries are pending.
            if enqueued + MAX_CHILDREN > BFS_WORK_LIMIT:
                state["truncated"] = True
                continue
            for sibling_order, child in enumerate(tree_children(node, state)):
                queue.append((child, index, depth + 1, sibling_order))
                enqueued += 1
        if cursor < len(queue):
            state["truncated"] = True
    else:
        def walk(node, parent_index, depth, order=0):
            outcome = collect(node, parent_index, depth, sibling_order=order)
            if outcome is None:
                return
            index, expandable = outcome
            if not expandable:
                return
            if len(collected) >= max_nodes:
                # Exactly at the cap: pending descendants make the tree partial.
                state["truncated"] = True
                return
            for sibling_order, child in enumerate(tree_children(node, state)):
                walk(child, index, depth + 1, sibling_order)

        walk(selected, None, 0)

    # Discovery order is already source sibling order; emit retained nodes in
    # that pre-order so parent pointers and the focused-node convention hold.
    children_by_parent = {}
    for index, entry in enumerate(collected):
        children_by_parent.setdefault(entry["parent_index"], []).append(index)

    ordered = []
    stack = list(reversed(children_by_parent.get(None, ())))
    while stack:
        index = stack.pop()
        ordered.append(index)
        stack.extend(reversed(children_by_parent.get(index, ())))

    final_id = {}
    nodes = []
    for index in ordered:
        entry = collected[index]
        name = entry["name"]
        text = ("" if entry["protected"] else
                safe_text(entry["node"], atspi, max(0, max_chars - state["chars"]), state))
        # The character budget covers labels and text in source pre-order,
        # with each node's name first.
        remaining = max(0, max_chars - state["chars"])
        if len(name) > remaining:
            name = name[:remaining]
            state["truncated"] = True
        state["chars"] += len(name)
        remaining = max(0, max_chars - state["chars"])
        if len(text) > remaining:
            text = text[:remaining]
            state["truncated"] = True
        state["chars"] += len(text)
        node_id = len(nodes) + 1
        final_id[index] = node_id
        nodes.append({
            "id": node_id,
            "stable_id": entry["stable_id"],
            "parent": final_id.get(entry["parent_index"]),
            "role": entry["role"],
            "name": name,
            "text": text,
            "focused": entry["focused"],
            "bounds": entry["bounds"],
            "image": entry["image"],
            "protected": entry["protected"],
        })

    mark_focused_ancestors(nodes)
    app_name = nodes[0]["name"] if nodes else ""
    return {
        "schema": 1,
        "source": "atspi",
        "app": app_name[:max_chars],
        "pid": safe_pid(selected),
        "window_id": window_identity(selected),
        "truncated": state["truncated"],
        "node_count": len(nodes),
        "nodes": nodes,
    }


def empty_tree():
    return {
        "schema": 1,
        "source": "atspi",
        "app": "",
        "pid": None,
        "window_id": None,
        "truncated": False,
        "node_count": 0,
        "nodes": [],
    }


def has_rendered_page_text(nodes):
    """True when emitted nodes carry text inside a web-document branch.

    A document role alone is not proof of hydration: Chromium can expose an
    empty document beside its toolbar before the renderer publishes content.
    """
    by_id = {node["id"]: node for node in nodes}
    for node in nodes:
        if not node["text"].strip():
            continue
        if "document" in node["role"]:
            return True
        parent = node["parent"]
        while parent is not None:
            ancestor = by_id.get(parent)
            if ancestor is None:
                break
            if "document" in ancestor["role"]:
                return True
            parent = ancestor["parent"]
    return False


def extract_tree(desktop, atspi, args):
    selected = select_foreground(desktop, atspi)
    if selected is None:
        return empty_tree()
    # Only the verified window is woken, and only a cold first read settles.
    # Signal values are ignored; no other window is read.
    cold, browser, settled = hydrate_selected_window(selected, atspi, args.max_nodes)
    tree = build_tree(selected, atspi, args.max_nodes, args.max_depth, args.max_chars,
                      breadth_first=browser)
    if cold and not settled and (browser or len(tree["nodes"]) <= 1):
        # An empty document branch beside browser chrome is not a complete
        # page. Require emitted text inside that branch before claiming
        # completeness; an unreadiness scan miss with real text stays complete.
        if not has_rendered_page_text(tree["nodes"]):
            tree["truncated"] = True
    return tree


def extract(desktop, atspi):
    """Return bounded visible accessible text for one foreground application."""
    selected = select_foreground(desktop, atspi)
    if selected is None:
        return ""
    # Legacy text mode keeps its ordering and bounds; only the scoped wake
    # and cold settle are shared with tree mode.
    hydrate_selected_window(selected, atspi, MAX_NODES)

    chunks = []
    emitted = set()
    visited = {}
    size = 0

    def emit(value):
        nonlocal size
        if value is None or size >= MAX_CHARS:
            return
        value = str(value).strip()
        if not value or value in emitted:
            return
        value = value[:MAX_CHARS - size]
        if value:
            emitted.add(value)
            chunks.append(value)
            size += len(value)

    def walk(node, depth=0):
        if node is None or depth > MAX_DEPTH or len(visited) >= MAX_NODES or size >= MAX_CHARS:
            return
        if not remember_node(node, visited) or has_state(node, "DEFUNCT", atspi):
            return
        role = safe_role(node, fallback=None)
        if role is None or role_is_protected(role, has_state(node, "PROTECTED", atspi)):
            return
        name = safe_name(node, fallback=None)
        if name is None:
            return
        try:
            if role in ("text", "entry", "paragraph", "label", "heading"):
                emit(name)
            text_iface = node.get_text_iface()
            if text_iface:
                count = max(0, min(text_iface.get_character_count(), MAX_CHARS - size))
                if count:
                    emit(text_content(text_iface, count, atspi))
        except Exception:
            pass
        for child in children(node):
            walk(child, depth + 1)

    walk(selected)
    return "\n".join(chunks)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Read the focused application through AT-SPI."
    )
    parser.add_argument("--mode", choices=("tree", "text", "windows"), default="tree")
    parser.add_argument("--max-nodes", type=int, default=DEFAULT_TREE_NODES)
    parser.add_argument("--max-depth", type=int, default=DEFAULT_TREE_DEPTH)
    parser.add_argument("--max-chars", type=int, default=DEFAULT_TREE_CHARS)
    args = parser.parse_args(argv)
    args.max_nodes = max(0, args.max_nodes)
    args.max_depth = max(0, args.max_depth)
    args.max_chars = max(0, args.max_chars)
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
    except (ImportError, ValueError) as exc:
        print(f"AT-SPI unavailable: {exc}. Use /usr/bin/python3 and install python3-gi, "
              "gir1.2-atspi-2.0 and at-spi2-core in the logged-in desktop session.", file=sys.stderr)
        return 2
    def deadline(_signum, _frame):
        raise ReadDeadline("Accessibility read timed out; focus the question window and retry")

    previous = signal.signal(signal.SIGALRM, deadline)
    signal.setitimer(signal.ITIMER_REAL, LINUX_READ_DEADLINE_SECONDS)
    try:
        if hasattr(Atspi, "set_timeout"):
            # Keep the native library's normal 800ms IPC tolerance, with a
            # bounded startup grace period for browser accessibility bridge
            # initialization; the process deadline still wins.
            Atspi.set_timeout(800, 1500)
        if hasattr(Atspi, "init"):
            status = Atspi.init()
            if status not in (0, 1):
                raise RuntimeError("Cannot connect to the AT-SPI accessibility bus. "
                                   "Run from the logged-in desktop user's D-Bus session, not sudo/SSH.")
        desktop = Atspi.get_desktop(0)
        if desktop is None:
            raise RuntimeError("The AT-SPI desktop is unavailable. Check at-spi2-core and the "
                               "logged-in desktop user's D-Bus session.")
        if args.mode == "windows":
            print(json.dumps(list_windows(desktop, Atspi), separators=(",", ":")))
        elif args.mode == "text":
            print(extract(desktop, Atspi))
        else:
            print(json.dumps(extract_tree(desktop, Atspi, args), separators=(",", ":")))
    except OwnWindowError:
        return 4
    except (Exception, ReadDeadline) as exc:
        print(f"AT-SPI read failed: {exc}", file=sys.stderr)
        return 3
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    return 0


if __name__ == "__main__":
    sys.exit(main())
