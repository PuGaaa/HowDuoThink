const { app, BrowserWindow, shell } = require("electron");
const path = require("node:path");

// 设了 UNI_DEV_URL → 连 HBuilderX 的开发服务器（有热更新）；没设 → 加载 web/ 里的发行产物
const DEV_URL = process.env.UNI_DEV_URL;

function createWindow() {
	const win = new BrowserWindow({
		width: 420,
		height: 860,
		webPreferences: {
			contextIsolation: true,
			nodeIntegration: false,
			sandbox: true,
		},
	});

	if (DEV_URL && !app.isPackaged) {
		win.loadURL(DEV_URL);
		win.webContents.openDevTools({ mode: "detach" });
	} else {
		win.loadFile(path.join(__dirname, "web", "index.html"));
	}

	// 页面里新开窗口的链接交给系统浏览器，只放行 http(s)
	win.webContents.setWindowOpenHandler(({ url }) => {
		if (/^https?:\/\//.test(url)) shell.openExternal(url);
		return { action: "deny" };
	});
}

app.whenReady().then(createWindow);

app.on("window-all-closed", () => {
	if (process.platform !== "darwin") app.quit();
});
app.on("activate", () => {
	if (BrowserWindow.getAllWindows().length === 0) createWindow();
});
