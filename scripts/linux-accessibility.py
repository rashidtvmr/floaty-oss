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
BFS_QUEUE_LIMIT = 4096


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


def is_own_window(app, window):
    """Identify the capture GUI without reading any descendant content."""
    gui_pid = os.environ.get("SOCKET_STREAM_GUI_PID", "")
    app_name = safe_name(app).lower()
    return ((gui_pid.isdecimal() and safe_pid(app) == int(gui_pid))
            or "socket_stream" in app_name or "socketstream" in app_name
            or safe_name(window).lower().startswith(("socketstream", "socket_stream")))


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
    for app in children(desktop):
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
    target = os.environ.get("SOCKET_STREAM_ATSPI_TARGET")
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
        own_active = (any(is_own_window(app, frame) for app, frame in active_frames)
                      or any(is_own_window(app, app) for app in active_applications)
                      or any(is_own_window(app, frame) for app, frame in frames
                             if app in active_applications)
                      # Only application identity is safe to inspect when
                      # the child's role is unavailable. Preserve exit 4's
                      # no-OCR boundary without reading that child's name.
                      or any(is_own_window(app, app) for app in unavailable_active_apps))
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
        with_focus = [(app, frame) for app, frame in active_frames if focused(frame)]
        candidates = with_focus or active_frames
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
    if is_own_window(app, selected):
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


def build_tree(selected, atspi, max_nodes, max_depth, max_chars):
    """Build the schema-1 tree payload for one application node.

    Collection is breadth-first: a browser's page content sits deep behind a
    very wide toolbar/tree, so a depth-first budget is spent on chrome before
    the document is reached. Emission is restored to source pre-order over
    the retained nodes, so parent/sibling order and the downstream
    "last focused node is the focus target" convention stay valid.
    """
    state = {"truncated": False, "chars": 0}
    visited = {}
    roles = {}
    names = {}
    child_lists = {}
    collected = []  # raw entries in BFS discovery order
    queue = [(selected, None, 0)]
    cursor = 0

    def role_of(node):
        marker = id(node)
        if marker not in roles:
            roles[marker] = safe_role(node, fallback=None)
        return roles[marker]

    def name_of(node):
        # A failed label read is observed once and never "recovers" later in
        # the same snapshot; its descendants are not read.
        marker = id(node)
        if marker not in names:
            names[marker] = safe_name(node, fallback=None)
        return names[marker]

    def children_of(node):
        """Read a node's bounded children once; record truncation once."""
        marker = id(node)
        if marker in child_lists:
            return child_lists[marker]
        result = []
        try:
            count = max(0, int(node.get_child_count()))
        except Exception:
            state["truncated"] = True
            child_lists[marker] = result
            return result
        if count > MAX_CHILDREN:
            state["truncated"] = True
        for index in range(min(count, MAX_CHILDREN)):
            try:
                child = node.get_child_at_index(index)
            except Exception:
                state["truncated"] = True
                continue
            if child is not None:
                result.append(child)
        child_lists[marker] = result
        return result

    while cursor < len(queue) and len(collected) < max_nodes:
        node, parent_index, depth = queue[cursor]
        cursor += 1
        if node is None:
            continue
        if depth > max_depth:
            state["truncated"] = True
            continue
        if not remember_node(node, visited) or has_state(node, "DEFUNCT", atspi):
            continue
        role = role_of(node)
        if role is None:
            # Native AT-SPI has no PROTECTED state flag: the role is the
            # essential password gate. Never read a node of unknown role.
            state["truncated"] = True
            continue
        protected = role_is_protected(role, has_state(node, "PROTECTED", atspi))
        # A protected root is an opaque redacted leaf: no label, text,
        # extents or descendant read is issued.
        name = "" if protected else name_of(node)
        if name is None:
            # Do not turn a transient lookup failure into an authoritative
            # empty label; omit the subtree until a later read recovers.
            state["truncated"] = True
            continue
        index = len(collected)
        collected.append({
            "node": node,
            "parent_index": parent_index,
            "role": role,
            "name": name,
            "protected": protected,
            "focused": has_state(node, "FOCUSED", atspi),
            "bounds": normalize_bounds(safe_extents(node, atspi)),
            "image": role_is_image(role),
            "stable_id": window_identity(node),
        })
        if protected:
            continue
        if len(queue) + MAX_CHILDREN > BFS_QUEUE_LIMIT:
            # Stop expanding before a wide fanout forces more child IPC.
            state["truncated"] = True
            continue
        for child in children_of(node):
            queue.append((child, index, depth + 1))

    if cursor < len(queue):
        # The node budget stopped with work still pending: partial payload.
        state["truncated"] = True

    # BFS discovery keeps sibling order inside each parent. Walking retained
    # children in discovery order reconstructs the original source pre-order.
    children_by_parent = {}
    for index, entry in enumerate(collected):
        children_by_parent.setdefault(entry["parent_index"], []).append(index)

    ordered = []
    seen = set()

    def append_subtree(roots):
        stack = list(reversed(roots))
        while stack:
            index = stack.pop()
            if index in seen:
                continue
            seen.add(index)
            ordered.append(index)
            stack.extend(reversed(children_by_parent.get(index, ())))

    append_subtree(children_by_parent.get(None, ()))
    # Defensive: nodes whose parent was omitted still appear in discovery order.
    append_subtree([index for index in range(len(collected)) if index not in seen])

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


def extract_tree(desktop, atspi, args):
    selected = select_foreground(desktop, atspi)
    if selected is None:
        return empty_tree()
    # Only the verified window is woken. Its value is ignored; no other
    # window, relation target or attribute is read.
    activate_accessibility_tree(selected)
    return build_tree(selected, atspi, args.max_nodes, args.max_depth, args.max_chars)


def extract(desktop, atspi):
    """Return bounded visible accessible text for one foreground application."""
    selected = select_foreground(desktop, atspi)
    if selected is None:
        return ""
    # Legacy text mode keeps its ordering and bounds; only the lazy AX wake
    # is shared with tree mode so a selected browser exposes its children.
    activate_accessibility_tree(selected)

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
    signal.setitimer(signal.ITIMER_REAL, 4.0)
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
