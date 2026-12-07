# AI 答题助手（AI_QS_Desktop）

Windows 桌面悬浮窗答题工具：框选屏幕上的题目，OCR 识别文字、解析题干和选项，先查本地 Excel 题库，题库没命中再调 AI，给出答案并显示在悬浮窗里。

## 工作流程

1. **截图**：用快捷键截取已保存的区域，或框选一个新的区域。
2. **OCR**：把截图转成文字。默认 `auto`：Win7 只用 RapidOCR-json，Win10+ 用 RapidOCR-json + PaddleOCR-json 双引擎并行，取置信度高且能解析通过的结果；选项不完整时会自动放大重识别一次并合并结果。
3. **解析题目**：识别题干和选项，支持单选、多选和判断题（对 / 错）；只有题干、没有选项时也会尝试按题干匹配或推断。
4. **查题**：优先级是本地题库精确命中 → 本地题库模糊命中 → AI 答案缓存 → AI 作答。题库命中时不会调用 AI。
5. **显示答案**：答案显示在置顶悬浮窗里，可以重试上次区域、查看截图缩略图（可选）。

## 运行环境

- Windows（程序用到了 Windows 的窗口、热键和截图相关接口，不支持 macOS / Linux）。
- Python 3，依赖见 `requirements.txt`。
- `tools/` 下的 OCR 程序和模型是程序的一部分，不要删除；OCR 由这些独立 exe 承担，Python 侧不需要安装 OCR 依赖。

## 安装与运行

```bash
git clone https://github.com/503bug/AI_QS_Desktop.git
cd AI_QS_Desktop
pip install -r requirements.txt
python main.py
```

`main.py` 启动时会检查 PyQt5 等核心依赖，缺失时会提示是否自动安装；OCR 依赖不在启动时探测，由主程序初始化 OCR 引擎时处理。`config.ini` 必须和 `main.py` 放在同一目录。

Win7 SP1 x64（Python 3.8.10）请改用 `requirements.txt` 末尾注释里的旧版本组合。

## 使用方法

| 操作 | 说明 |
|---|---|
| `Ctrl+Shift+Q` | 截取已保存的区域并答题（默认，可在 `config.ini` 的 `[hotkey]` 里改） |
| `Ctrl+Shift+R` | 框选一个新区域并答题，框选结果会保存为下次的默认区域 |
| 悬浮窗「框选截取」按钮 | 同框选 |
| 悬浮窗「重试」按钮 | 用上次的区域重新识别、答题 |
| 双击悬浮窗 / 右键菜单「打开设置」 | 打开设置对话框 |
| 右键菜单「退出程序」 | 退出程序 |

悬浮窗默认在屏幕左上角，可以拖动；默认不显示截图缩略图，截图时悬浮窗本身不会被截进去（不支持时会自动移出屏幕再移回）。

## 设置

双击悬浮窗打开设置对话框，有三个页签：

- **API 通道**：任意 OpenAI 兼容接口，填 API Key、Base URL 和模型，可测试连通性、探测可用模型。启用后写入 `config.ini` 的 `[ai]`，`provider = api_key`。
- **账号登录**：DeepSeek 网页登录态，填 `user_token`，可选模型（默认 `deepseek-v4-flash`）、深度思考和联网搜索开关。启用后写入 `[web_session]`，`provider = web_session`。需要先装可选依赖 `p2d-deepseek`。
- **题库**：导入 Excel 题库、查看题库统计、清除题库。清除会删除题库文件并清空内存索引，不可撤销。

本地题库和任一 AI 通道可以同时生效，题库优先级高于 AI；两个通道都不启用时，保存后程序只用本地题库答题。API Key 和 `user_token` 以明文保存在 `config.ini` 里，不要把这个文件发给别人。

`config.ini` 里还可以改：截图区域、OCR 引擎（`auto` / `rapidocr_json` / `paddleocr_json` / `dual`）和两个 OCR exe 的路径、超时时间、题库文件路径和模糊匹配阈值（默认 `0.82`）、悬浮窗尺寸与透明度、日志级别和日志文件。

## 本地题库格式

题库是 Excel 文件（`.xlsx` / `.xls`），只读第一个工作表，第一行是表头。支持两种格式，程序按表头自动识别：

**新格式**：表头包含题干和答案列，以及 A–F 选项列。

| 列名示例 | 说明 |
|---|---|
| `stem` / `题目` / `题干` | 题干 |
| `answer` / `答案` / `正确答案` | 答案，判断题可用 `对` / `错` / `A` / `B` 等写法 |
| `A` / `B` / `C` / `D` …（或 `选项A`） | 各选项内容 |
| `bank_name` / `题库`（可选） | 题库名称，默认「默认题库」 |
| `type` / `题型`（可选） | 单选 / 多选 / 判断 / 填空 |
| `analysis` / `解析`（可选） | 答案解析 |

**旧格式**：每行 6 列，依次是题库名、题型、题干、选项（用 `|` 分隔）、答案、解析。

导入时按题干去重（规范化后的题干相同算同一题）。也可以用脚本把任意格式的题库转成标准格式：

```bash
python import_bank.py 题库.xlsx bank.xlsx
```

不传参数时默认读 `题库.xlsx`、输出 `bank.xlsx`。AI 作答过的题目会缓存在内存里，程序退出前可在设置里把 AI 缓存导出为 Excel。

## 项目结构

| 文件 | 说明 |
|---|---|
| `main.py` | 启动器：检查核心依赖，确认 `config.ini` 存在后启动主程序 |
| `app_core.py` | 主程序：加载配置和题库、初始化 OCR 与 AI、截图求解流程、悬浮窗交互 |
| `ocr_engine.py` | OCR 引擎：RapidOCR-json / PaddleOCR-json 两个子进程引擎的共用实现、双引擎并行、引擎工厂 |
| `question_parser.py` | 把 OCR 文本解析成题干、选项和题型，处理判断题、圈选字母、参考答案截断等情况 |
| `solver.py` | 求解顺序：题库精确 / 模糊命中、AI 缓存、AI 作答，以及答案归一化和校验 |
| `ai_client.py` | AI 通道：OpenAI 兼容 API 和 DeepSeek 网页登录态两种客户端 |
| `excel_bank.py` | 本地题库：Excel 读取、新旧两种格式解析、精确 / 模糊查询、AI 答案缓存与导出 |
| `overlay.py` | 悬浮窗：答案显示、缩略图、按钮、拖动、右键菜单、截图时排除自身 |
| `settings_dialog.py` | 设置对话框：API 通道、账号登录、题库三个页签 |
| `hotkey_capture.py` | 截图（`mss`）和全局热键注册 |
| `region_selector.py` | 框选截图区域 |
| `import_bank.py` | 题库格式转换脚本 |
| `logger.py` | 日志配置 |
| `config.ini` | 配置文件：热键、截图区域、OCR、题库、AI、悬浮窗、日志 |
| `requirements.txt` | Python 依赖 |
| `tools/RapidOCR-json/` | RapidOCR-json 程序与模型（Win7 主引擎，Win10+ 双引擎之一） |
| `tools/PaddleOCR-json/` | PaddleOCR-json 程序与模型（Win7 备选，Win10+ 双引擎之一） |

运行中会生成 `_ocr_tmp/last_capture.png`（最近一次截图）和 `log.txt`（日志，级别见 `[log]`），都是本地调试用的文件。

## OCR 程序缺失怎么办

如果启动时报某个 OCR exe 或 `models/` 目录不存在，把对应程序完整解压到 `tools/` 下对应目录，保持 `models/` 子目录齐全：

- RapidOCR-json：从 [RapidOCR-json releases](https://github.com/hiroi-sora/RapidOCR-json/releases) 下载 v0.2.0，解压到 `tools/RapidOCR-json/`。
- PaddleOCR-json：下载 win7_x64 版本（v1.3.1+），解压到 `tools/PaddleOCR-json/`。
