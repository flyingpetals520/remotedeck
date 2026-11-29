# Paper Console

一个本地运行的论文 / 文件 / GPU 控制台。打开浏览器即可浏览文件、编辑源码、渲染 Markdown、编译 LaTeX、预览 PDF、做 SyncTeX 双向跳转，以及打开服务器终端。

不需要调用 Claude/Agent，不消耗模型 token。服务端直接读写本机文件。

> **安全提示**：这个工具可以读取文件系统、写文件并执行终端命令。请只在可信电脑和可信内网使用，使用足够长的访问 token，不要把 8787 端口直接暴露到公网。若确实需要公网访问，请放在 HTTPS 反向代理和额外认证之后。

## 功能

- **文件树 / 收藏**：浏览磁盘，收藏、编辑、删除常用路径；支持完整路径显示与当前文件刷新
- **CodeMirror 编辑器**：LaTeX / Markdown / JSON / Python / YAML 等语法高亮、行号、括号匹配、查找替换、跳行
- **Markdown 渲染**：标题、粗体、表格、代码块、相对路径图片，本地 KaTeX 渲染行内/块公式；可在代码与预览之间切换
- **LaTeX / PDF**：
  - 每个 `.tex` 独立页签，编译按钮只编译当前 tex
  - 下方 PDF.js 预览，支持翻页、缩放、搜索
  - 重新编译后保留 PDF 页码、缩放和页内滚动位置
  - SyncTeX 正反向跳转：TeX 选中位置 → PDF；PDF 中 Ctrl+点击或“点击跳源码” → TeX
- **多页签**：`系统`、`文件`，以及每个 tex 自己的页签；页签、活动页和编译报告保存在服务端，重启后恢复
- **系统页**：CPU、内存、NVIDIA GPU、GPU 进程、可选后台任务列表
- **终端**：文件页打开独立终端页签，支持 CMD / PowerShell / Bash（按系统检测）
- **图片预览**：PNG / JPG / GIF / WebP / BMP / SVG 等
- **安全屏蔽**：Windows 系统目录、AppData、凭据文件等默认不可浏览；其余目录按只读/可写规则处理
- **主题**：日间 / 夜间切换

## 环境要求

- Windows 10 / 11（终端功能依赖 Windows ConPTY / pywinpty；其他系统可运行文件编辑和预览，但终端不可用）
- Python **3.9+**
- 可选：TeX Live 或 MiKTeX，且 `pdflatex`、`synctex` 在 `PATH` 中
- 可选：NVIDIA 驱动和 `nvidia-smi`（系统页显示 GPU）
- 可选：Git Bash / WSL（终端里的 Bash 选项）

## 快速开始

```bat
git clone https://github.com/flyingpetals520/h5-paper-console.git
cd h5-paper-console
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

也可以直接双击 `run.bat`（会优先使用 `.venv` 中的 Python）。

首次启动会自动生成 `config.json`，其中包含随机 access token。读取 token：

```bat
python -c "import json; print(json.load(open('config.json', encoding='utf-8'))['token'])"
```

浏览器打开：

```text
http://127.0.0.1:8787/
```

登录页输入该 token。默认配置只监听 `127.0.0.1`。

### 局域网 / 手机访问

1. 编辑 `config.json`，把 `"host": "127.0.0.1"` 改成 `"host": "0.0.0.0"`。
2. 以管理员身份运行 `open-firewall.bat`，放行 TCP 8787。
3. 手机和电脑在同一内网，访问 `http://<服务器内网IP>:8787/`。

再次强调：这会把一个能浏览文件、执行命令的界面开放到局域网，请设置强 token，并限制在可信网络。

## 配置

首次运行生成的 `config.json` 可以手动编辑：

```json
{
  "token": "随机生成的访问 token",
  "paper_dir": "D:/papers/my-paper",
  "main_tex": "main.tex",
  "pdf": "main.pdf",
  "host": "127.0.0.1",
  "port": 8787,
  "favorites": [
    {"name": "My paper", "path": "D:/papers/my-paper"},
    {"name": "Home", "path": "C:/Users/your-name"}
  ]
}
```

- `paper_dir`：默认论文目录，也是相对路径的解析基准
- `main_tex` / `pdf`：没有明确当前 tex 时使用的默认主文件 / PDF
- `favorites`：文件页的常用路径
- 可选 `write_dirs`：额外允许写入的目录列表
- 可选 `bgjobs_dir`：后台任务状态目录（读取其中的 `status.json`，用于系统页“后台任务”）

示例论文在 `example_paper/`：

- `main.tex`：包含公式、表格和 SyncTeX 测试内容
- `notes.md`：Markdown 公式 / 表格预览示例

打开 `main.tex` 页签，点 **编译**。编译命令使用 `pdflatex -synctex=1`，会在同目录生成：

- `main.pdf`
- `main.synctex.gz`
- 以及 LaTeX 产生的辅助文件；这些构建产物默认被 `.gitignore` 忽略

## SyncTeX 使用

1. 确保 `pdflatex` 和 `synctex` 都在 `PATH`。
2. 在 tex 页签编译一次（旧 PDF 没有 `.synctex.gz` 时要重新编译）。
3. TeX → PDF：在 CodeMirror 里选中文字或把光标放到目标行，点 **→ PDF**。
4. PDF → TeX：
   - 桌面端：Ctrl+点击 PDF 中的位置
   - 手机端：先点 PDF 工具栏的 **点击跳源码**，再点 PDF 中的位置

同步基于最近一次编译；修改 tex 后需要重新编译才能得到准确位置。

## Markdown

打开 `.md` 文件时默认显示渲染预览，工具条提供 **代码 / 预览** 切换。支持：

- GFM 标题、粗体、列表、引用、代码块、表格
- `$...$`、`$$...$$`、`\(...\)`、`\[...\]` 数学公式（KaTeX）
- 相对路径图片（按 md 所在目录解析）
- 基本的链接和分隔线

渲染资源全部在本地，不依赖 CDN。大文件会自动降级或要求确认，避免一次性阻塞浏览器。

## 终端

文件页点击 **打开终端** 新建终端页签。默认使用 CMD（按系统检测 PowerShell / PowerShell 7 / Bash）。

- 终端运行在服务器进程权限下，能执行任何该用户能执行的命令。
- 终端页签不跨服务器重启恢复；关闭页签或刷新页面会结束会话。
- 若 Windows PowerShell 5.1 在某些机器上启动挂起，可设置环境变量后重启服务：

```bat
set H5_TERM_POWERSHELL=0
python app.py
```

这样终端只提供 CMD / Bash / PowerShell 7（如已安装）。

## 安全边界

- 所有 API 和页面需要访问 token（cookie 或 `?token=`）。
- 默认屏蔽 Windows/Program Files/AppData/凭据目录等；可写目录默认为 `D:`、`E:`、当前用户目录、本仓库和 `paper_dir`，可通过 `write_dirs` 扩展。
- 文件树显示所有后缀文件；不支持的格式点击时只显示提示。
- 这是个人内网工具，不是多租户/公网级应用。不要在不可信网络公开端口。
- 如用于公网，请放在反向代理后，启用 HTTPS，并再加一层认证。

## 目录结构

```text
app.py                     Flask 后端：文件、编辑、编译、PDF、SyncTeX、终端、GPU
templates/                 页面模板
static/
  codemirror/              CodeMirror 5
  pdfjs/                   PDF.js viewer
  xterm/                   xterm.js
  katex/                   KaTeX + fonts
  md/                      marked + DOMPurify
example_paper/             示例 tex / md
requirements.txt
run.bat
open-firewall.bat
```

运行时生成但不会提交到 Git 的文件：

- `config.json`（token 和本机论文路径）
- `workspace_state.json`（打开的页签、编译报告）
- `last_pdf.json`
- `server.log`
- `example_paper/` 下的 PDF / aux / synctex 构建产物

## 第三方组件

见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。所有前端依赖均已本地化，运行时不需要访问 CDN。

## License

MIT，见 [LICENSE](LICENSE)。
