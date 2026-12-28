import Quickshell
import QtQuick
import QtQuick.Controls
import "./agent" as Agent

ShellRoot {
    FloatingWindow {
        visible: true
        implicitWidth: 400
        implicitHeight: 300

        Agent.ClavisAgentBridge {
            id: bridge
            scene: settings
            targetName: "settings"
        }

        Column {
            anchors.centerIn: parent
            spacing: 16

            // Local approval must stay outside the exported subtree.
            Row {
                spacing: 8
                Button { text: "允许操作 30 秒"; onClicked: bridge.allowFor(30) }
                Button { text: "立即撤销"; onClicked: bridge.revoke() }
            }

            Column {
                id: settings
                objectName: "settings"
                spacing: 10
                CheckBox { objectName: "blur"; text: "毛玻璃效果" }
                Slider { objectName: "opacity"; from: 0; to: 1; value: 0.75 }
                TextField {
                    objectName: "title"
                    placeholderText: "示例标题"
                    property bool agentExposeText: true
                }
            }
        }
    }
}
