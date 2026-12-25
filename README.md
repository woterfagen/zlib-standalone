# Z-Library 独立客户端


[![Release](https://img.shields.io/github/v/release/woterfagen/zlib-standalone)](https://github.com/woterfagen/zlib-standalone/releases/latest)
[![License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-0078d4)](https://github.com/woterfagen/zlib-standalone/releases/latest)


Z-Library 桌面客户端（Windows / Python / Tkinter）：账号登录 → 查额度 → 搜书 → 并发下载，

另有「识别书籍」窗口，可把**图片或文字**交给任意 OpenAI 兼容大模型抽出书名，再批量检索。



> 一个面向 Z-Library 的 Windows 桌面客户端：支持登录、配额、搜索、并发下载，另有一个由 OCR/LLM 辅助的“从图片或文本识别书籍 → 批量搜索”窗口。界面使用 Tkinter，网络层仅使用 requests，并以 PyInstaller 可执行文件形式发布。



## 功能一览



- **两种登录**：邮箱+密码，或浏览器 Cookie 里的 `remix_userid`/`remix_userkey`（也可整串粘贴，含 `cf_clearance`）

- **额度可视化**：今日已用/剩余实时显示，下载后自动刷新

- **搜索**：关键词 + 语言/格式筛选，数量可拉到服务端上限 500

- **下载**：多选、**并发**（1~8）、暂停/继续/停止，停止即删除未完成的 `.part`

- **待下载清单**：失败、被停止、额度用尽的书自动记录，额度恢复后一键续传
- **任务队列**：搜索与下载各自排队、互不阻塞——下载进行中照样能搜索；「任务队列」窗口可上移/下移调优先级、删除选中、清空已完成、暂停/停止下载

- **封面与详情**：列表缩略图 + 右侧封面/作者/出版社/页数/简介，可一键打开书目页

- **识别书籍**：拖图 / 粘贴截图 / 选文件 → 大模型只回 `书名/作者/出版社` 三列，可编辑后批量搜索

- **可排查**：日志落盘（滚动 5 份）、镜像体检、失败原因精确到 DNS/超时/TLS/人机验证/5xx
- **精确定位**：下载完用 Shell 接口 `SHOpenFolderAndSelectItems` 在资源管理器选中文件（不再用 `explorer /select`，避免 `0xc0000142`），另有「打开文件」直接调默认程序
- **详情可滚动**：右侧封面与书目信息整栏可滚动，长简介不会被截断
- **浏览器回退（v2.2）**：eAPI 接口被限流、返回非 JSON 或域名不可用时，自动改用本机 Chrome 的网页版 `papi`/原生下载完成登录、额度查询、搜索与下载，用户无感；本机需装有 Chrome



## 下载（Windows 10/11 64 位）

不想装 Python 的话，直接下载现成程序：

**[⬇ 下载最新版（Windows x64）](https://github.com/woterfagen/zlib-standalone/releases/latest)**（约 22 MB）

按钮永远指向**最新一版**；具体版本号与文件名见 [Releases](https://github.com/woterfagen/zlib-standalone/releases) 页面（页首徽章也会显示当前版本）。

解压后双击 `ZlibStandalone.exe`。程序未签名，Windows 首次运行会提示「未知发布者」，
点「更多信息 → 仍要运行」即可。首次启动是空账号，填自己的 Z-Library 邮箱密码（或粘贴浏览器 Cookie）。

## 快速开始（源码运行）



```bash

python -m pip install -r requirements.txt

copy config.example.json config.json     # 填自己的账号；config.json 已被 gitignore

python app.py

```



打包成独立 exe（目录版，目标机不需要装 Python）：



```powershell

powershell -ExecutionPolicy Bypass -File .uild_exe.ps1 -Mode onedir

# 产物：dist_dir\ZlibStandalone\ZlibStandalone.exe

```



推 tag（如 `v2.1`）时可用 GitHub Actions 自动构建 exe 并上传 artifact。工作流模板在 `docs/github-actions-build.yml`：在仓库里新建 `.github/workflows/build.yml` 把内容粘进去即可（网页上传即可，不需要额外权限）。



## 项目结构



```

app.py            主界面（Tkinter；线程 + 队列，所有 UI 操作在主线程）

scan_window.py    「识别书籍」独立窗口（非模态，可拖拽/粘贴图片）

recognizer.py     OpenAI 兼容接口调用：流式 + 思考过程 + 三字段解析与引文拆分

zlib_core.py      Z-Library eAPI 客户端：登录/额度/搜索/直链/流式下载/镜像探活

covers.py         封面下载、主机名回退与缩略图缓存

dnd.py            Windows 拖放（comctl32 SetWindowSubclass，异常不外抛）

cli.py            命令行版，与 GUI 共用 zlib_core

```



---





## 打包后的用法（给最终用户）



1. 打开 `ZlibStandalone` 文件夹，双击 `ZlibStandalone.exe`。

2. 邮箱、密码填进去点「登 录」（也可以勾「用 Cookie 凭证登录」，填 `remix_userid` / `remix_userkey`）。

3. 登录成功后顶部显示：`已登录 xxx@qq.com` 和 `站点额度：已用 1 / 10，剩余 9（域名 lexlib.tw）`。上限以服务器 `/eapi/user/profile` 返回的 `downloads_limit` 为准（有账号返回 20 就显示 20，缺失时显示“未知”，不再硬编码成 10）。

4. 关键词 → 选语言/格式/数量 → 「搜 索」，结果表出现后：

   - **双击某一行**直接下载；

   - 或者选中一行/多行（Ctrl、Shift 多选）点「下载选中」。

5. 下载目录在「保存到」里改，「打开」直接弹资源管理器。进度条与 MB 数实时走，日志里逐本记录结果。



> 配置文件 `config.json` 与 exe 同目录；从 `config.example.json` 复制一份再填账号即可。仓库里不会包含任何账号或密钥。



## 实现要点



| 功能 | 说明 |

| --- | --- |

| 两种登录 | 邮箱+密码 → `POST /eapi/user/login` 换 remix 凭证；或直接用 Cookie 里的 `remix_userid`/`remix_userkey` → `GET /eapi/user/profile` 验证（这条几乎不受登录风控影响） |

| 查额度 | profile 返回 `downloads_today` / `downloads_limit`，额度条 + 进度条实时显示；下载后自动刷新 |

| 搜索 | `POST /eapi/book/search`，支持 `languages[]`、`extensions[]`、`limit`；不消耗下载额度 |

| 下载 | `GET /eapi/book/{id}/{hash}/file` 取 `downloadLink`，再流式 GET 落盘（64 KB 分块，先写 `.part` 再改名，重名自动加序号） |

| 结果封面 | 结果表左侧新增「封面」列，逐行显示缩略图（6 线程并发下载，缓存到 `%TEMP%\zlib-covers`）；右侧边栏显示选中书的大图与作者/出版社/年份/语言/页数/系列/简介，可一键「浏览器打开该书页面」。封面 CDN（`s3proxy-alp2-covers.cdn-zlib.sk`）在本网络会超时，程序自动换到 `covers.<当前镜像域名>` |

| 并发下载 | 结果表支持多选后**同时下载**（「并发」1~8，默认 2），每本一个独立会话（`requests.Session` 非线程安全，已按会话克隆），结果表新增「状态」列：排队 / 下载中 / ✓ / 失败。`self.busy` 现在是真正的互斥标志，重复点按钮会被拦下并写日志 |

| 数量上限 | 「数量」可拉到 **500**（实测 eAPI 上限；填 1000 会被服务端回落成 20）。300 条以上搜索要 20~40 秒，日志里会提示 |

| 暂停 / 停止 | 下载进行中可用「暂停」（正在传的那本会下完，排队的不再启动）与「继续」；「停止」会中断传输并**删除未完成的 .part**，把没下完的书自动记进「待下载」 |

| 待下载清单 | 下载失败、被停止、额度用尽而未开始的书，都写进程序目录的 `pending.json`；点「待下载 N」可查看原因、重试选中或全部续传，成功后自动从清单移除 |
| 额度显示 | v2.2.1 起登录后以 profile 返回的 `downloads_limit` 为准，支持 `download_limit` 等别名并保留上次已知值，缺失时显示“未返回上限”而不是默认 10；账号为 20 本时会正确显示 20 |

| 识别也支持暂停 | 识别窗口的「暂停」在下一批开始前停住，「停止」立刻中断请求并保留已识别的部分 |

| 下载完定位 | 每本下载完成后：状态栏显示完整目录、日志记录完整路径，并自动在资源管理器里**选中该文件**（`explorer /select,<file>`）；也可随时点「打开所在文件夹」。批量下载只在批次结束时打开一次，不刷屏 |

| 额度语义 | 取直链（`/file`）**不扣额度**，真正开始传文件才扣。额度上限以服务端 profile 的 `downloads_limit` 为准（普通账号主站通常 10 本；若页面看到 20 本，常见是主站 10 本 + Telegram 机器人独立 10 本）。用完时服务端仍返回 `success:1`，但带 `allowDownload:false` + 原文提示，程序会翻成「今日 10 本额度已用完，约 X 小时 Y 分钟后重置」并**立即停止队列**，不会拿剩下的书继续白试 |

| 镜像容错 | `lexlib.tw → librella.tw → bookabooki.fi → lexlib.fi → z-library.sk` 逐个**快速探活**（4 秒超时），命中即用；登录成功的域名写回配置，下次直连 |

| 中文/重音 | 修复服务端双重编码（`FrÃ©dÃ©ric → Frédéric`），中文原样 |

| 错误分类 | `auth_failed` / `rate_limited` / `quota_exhausted` / `domain_invalid` / `network_error` / `api_error`，界面上直接给中文提示 |



## 识别书籍窗口



主界面「搜索」行右侧的 **「识别书籍…」** 会在旁边开一个**非模态**独立窗口（不抢焦点、不阻塞主窗口，

可以和主窗口并排放着用）。它接的是**你自己的 OpenAI 兼容接口**，不内置任何 key、不代收任何流量。



**配置**（窗口顶部，点「保存配置」写进 `config.json`，key 以 `b64:` 混淆存储）



| 字段 | 说明 |

| --- | --- |

| 地址 | 形如 `https://api.openai.com/v1`，程序自动补 `/chat/completions`；DeepSeek、通义、Kimi、vLLM、Ollama(OpenAI 兼容) 同理 |

| 模型 | 纯文本模型也能用；**要发图片必须选视觉模型**（gpt-4o、qwen-vl-max、glm-4v、gemini-2.0-flash 等） |

| Key | 留空则不发送 Authorization 头（本地服务常用） |



**用法**



1. 「选择图片…」可多选（png/jpg/webp/gif/bmp，单张上限 12 MB）；也可以在文本框里粘书名、目录、

   参考文献或书架描述，纯文本、纯图片、两者混合都行。

2. 「开始识别」→ 模型只返回三个字段（`{"books":[{"title","author","publisher"}]}`），结果显示成**三列表格：书名 / 作者 / 出版社**，双击单元格直接改，选中行可「删除选中」丢垃圾条目。

   书名会自动清洗掉宣传语与括注：`【连续加印10次】`、`（2022修订版）`、`（套装5册）`、`（插图本）` 等一律去掉；`Maps and Colours: A Complex Relationship` 这类真正的副标题保留。作者去掉「主编/编著/著/译」尾巴，多作者保留英文逗号分隔。

3. 「搜索这些书」→ 逐本搜索并合并到主窗口结果表，新增的 **「来源关键词」** 列标明每条结果来自哪个书名；

   重复的书按 id 去重，「来源关键词」会显示 `关键词A、关键词B`。

4. 每个书名取多少条沿用主界面「数量」；语言/格式筛选也一并生效。

   **引文格式自动拆**：`吴国盛. 技术哲学讲演录. 北京: 中国人民大学出版社, 2008.` 这种一行三段的参考文献，程序会拆成 书名=技术哲学讲演录 / 作者=吴国盛 / 出版社=中国人民大学出版社；`[M]`、出版地、年份、页码都会剥掉。识别结果仍是三列表格，双击可改。

   **自动分批**：单次投喂超过 4 张图或 8000 字时，会自动拆成多批分别识别再合并去重，进度条按「第几批」折算，思考面板里会插批次分隔线。

   **搜索式可选**：「搜索用」下拉有 `书名` / `书名+作者`（默认）/ `书名+作者+出版社`；默认用「书名 + 第一作者」拼一串，命中率比整行带副标题高得多。选中若干行则只搜这些，不选则全搜。

5. **投喂方式有三种**：拖文件进窗口（`windnd` 挂钩 `WM_DROPFILES`，文件夹也支持，只取图片扩展名）、`Ctrl+V` 粘贴剪贴板里的截图或文件、或「选择图片…」走对话框。

6. **思考过程实时可见**：思考型模型（deepseek-reasoner / deepseek-flash 等）的 `reasoning_content` 会流式滚在「模型思考」面板里，正文与思考分开显示。

7. **进度条是真进度**：流式解析 SSE，阶段推进（请求 5% → 输出 40~88% → 解析 88% → 完成 100%），旁边显示百分比与当前阶段。"

8. **思考型模型的坑已处理**：思考同样消耗 `max_tokens`。上限给小了，思考吃满配额，`content` 为空且 `finish_reason=length`，界面会提示「正文为空/被截断」并**自动把上限从 4096 提到 8192 重试**；仍为空时再从思考文本里兜底抠 JSON。



**为什么这样设计**：模型只负责“认书名”，不负责改写书名——搜索仍然用书名原文去 Z-Library 检索，

避免模型把书名润色成搜不到的样子；识别结果可编辑，也是为了防止 OCR/模型出错时你没法纠正。



**模型怎么选**（地址填对应厂商，模型名可直接下拉选）



| 场景 | 推荐 | 说明 |

| --- | --- | --- |

| 拍书封 / 书架 / 目录页（要视觉） | `qwen-vl-max`、`gpt-4o`、`glm-4v-plus`、`gemini-2.0-flash` | 中文书封识别 `qwen-vl-max`、`glm-4v-plus` 效果好且便宜；`gpt-4o` 最稳但贵；`gemini-2.0-flash` 长上下文 + 便宜，适合整页目录 |

| 纯文本 / 参考文献列表 | `deepseek-chat`、`deepseek-flash`、`qwen-plus` | 便宜快；`deepseek-flash` 是思考型，程序已处理思考吃 token 的问题 |

| 要“想清楚再给结果” | `deepseek-reasoner` | 思考过程会显示在面板里，但更慢更贵 |



篇幅不是硬限制：程序按 4 图 / 8000 字自动分批，投 20 张图也只是多跑几轮。



**出错时的提示**（窗口会弹框并写日志）：`401` Key 无效、`404` 地址不对、`413` 图片太大、

`429` 限流或余额不足、非视觉模型发图片通常会返回 `400` 并提示不支持 image 内容。



## 人机验证（Cloudflare 挑战）



先分清三种“连不上”，别都当成验证码：



| 现象 | 真正原因 | 处理 |

| --- | --- | --- |

| 日志写 `跳过 xxx · DNS 解析失败` | 域名被污染／本机断网／DNS 服务不可用 | 换 DNS（如 223.5.5.5 / 1.1.1.1）、开代理、换镜像 |

| 日志写 `跳过 xxx · 连接超时 / 连接被拒` | 端口不通、代理没启动、链路被干扰 | 检查代理端口；或换节点 |

| 日志写 `跳过 xxx · 要求人机验证（Cloudflare 挑战页）` | 真·人机验证：HTTP 403 + `cf-mitigated: challenge` 或 “Just a moment…” 页面 | 见下面三招 |



**真遇到挑战时的三招（按成本从低到高）**



1. **粘贴浏览器 Cookie（最省事，程序已内置）**

   浏览器里登录 Z-Library（网页能正常打开即可）→ F12 → Network → 任意 `eapi` 请求 →

   复制 `Cookie` 整串 → 程序里点「粘贴 Cookie」粘进去。

   程序会自动挑出 `remix_userid` / `remix_userkey`，并把 `cf_clearance` 等原样带到每个请求，

   等于复用你浏览器已经通过的验证。

2. **换代理节点**：挑战基本按 IP 信誉判定，机房 IP 更容易被挑战；住宅/移动 IP 通常直接放过。

   程序「代理」栏支持 `http://127.0.0.1:7897` 这类本地代理。

3. **换镜像 / 等一会儿**：几个镜像的防护策略不同，`lexlib.tw`、`librella.tw`、`bookabooki.fi`、

   `lexlib.fi` 通常比 `z-library.sk` 松；挑战也常是时限性的，几分钟后自己消失。



> 补充：eAPI 本身**没有图形验证码**，登录态是 cookie（`remix_userid`+`remix_userkey`）。

> 所以出现“人机验证”一定发生在**网络层**（Cloudflare 前置），不在账号层，换号没用。



「镜像体检」按钮会把 5 个候选域名逐个探活，直接告诉你每个是 DNS 失败、超时、TLS 失败、

挑战页还是 5xx——一次点击就能定位是哪一类问题，且不消耗下载额度。



## 日志



日志**双份**：界面底部一份（会滚走），文件一份（排查依据）。



- 文件位置：`ZlibStandalone\logs\app.log`（程序目录不可写时退到 `%TEMP%\zlib-app-logs\app.log`）

- 界面左下角「打开日志」按钮（在窗口内、与左边缘对齐）会**直接用记事本打开日志文本**

- 单文件滚动 2 MB，保留 5 份（`app.log.1` … `app.log.5`），不会无限涨

- 记录内容：启动环境、每次目录自检的结果与原因、登录/换域名过程、搜索条数、每本书的开始与完成、

  失败时的完整异常堆栈（含 errno / WinError）



出问题先看这三行：`保存目录=...`、`目录自检未通过 · ...`、最后一条 `[ERROR]`。



## 保存目录与自动回退



下载前程序会先做**可写自检**（建目录 → 写探针文件 → 删掉），因为这个顺序很关键：

真正扣额度的是「取直链」那一步，如果目录写不进去却不先检查，就变成**额度扣了、文件没落地**。



自检失败时按优先级自动换目录，并把每一条失败原因写进日志：



1. 你在「保存到」里填的目录

2. `%USERPROFILE%\Documents\ZLibrary`

3. `%USERPROFILE%\ZLibrary`

4. `<程序目录>\downloads`



全都不行就在界面弹窗提示，不会再白扣额度。



## 常见报错对照



| 界面提示 | 原因 / 处理 |

| `登录失败：Incorrect email or password` | 密码错或该邮箱在 Z-Library 还没注册 |

| `当前 IP 被 Z-Library 限流（#ipd3）` | 登录端点风控。勾「用 Cookie 凭证登录」走 profile 验证，或在「代理」填 `http://127.0.0.1:7897` 换节点 |

| `跳过 xxx（不可达 / 人机验证）` | 该镜像挂了或被 DNS 污染，程序会自动换下一个，看到这类日志不用管 |

| `今日 10 本额度已用完，约 19 小时 43 分钟后重置（Z-Library 原文：...）` | 当天额度到顶。**不是某本书或某个下载地址坏了**——服务端对每本书都返回 `allowDownload:false`，所以整批都失败。等重置，或换账号 |

| `服务器瞬时故障（HTTP 500，已重试 2 次）` | 镜像抽风，程序已自动重试两次，过一会儿再搜一次即可 |

| `保存目录「X」不可写（拒绝访问。）` | 该目录被权限策略或安全软件挡住（受控文件夹访问、杀软文档保护等）。换目录，或让程序自动回退；原因看 `logs\app.log` |

| `模型没有返回内容` / `正文为空/被截断` | 思考型模型把 `max_tokens` 用在思考上了。程序已自动提高上限重试；仍失败就减少一次投喂的文字/图片数量，或换非思考模型（如 `gpt-4o-mini`） |

| `直链返回的不是文件（可能已过期）` | 直链有时效，重试一次即可 |



## 命令行用法（cli.py）



需要 Python 3.9+ 和 `requests`：



```bat

pip install requests

python app.py                       :: 图形界面

python cli.py status  --id 12345678 --key <remix_userkey>

python cli.py search  --email you@x.com --password *** "Dante" --limit 10 --ext pdf

python cli.py download --email you@x.com --password *** "Dante" --index 0 --dir .\books

python cli.py domains               :: 只探活镜像

```



文件分工：



```

app.py           主界面（线程 + 队列，所有 Tk 操作都在主线程）

scan_window.py   「识别书籍」独立窗口（非模态）

recognizer.py    OpenAI 兼容 API 调用 + 书名 JSON 解析

zlib_core.py     eAPI 客户端：登录/额度/搜索/直链/流式下载/域名探测

cli.py           命令行版，与 GUI 共用 zlib_core

icon.ico/png     程序图标

config.json      账号与偏好（密码 base64 混淆后存放）

ZlibStandalone/  打包好的独立软件（双击 exe 即用）

```



`config.json` 字段：`email`、`password`（`b64:` 前缀）、`remember`、`domain`、`proxy`、`save_dir`、

`last_query`、`lang_label`、`ext_label`、`limit`、`remix_userid`、`remix_userkey`。



## 打包细节



```powershell

# 在仓库根目录执行；脚本会把 PyInstaller 装到 .pylibs，不污染系统 Python

powershell -ExecutionPolicy Bypass -File .\build_exe.ps1 -Mode onedir

```



产物：`ZlibStandalone\ZlibStandalone.exe` + `_internal\`。



关于单文件版（`-Mode onefile`）：本机打成单文件后在解包阶段被安全软件拦住了

（`Failed to extract VCRUNTIME140.dll: Permission denied`，PyInstaller 引导器写临时 DLL 被拦），

所以交付用目录版——目录版不落地解包、启动也更快。若你机器上的杀软允许，`-Mode onefile`

会生成 `dist\ZlibStandalone.exe` 单文件，同样能用。



## 背景



网络协议层是 `OMSociety/astrbot_plugin_zlibrary_assistant`（MIT）中 `zlib_client.py` 的同步化重写：

端点、cookie 登录态、mojibake 修复、错误分类沿用原实现，传输层换成 `requests`，并补了

密码登录、域名探活、流式下载与进度回调。本项目仅用于教学与技术研究，请遵守 Z-Library

的服务条款与当地法律；下载内容仅限个人学习使用。




## 更新日志

### v2.2

- 新增**浏览器回退**：eAPI 被限流/返回非 JSON/域名不可用时，自动启用本机 Chrome 访问网页版完成登录、额度、搜索与原生下载（`zl_browser.py`，隐藏窗口 CDP，不弹浏览器窗口）
- 登录、刷新额度、搜索、下载四条链路均支持回退；浏览器结果与 eAPI 结果共用同一套列表/排队/进度/待下载逻辑
- 修复特定网络/热点环境下搜索报「Z-Library 返回了无法解析的内容」的问题

### v2.1

- 搜索与下载改为**双队列**，互不阻塞；新增「任务队列」窗口（调优先级 / 删除 / 暂停 / 停止）
- 右侧书目详情改为可滚动
- 修复下载后 `explorer.exe - Application Error (0xc0000142)`：改用 `SHOpenFolderAndSelectItems`
- 修复事件泵异常导致界面停止响应的问题（异常只记日志，循环继续）
- 搜索结果每轮自动回到顶部
- 「下载后自动打开文件夹」默认关闭

## 许可



MIT License，见 [LICENSE](LICENSE)。



`zlib_core.py` 的协议层移植自 [OMSociety/astrbot_plugin_zlibrary_assistant](https://github.com/OMSociety/astrbot_plugin_zlibrary_assistant)

中的 `zlib_client.py`（MIT），端点、Cookie 登录态、mojibake 修复与错误分类沿用原实现；

传输层改用 `requests`，并新增密码登录、镜像探活、流式下载与进度回调。



## 免责声明



本项目仅用于**技术学习与研究**：它不提供任何账号、镜像或内容，所有检索与下载都发生在

用户自己的 Z-Library 账号与网络环境下。请遵守 Z-Library 服务条款与当地法律，下载内容仅限

个人学习使用；因使用本工具产生的任何后果由使用者自行承担。仓库中不含任何账号、密钥或书籍文件。

## 特别鸣谢
Deepseek Harness的coding
