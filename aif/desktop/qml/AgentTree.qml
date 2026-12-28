// The host chooses a visual subtree. Neither QObject paths nor QML expressions
// are accepted from the client.
import QtQuick
import QtQuick.Templates as T

QtObject {
    id: tree

    required property Item scene
    required property string targetName
    property double _expires: 0
    property var _snapshot: null
    property int _serial: 0
    property int _nextNodeId: 0
    property var _ids: new Map()
    property var _watchIds: new Map()
    property int _watchSerial: 0

    onSceneChanged: revoke()
    onTargetNameChanged: revoke()

    readonly property Timer _deadline: Timer {
        onTriggered: tree.revoke()
    }
    readonly property Connections _visibility: Connections {
        target: tree.scene
        function onVisibleChanged() {
            if (!tree.scene.visible)
                tree.revoke()
        }
    }

    readonly property Connections _windowVisibility: Connections {
        target: tree.scene ? tree.scene.Window.window : null
        function onVisibleChanged() {
            if (!tree._shown())
                tree.revoke()
        }
    }

    // Local QML API only. Never place these methods inside the IpcHandler.
    function allowFor(seconds) {
        revoke()
        if (!Number.isInteger(seconds) || seconds < 1 || seconds > 120 || !_shown())
            return false
        _deadline.interval = seconds * 1000
        _expires = Date.now() + _deadline.interval
        _deadline.start()
        return true
    }

    function revoke() {
        if (_deadline)
            _deadline.stop()
        _expires = 0
        _snapshot = null
        _ids = new Map()
        _watchIds = new Map()
    }

    function _shown() {
        return scene && scene.visible && scene.opacity > 0 && scene.Window.window && scene.Window.window.visible
    }

    function _error(code, message) {
        return {version: 1, ok: false, code: code, error: message}
    }

    function _private(item) {
        return (item instanceof TextInput && item.echoMode !== TextInput.Normal)
                || ((item instanceof TextInput || item instanceof TextEdit)
                    && (item.inputMethodHints & (Qt.ImhHiddenText | Qt.ImhSensitiveData)) !== 0)
                || item.agentPrivate === true || item.Accessible.passwordEdit
    }

    function _role(item) {
        if (item instanceof T.AbstractButton)
            return item.checkable ? "checkbox" : "button"
        if (item instanceof TextInput || item instanceof TextEdit)
            return "textbox"
        if (item instanceof T.Slider)
            return "slider"
        if (item instanceof Flickable)
            return "scroll"
        if (item instanceof Text)
            return "label"
        return "group"
    }

    function _actions(item, role) {
        if (!item.enabled)
            return []
        switch (role) {
        case "button":
        case "checkbox":
            const actions = ["focus"]
            if (typeof item.click === "function") {
                actions.push("click")
                if (item.checkable)
                    actions.push("toggle")
            }
            return actions
        case "textbox":
            const editable = item instanceof TextInput
                ? !item.validator && !item.inputMask
                : item.textFormat === TextEdit.PlainText
            return !item.readOnly && editable ? ["focus", "set_text"] : ["focus"]
        case "slider":
            return ["focus", "set_value"]
        case "scroll":
            return item.interactive && item.contentHeight > item.height ? ["scroll"] : []
        }
        return []
    }

    function _row(item, role, id, parent, bounds) {
        let name = role === "textbox" ? "" : item.Accessible.name
        if (!name && (role === "button" || role === "checkbox" || role === "label"))
            name = item.text
        const node = {
            id: id, parent: parent, role: role,
            object_name: item.objectName.slice(0, 128),
            name: (name || item.objectName).slice(0, 256),
            bounds: bounds, enabled: item.enabled, focused: item.activeFocus,
            actions: _actions(item, role)
        }
        if (role === "textbox" && item.agentExposeText === true)
            node.value = item.text.slice(0, 4096)
        else if (role === "checkbox")
            node.checked = item.checked
        else if (role === "slider") {
            node.value = item.value
            node.minimum = Math.min(item.from, item.to)
            node.maximum = Math.max(item.from, item.to)
        } else if (role === "scroll")
            node.value = item.contentY
        return node
    }

    function _intersection(a, b) {
        const x = Math.max(a.x, b.x)
        const y = Math.max(a.y, b.y)
        const width = Math.min(a.x + a.width, b.x + b.width) - x
        const height = Math.min(a.y + a.height, b.y + b.height) - y
        return width > 0 && height > 0 ? {x, y, width, height} : null
    }

    // refs stay local. Comparing the QQuickItems as well as their rendered
    // metadata catches replaced delegates at an otherwise identical index.
    function _scan(limit, watching) {
        // Passive scans never change action IDs or replace the pending snapshot.
        const previousIds = watching ? _watchIds : _ids
        const result = {limit, refs: [], nodes: [], truncated: false}
        // Keep IDs for surviving controls across readback, regardless of row order.
        // Rebuild the map every scan so discarded delegates cannot accumulate.
        const ids = new Map()
        let remaining = 4096
        function visit(item, parent, clip, depth) {
            if (--remaining < 0 || depth > 64) {
                result.truncated = true
                return
            }
            if (!item.visible || item.opacity <= 0 || _private(item))
                return
            const rect = item.mapToItem(tree.scene, 0, 0, item.width, item.height)
            const bounds = _intersection(clip, rect)
            if (!bounds && (item.clip || item === tree.scene))
                return
            const role = _role(item)
            if (bounds && (role !== "group" || item.objectName || item === tree.scene)) {
                if (result.nodes.length >= limit) {
                    result.truncated = true
                    return
                }
                const id = previousIds.get(item) || (watching ? "w" : "n") + (++tree._nextNodeId)
                ids.set(item, id)
                const row = _row(item, role, id, parent, bounds)
                if (watching && role === "textbox")
                    delete row.value
                result.nodes.push(row)
                result.refs.push(item)
                parent = id
            }
            // Control internals are implementation details. In particular,
            // TextField decorations and password glyphs must never be walked.
            if (role !== "group" && role !== "scroll")
                return
            const nextClip = item.clip || role === "scroll" ? bounds : clip
            if (!nextClip)
                return
            const children = role === "scroll" ? item.contentItem.children : item.children
            for (let i = 0; i < children.length && !result.truncated; ++i)
                visit(children[i], parent, nextClip, depth + 1)
        }
        const win = tree.scene.Window.window
        let clip = win.contentItem.mapToItem(tree.scene, 0, 0, win.width, win.height)
        for (let p = tree.scene.parent; p; p = p.parent) {
            if (p.opacity <= 0 || _private(p))
                return result
            if (p.clip)
                clip = _intersection(clip, p.mapToItem(tree.scene, 0, 0, p.width, p.height))
            if (!clip)
                return result
        }
        visit(tree.scene, "", clip, 0)
        if (watching) {
            tree._watchIds = ids
        } else {
            tree._ids = ids
            result.signature = JSON.stringify(result.nodes)
        }
        return result
    }

    function _same(a, b) {
        return a && a.truncated === b.truncated && a.refs.length === b.refs.length
                && a.refs.every((ref, i) => ref === b.refs[i])
                && a.signature === b.signature
    }

    function _watch(limit) {
        const current = _scan(limit, true)
        return {version: 1, ok: true, target: targetName, revision: "watch-" + (++_watchSerial),
                nodes: current.nodes, truncated: current.truncated, writable: _expires > Date.now()}
    }

    function _capture(limit) {
        const current = _scan(limit)
        current.revision = _same(_snapshot, current) ? _snapshot.revision
                                                    : Date.now() + "-" + (++_serial)
        _snapshot = current
        const remaining = Math.max(0, _expires - Date.now())
        return {version: 1, ok: true, target: targetName, revision: current.revision,
                nodes: current.nodes, truncated: current.truncated, writable: remaining > 0,
                expires_in_ms: remaining}
    }

    function _perform(req) {
        if (_expires <= Date.now())
            return _error("forbidden", "Writes require temporary local approval")
        const previous = _snapshot
        if (!previous || req.revision !== previous.revision
            || (req.max_nodes !== undefined && req.max_nodes !== previous.limit)
            || !_same(previous, _scan(previous.limit)))
            return _error("stale_revision", "Capture a fresh tree before acting")
        const index = previous.nodes.findIndex(node => node.id === req.node_id)
        if (index < 0)
            return _error("node_not_found", "Unknown node")
        if (!previous.nodes[index].actions.includes(req.action))
            return _error("unsupported_action", "Node or action unavailable")
        const item = previous.refs[index]
        if (_expires <= Date.now() || !item || !item.visible || !item.enabled || _private(item))
            return _error("forbidden", "Node unavailable or approval expired")
        const value = req.value
        _snapshot = null
        if (["click", "toggle", "focus"].includes(req.action) && value !== null && value !== undefined)
            return _error("invalid_request", "This action takes no value")
        switch (req.action) {
        case "click":
        case "toggle":
            item.click()
            break
        case "focus":
            item.forceActiveFocus(Qt.OtherFocusReason)
            break
        case "set_text":
            if (typeof value !== "string" || value.length > 4096 || value.includes("\0")
                || (item instanceof TextInput && (value.length > item.maximumLength || /[\r\n]/.test(value))))
                return _error("invalid_request", "Invalid text")
            if (value.length === 0) {
                item.remove(0, item.length)
            } else {
                item.clear()
                item.insert(0, value)
            }
            break
        case "set_value":
            if (!Number.isFinite(value) || value < Math.min(item.from, item.to)
                || value > Math.max(item.from, item.to))
                return _error("invalid_request", "Slider value outside range")
            item.value = value
            item.moved()
            break
        case "scroll":
            if (!Number.isFinite(value))
                return _error("invalid_request", "Expected a numeric vertical offset")
            item.cancelFlick()
            item.contentY = Math.max(item.originY,
                Math.min(item.contentY + value, item.originY + item.contentHeight - item.height))
            break
        default:
            return _error("unsupported_action", "Unsupported action")
        }
        return {version: 1, ok: true, target: targetName, node_id: req.node_id, action: req.action}
    }

    function request(payload: string): string {
        let req
        try {
            req = payload.length <= 32768 ? JSON.parse(payload) : null
        } catch (e) {
            return JSON.stringify(_error("invalid_request", "Malformed JSON"))
        }
        try {
            if (!req || req.version !== 1 || !["capture", "perform", "watch"].includes(req.op)
                || (req.max_nodes !== undefined
                    && (!Number.isInteger(req.max_nodes) || req.max_nodes < 1 || req.max_nodes > 1000)))
                return JSON.stringify(_error("invalid_request", "Invalid request or version"))
            if (req.target !== targetName)
                return JSON.stringify(_error("target_not_found", "Unknown target"))
            if (!_shown())
                return JSON.stringify(_error("unavailable", "Scene not visible"))
            if (req.op === "watch")
                return JSON.stringify(_watch(req.max_nodes === undefined ? 300 : req.max_nodes))
            return JSON.stringify(req.op === "capture"
                ? _capture(req.max_nodes === undefined ? 300 : req.max_nodes) : _perform(req))
        } catch (e) {
            if (!req || req.op !== "watch")
                _snapshot = null
            return JSON.stringify(_error("action_failed", "Cannot access the requested control"))
        }
    }
}
