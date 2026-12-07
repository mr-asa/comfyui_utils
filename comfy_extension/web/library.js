// The "Library" button of the top bar: the utils GUI in a frame over ComfyUI, which loads what is chosen there.
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const BUTTON = "padding:4px 12px;border:1px solid #666;border-radius:6px;background:#2a2f3a;color:#ddd;cursor:pointer";
let overlay, frame, status, origin;

function build() {
    overlay = document.createElement("div");
    overlay.style.cssText = "position:fixed;inset:24px;z-index:10000;display:flex;flex-direction:column;background:#161a22;border:1px solid #555;border-radius:8px;box-shadow:0 0 40px #000a;overflow:hidden";
    const bar = document.createElement("div");
    bar.style.cssText = "display:flex;gap:8px;align-items:center;padding:4px 10px;color:#ddd";
    bar.innerHTML = '<b style="flex:1">Workflow library</b><button type="button">Reload</button><button type="button">Close</button>';
    frame = document.createElement("iframe");
    frame.allow = "clipboard-write";
    frame.style.cssText = "flex:1;border:0";
    frame.onload = () => { if (frame.src) status.style.display = "none"; };  // the empty frame reports a load too
    status = document.createElement("div");
    status.style.cssText = "position:absolute;inset:0;flex-direction:column;gap:12px;align-items:center;justify-content:center;padding:24px;background:#161a22;color:#ddd;white-space:pre-wrap;overflow:auto";
    status.innerHTML = '<div class="comfyui-utils-spinner"></div><div></div>';
    const body = document.createElement("div");
    body.style.cssText = "flex:1;display:flex;flex-direction:column;position:relative;min-height:0";
    body.append(frame, status);
    const [reload, close] = bar.querySelectorAll("button");
    reload.style.cssText = close.style.cssText = BUTTON;
    reload.onclick = () => open(true);
    close.onclick = () => overlay.style.display = "none";
    overlay.append(bar, body);
    document.body.append(overlay);
}

// what covers the frame while there is no page in it
function cover(text, failed = false) {
    status.style.display = "flex";
    status.firstChild.style.display = failed ? "none" : "";
    status.lastChild.textContent = text;
}

// the window comes first: starting the server takes a few seconds
async function open(reload) {
    if (!overlay) build();
    overlay.style.display = "flex";
    if (reload || !frame.src) cover("Starting the library…");
    const { url, started, error } = await (await api.fetchApi("/comfyui_utils/library", { method: "POST" })).json();
    if (error) return cover(`The library did not start: ${error}`, true);
    origin = new URL(url).origin;
    if (!reload && !started && frame.src) return;
    cover("Starting the library…");
    frame.src = `${url}?embed=${encodeURIComponent(location.origin)}`;
}

window.addEventListener("message", async (e) => {
    if (e.origin !== origin || e.source !== frame?.contentWindow) return;
    if (e.data?.type === "comfyui-utils-quit") {
        overlay.style.display = "none";
        frame.removeAttribute("src");
    }
    if (e.data?.type !== "comfyui-utils-load") return;
    const { workflow, name, saved } = e.data;
    overlay.style.display = "none";
    if (!Array.isArray(workflow.nodes)) return app.loadApiJson(workflow, name);
    let file;
    if (saved) {  // given only a name, ComfyUI makes a new unsaved workflow in the root folder
        const store = app.extensionManager.workflow;
        await store.syncWorkflows();
        file = store.getWorkflowByPath(`workflows/${saved}`);
        await file?.load();
    }
    await app.loadGraphData(file ? file.activeState : workflow, true, true, file ?? name);
});

const style = document.createElement("style");
style.textContent = `.comfyui-utils-icon { display: inline-block; width: 18px; height: 18px; background: url("${api.apiURL("/comfyui_utils/library.ico")}") center / contain no-repeat; }
.comfyui-utils-spinner { width: 36px; height: 36px; border: 4px solid #444; border-top-color: #6d94ff; border-radius: 50%; animation: comfyui-utils-spin 0.8s linear infinite; }
@keyframes comfyui-utils-spin { to { transform: rotate(360deg); } }`;
document.head.append(style);

app.registerExtension({
    name: "comfyui_utils.library",
    actionBarButtons: [{ icon: "comfyui-utils-icon", tooltip: "Workflow library", onClick: () => open(false) }],
});
