import Quickshell.Io

AgentTree {
    id: bridge

    // Keep approval/revocation local. Only request() is exported on IPC.
    readonly property IpcHandler ipc: IpcHandler {
        target: "clavisAgent"

        function request(payload: string): string {
            return bridge.request(payload)
        }
    }
}
