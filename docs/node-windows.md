# Windows 独立智能体小窗与桌面交互

[平台概念](platform-concepts.md) · [设备互联与同步](settings/connectivity.md) · [系统托盘](desktop-tray.md) · [文档索引](README.md)

独立智能体小窗是 Windows 端将画板智能体「弹出」为独立桌面窗口的交互方式。小窗复用同一套对话视图与事件流，后端继续统一管理执行、多会话与持久化记录；关闭主网页后小窗仍可继续工作。

## 1. 弹出、置顶与右键快捷能力

- **弹出与收起**：在本机 Windows 网页中右键智能体选择 **弹出智能体**。小窗默认不置顶，点击标题栏最小化旁的图钉图标可随时切换「固定在最前」。点击智能体展开完整对话，点击「收起」返回卡片视图并保留草稿与附件；收起状态下直接拖动卡片即可移动窗口。
- **关闭小窗 ≠ 删除智能体**：小窗卡片上的红色 `×` 仅关闭窗口，既不删除智能体也不停止正在进行的任务（网页画板中的删除操作不受影响）。
- **主界面层级 ESC**：双击系统托盘打开的主界面按层级响应 `ESC`——先关闭弹窗与对话、设置页返回画板、主画板无弹层时才隐藏主窗口（不退出托盘或中止后台任务）。
- **右键常用工程入口**：
  - **复制智能体路径 / 打开智能体目录**：指向智能体持久化数据目录（与任务 Working Path 分开）。
  - **Git 视图**：打开内置 Git 工作区（支持 `agent_node`、`codex_node`、`claude_node`、`acp_agent_node` 的本地与 `LinkToRemote` 工作区），查看状态、行内编辑 Diff 并提交推送。
  - **打开目录 / 文件浏览**：在应用内打开目录浏览器检查工作区文件。

<p align="center">
  <img src="assets/ui-git-view.png" alt="内置 Git 视图与行内 Diff 编辑" width="100%" />
</p>

## 2. 多会话、未读回执、通知开关与过载倒计时

- **多会话支持**：`agent_node`、`codex_node` 与 **`acp_agent_node`** 均支持左侧可调宽度的多会话管理（默认取首条消息命名、支持手动改名、复制/分叉、归档与恢复）。旋转圆圈表示处理中，蓝点表示有已落盘未读结果；未读回执由后端持久化并在多个窗口间同步。
- **可选落盘弹窗与提示音**：
  - 在 **系统设置 → 默认设置 → 任务完成提醒** 中可统一配置「完成任务提示音」（静音 / 失去焦点时 / 始终）与「落盘后弹出通知」开关。
  - 每个智能体的配置中也可单独设置 `completion_popup`（继承默认 / 开启 / 关闭），关闭后不再自动弹出小窗、提醒卡片或浏览器通知，但保留未读标记与提示音。
  - 开启自动弹窗时，若本机主界面或已有小窗正在查看同一画布、同一智能体的对话，会自动抑制重复弹窗，不打断当前阅读；点击右下角提醒或桌面通知会精准跳转到对应会话（含已归档会话）。
- **模型过载自动重试倒计时**：当模型遇到 HTTP `503` 或 `server_is_overloaded` 时，小窗与主界面同步显示「等待模型恢复」、重试次数与 5 秒倒计时，保留本轮进展并支持随时手动停止。

## 3. 窗口热区、全屏与布局记忆

- 四条边框内置 `12px` 缩放热区、四角 `24px` 热区，拖动边缘平滑调整尺寸而不误触拖动卡片。
- 双击标题栏切换全屏并自动记忆全屏前的位置与尺寸。
- 窗口布局按「服务地址 + 画布 + 智能体」保存在 `.runtime/node-window-profile/window-layouts.json`，重新打开或智能体重命名后自动恢复并限制在当前显示器工作区内。

## 4. 安装准备与模块边界

Windows 开发环境需 **Node.js 22.12+**。`build_and_run.bat` 与 `Restart.bat` 会自动按 lockfile 准备 Electron（`44.7.0`）桌面运行时。如需手动准备小窗依赖并构建页面：

```powershell
npm ci --prefix desktop/node-window
npm --prefix webui run build
```

- `src/web_backend/node_window_api.py`：仅接受本机回环请求，拉起桌面宿主并等待渲染就绪。
- `desktop/node-window/`：单实例 Electron 宿主，管理托盘、独立小窗、置顶、缩放、受限 IPC 与 `ask_user` 独立交互弹窗（宿主日志位于 `.runtime/node-windows/host.log`）。
- `webui/src/NodeWindowWorkspace.vue`：复用完整 WebUI 对话、配置与实时事件流。

### 桌面验证命令

```powershell
npm --prefix desktop/node-window test
npm --prefix webui test -- --project unit
python -m pytest tests/test_node_window_api.py tests/test_http_transport_boundary.py tests/test_webui_node_notes.py -q
```
