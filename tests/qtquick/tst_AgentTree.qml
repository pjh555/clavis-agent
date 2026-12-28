import QtQuick
import QtQuick.Controls
import QtTest
import "../../aif/desktop/qml" as Agent

Item {
    width: 720
    height: 480

    Item {
        id: panel
        objectName: "panel"
        anchors.fill: parent
        Button {
            id: applyButton
            objectName: "apply"
            text: "Apply"
            property int clicks: 0
            onClicked: ++clicks
        }
        CheckBox {
            id: check
            objectName: "check"
            text: "Enable"
            y: 50
        }
        TextField {
            id: editor
            objectName: "editor"
            property bool agentExposeText: true
            property int edits: 0
            property string lastEdit: ""
            onTextEdited: { ++edits; lastEdit = text }
            y: 100
        }
        TextField {
            objectName: "secret"
            property bool agentExposeText: true
            echoMode: TextInput.Password
            text: "do-not-export"
            y: 150
        }
        TextArea {
            id: notes
            objectName: "notes"
            text: "private-draft"
            y: 200
            textFormat: TextEdit.PlainText
        }
        Slider {
            id: slider
            objectName: "slider"
            y: 250
            from: -1
            to: 10
        }
        Flickable {
            id: list
            x: 280
            width: 180
            height: 100
            objectName: "list"
            contentHeight: 400
            clip: true
            Button { objectName: "first"; text: "One" }
            Button { objectName: "last"; text: "Two"; y: 320 }
        }
        Loader {
            id: loader
            y: 310
            sourceComponent: Button { objectName: "delegate"; text: "Apply" }
        }
        Button { visible: false; objectName: "hidden" }
        Button { opacity: 0; objectName: "transparent" }
        Button { x: -500; objectName: "offscreen" }
        Button { enabled: false; y: 370; objectName: "disabled" }
        Item {
            property bool agentPrivate: true
            Button { objectName: "redacted" }
        }
        TextField {
            objectName: "sensitive"
            inputMethodHints: Qt.ImhSensitiveData
            text: "do-not-export"
            property bool agentExposeText: true
        }
        TextField {
            objectName: "masked"
            Accessible.passwordEdit: true
            text: "do-not-export"
            property bool agentExposeText: true
        }
        Repeater {
            id: labels
            model: 0
            delegate: Text {
                required property int index
                x: index % 36 * 18
                y: Math.floor(index / 36) * 14
                text: String(index)
            }
        }
    }

    Agent.AgentTree {
        id: bridge
        scene: panel
        targetName: "settings"
    }

    TestCase {
        name: "AgentTree"
        when: windowShown

        function send(req) {
            return JSON.parse(bridge.request(JSON.stringify(req)))
        }
        function capture(limit) {
            const result = send({version: 1, op: "capture", target: "settings", max_nodes: limit})
            verify(result.ok, result.error)
            return result
        }
        function node(snapshot, name) {
            return snapshot.nodes.find(n => n.object_name === name)
        }
        function perform(snapshot, name, action, value) {
            const n = node(snapshot, name)
            verify(!!n, name + " not found")
            return send({version: 1, op: "perform", target: "settings",
                         revision: snapshot.revision, node_id: n.id, action, value})
        }
        function init() {
            bridge.revoke()
            labels.model = 0
            editor.echoMode = TextInput.Normal
            panel.visible = true
            applyButton.clicks = 0
            applyButton.enabled = true
            check.checked = false
            editor.text = "hello"
            editor.edits = 0
            editor.readOnly = false
            notes.text = "private-draft"
            slider.value = 0
            list.contentY = 0
            wait(1)
        }
        function test_watchDoesNotInvalidateApproval() {
            verify(bridge.allowFor(30))
            const pending = capture(50)
            const small = send({version: 1, op: "watch", target: "settings", max_nodes: 2})
            verify(small.ok && small.truncated)
            const passive = send({version: 1, op: "watch", target: "settings"})
            verify(passive.ok)
            compare(node(small, "apply").id, node(passive, "apply").id)
            verify(!("value" in node(passive, "editor")))
            compare(perform(passive, "apply", "click").code, "stale_revision")
            verify(perform(pending, "apply", "click").ok)
            compare(applyButton.clicks, 1)
        }
        function test_capture() {
            const s = capture()
            verify(!s.writable && !s.truncated)
            compare(s.target, "settings")
            compare(s.version, 1)
            compare(s.revision, capture().revision)
            compare(s.nodes[0].parent, "")
            compare(node(s, "apply").parent, s.nodes[0].id)
            compare(node(s, "apply").name, "Apply")
            compare(node(s, "first").parent, node(s, "list").id)
            compare(node(s, "first").bounds.x, list.x)
            compare(node(s, "editor").value, "hello")
            compare(node(s, "disabled").actions, [])
            for (const name of ["last", "hidden", "transparent", "offscreen", "redacted", "secret", "masked", "sensitive"])
                verify(!node(s, name), name)
            verify(!JSON.stringify(s).includes("do-not-export"))
            verify(!JSON.stringify(s).includes("private-draft"))
            const cut = capture(2)
            compare(cut.nodes.length, 2)
            verify(cut.truncated)
        }
        function test_writeGate() {
            compare(perform(capture(), "apply", "click").code, "forbidden")
            verify(!bridge.allowFor(0))
            verify(!bridge.allowFor(3600))
            verify(bridge.allowFor(1))
            const s = capture()
            verify(s.writable)
            wait(1050)
            compare(perform(s, "apply", "click").code, "forbidden")
            compare(applyButton.clicks, 0)
            verify(bridge.allowFor(30))
            panel.visible = false
            compare(send({version: 1, target: "settings", op: "capture"}).code, "unavailable")
            panel.visible = true
            verify(!capture().writable)
        }
        function test_buttonAndReplay() {
            verify(bridge.allowFor(30))
            const s = capture()
            verify(perform(s, "apply", "click").ok)
            compare(applyButton.clicks, 1)
            compare(perform(s, "apply", "click").code, "stale_revision")
            verify(perform(capture(), "apply", "click").ok)
            compare(applyButton.clicks, 2)
            verify(perform(capture(), "check", "toggle").ok)
            verify(node(capture(), "check").checked)
        }
        function test_replacedAndDisabled() {
            verify(bridge.allowFor(30))
            const s = capture()
            loader.active = false
            loader.active = true
            compare(perform(s, "delegate", "click").code, "stale_revision")
            const latest = capture()
            verify(node(s, "delegate").id !== node(latest, "delegate").id)
            compare(node(s, "apply").id, node(latest, "apply").id)
            applyButton.enabled = false
            compare(perform(latest, "apply", "click").code, "stale_revision")
            compare(perform(capture(), "apply", "click").code, "unsupported_action")
            compare(applyButton.clicks, 0)
        }
        function test_editor() {
            verify(bridge.allowFor(30))
            verify(perform(capture(), "editor", "focus").ok)
            verify(node(capture(), "editor").focused)
            verify(perform(capture(), "editor", "set_text", "中文测试").ok)
            compare(editor.text, "中文测试")
            compare(editor.edits, 1)
            compare(editor.lastEdit, editor.text)
            compare(perform(capture(), "editor", "set_text", "one\ntwo").code, "invalid_request")
            compare(editor.text, "中文测试")
            verify(perform(capture(), "editor", "set_text", "").ok)
            compare(editor.text, "")
            compare(editor.lastEdit, "")
            compare(editor.edits, 2)
            editor.readOnly = true
            compare(perform(capture(), "editor", "set_text", "oops").code, "unsupported_action")
            verify(perform(capture(), "notes", "set_text", "one\ntwo").ok)
            compare(notes.text, "one\ntwo")
        }
        function test_sliderAndScroll() {
            verify(bridge.allowFor(30))
            compare(node(capture(), "slider").minimum, -1)
            compare(node(capture(), "slider").maximum, 10)
            compare(perform(capture(), "slider", "set_value", 11).code, "invalid_request")
            compare(slider.value, 0)
            verify(perform(capture(), "slider", "set_value", 2.5).ok)
            compare(slider.value, 2.5)
            verify(perform(capture(), "list", "scroll", 400).ok)
            compare(list.contentY, 300)
            verify(!!node(capture(), "last"))
            verify(!node(capture(), "first"))
            verify(perform(capture(), "list", "scroll", -400).ok)
            compare(list.contentY, 0)
        }
        function test_privacyChanges() {
            verify(bridge.allowFor(30))
            const s = capture()
            editor.echoMode = TextInput.Password
            compare(perform(s, "editor", "set_text", "mutated").code, "stale_revision")
            verify(!node(capture(), "editor"))
            compare(editor.text, "hello")
            bridge.revoke()
            compare(perform(s, "apply", "click").code, "forbidden")
        }
        function test_boundedTraversal() {
            labels.model = 1001
            const full = capture(1000)
            verify(full.truncated)
            compare(full.nodes.length, 1000)
            const limited = capture()
            compare(limited.nodes.length, 300)
            verify(limited.truncated)
            const samples = []
            for (let i = 0; i < 25; ++i) {
                const start = Date.now()
                const snapshot = capture()
                samples.push(Date.now() - start)
                compare(snapshot.revision, limited.revision)
            }
            samples.sort((a, b) => a - b)
            console.info("300-node captures (25 warm runs, ms): p50", samples[12], "p95", samples[23])
        }
        function test_invalidRequests() {
            compare(JSON.parse(bridge.request("{")).code, "invalid_request")
            compare(JSON.parse(bridge.request(" ".repeat(33000))).code, "invalid_request")
            compare(send({version: 2, op: "capture", target: "settings"}).code, "invalid_request")
            compare(send({version: 1, op: "allowFor", target: "settings"}).code, "invalid_request")
            compare(send({version: 1, op: "capture", target: "other"}).code, "target_not_found")
            for (const limit of [0, 1.5, 1001, "2"])
                compare(send({version: 1, op: "capture", target: "settings", max_nodes: limit}).code, "invalid_request")
            verify(bridge.allowFor(30))
            const s = capture()
            compare(perform(s, "apply", "eval").code, "unsupported_action")
            compare(send({version: 1, op: "perform", target: "settings",
                          revision: s.revision, node_id: "__proto__", action: "click"}).code, "node_not_found")
        }
    }
}
