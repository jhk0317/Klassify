import { contextBridge, ipcRenderer, type IpcRendererEvent } from "electron";

// The renderer's only door to the app. Keys go in through setSecret/connectEndpoint and never come back out.
contextBridge.exposeInMainWorld("klass", {
  api: (method: string, path: string, body?: unknown) => ipcRenderer.invoke("engine:request", method, path, body),
  connectEndpoint: (input: unknown) => ipcRenderer.invoke("endpoints:connect", input),
  lambdaStart: (input: unknown) => ipcRenderer.invoke("lambda:start", input),
  setSecret: (name: string, value: string | null) => ipcRenderer.invoke("secrets:set", name, value),
  secretStatus: () => ipcRenderer.invoke("secrets:status"),
  dataDir: () => ipcRenderer.invoke("app:dataDir"),
  openDataDir: () => ipcRenderer.invoke("app:openDataDir"),
  openDockerGuide: () => ipcRenderer.invoke("app:openDockerGuide"),
  getEngineState: () => ipcRenderer.invoke("engine:getState"),
  onEngineState: (cb: (state: unknown) => void) => {
    const listener = (_e: IpcRendererEvent, s: unknown) => cb(s);
    ipcRenderer.on("engine:state", listener);
    return () => ipcRenderer.removeListener("engine:state", listener);
  },
});
