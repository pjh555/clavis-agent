import QtQuick
import QtQuick.Controls
import "../../aif/desktop/qml" as Bridge

Window {
    id: host
    visible: true
    width: 400
    height: 320
    property int clicks: 0

    Item {
        id: panel
        anchors.fill: parent
        Column {
            Button { objectName: "apply"; text: "Apply"; onClicked: ++host.clicks }
            CheckBox { objectName: "darkMode"; text: "Dark mode" }
            Slider { objectName: "level"; from: 0; to: 100 }
            TextField { objectName: "search"; property bool agentExposeText: true }
            TextField { objectName: "private"; echoMode: TextInput.Password; text: "never-emit" }
        }
    }
    Bridge.AgentTree { id: bridge; scene: panel; targetName: "settings" }
    function request(payload: string): string { return bridge.request(payload) }
    function consent(): bool { return bridge.allowFor(60) }
    function revoke(): void { bridge.revoke() }
}
