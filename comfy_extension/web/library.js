// The "Library" button of the top bar: the utils GUI in a frame over ComfyUI, which loads what is chosen there.
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const BUTTON = "padding:4px 12px;border:1px solid #666;border-radius:6px;background:#2a2f3a;color:#ddd;cursor:pointer";
let overlay, frame, origin;

function build() {
    overlay = document.createElement("div");
    overlay.style.cssText = "position:fixed;inset:24px;z-index:10000;display:flex;flex-direction:column;background:#161a22;border:1px solid #555;border-radius:8px;box-shadow:0 0 40px #000a;overflow:hidden";
    const bar = document.createElement("div");
    bar.style.cssText = "display:flex;gap:8px;align-items:center;padding:4px 10px;color:#ddd";
    bar.innerHTML = '<b style="flex:1">Workflow library</b><button type="button">Reload</button><button type="button">Close</button>';
    frame = document.createElement("iframe");
    frame.allow = "clipboard-write";
    frame.style.cssText = "flex:1;border:0";
    const [reload, close] = bar.querySelectorAll("button");
    reload.style.cssText = close.style.cssText = BUTTON;
    reload.onclick = () => open(true);
    close.onclick = () => overlay.style.display = "none";
    overlay.append(bar, frame);
    document.body.append(overlay);
}

async function open(reload) {
    const { url, started, error } = await (await api.fetchApi("/comfyui_utils/library", { method: "POST" })).json();
    if (error) return alert("Workflow library: " + error);
    if (!overlay) build();
    overlay.style.display = "flex";
    origin = new URL(url).origin;
    if (reload || started || !frame.src) frame.src = `${url}?embed=${encodeURIComponent(location.origin)}`;
}

window.addEventListener("message", async (e) => {
    if (e.origin !== origin || e.source !== frame?.contentWindow) return;
    if (e.data?.type === "comfyui-utils-quit") {
        overlay.style.display = "none";
        frame.removeAttribute("src");
    }
    if (e.data?.type !== "comfyui-utils-load") return;
    const { workflow, name } = e.data;
    overlay.style.display = "none";
    if (Array.isArray(workflow.nodes)) await app.loadGraphData(workflow, true, true, name);
    else app.loadApiJson(workflow, name);
});

const style = document.createElement("style");
style.textContent = `.comfyui-utils-icon { display: inline-block; width: 18px; height: 18px; background: url("${api.apiURL("/comfyui_utils/library.ico")}") center / contain no-repeat; }`;
document.head.append(style);

app.registerExtension({
    name: "comfyui_utils.library",
    actionBarButtons: [{ icon: "comfyui-utils-icon", tooltip: "Workflow library", onClick: () => open(false) }],
});
