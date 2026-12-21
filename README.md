<div align="center">

<img src="assets/icon.png" width="140" alt="FirScan">

# FirScan

**macOS 上的信息泄露自查工具**

[![Platform](https://img.shields.io/badge/platform-macOS%20arm64-black)](https://github.com/Lucky7706/FirScan)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

基于 [Fir-Fetch](https://github.com/11firefly11/Fir-Fetch) 移植重构 · 原生 macOS 图形界面

</div>

---

## 这是什么

FirScan 通过搜索引擎语法（`site:` + `filetype:`）定位某个域名下公开的 PDF / Excel / HTML 文档，下载后解析其中的身份证号、学号、手机号、邮箱等敏感信息，自动分类归档。

**典型用途**：学校、企业自查自家站点有没有不小心把含学生/员工信息的表格挂到公网上。

原版 [Fir-Fetch](https://github.com/11firefly11/Fir-Fetch) 只提供 Windows 的 `.exe`。这个项目把它移植到 macOS，并修掉了一批平台相关的问题。

> ⚠️ **仅限授权范围内的安全测试与自查。** 扫描你不拥有、未获授权目标的系统可能违法。使用者自行承担全部责任。

---

## 界面

<img src="screenshots/main.png" width="820" alt="主界面">

<img src="screenshots/settings.png" width="620" alt="设置界面">

---

## 快速开始

### 方式一：下载 app（推荐）

从 [Releases](https://github.com/Lucky7706/FirScan/releases) 下载 `FirScan.app.zip`，解压后拖进「应用程序」文件夹。

首次打开会被 Gatekeeper 拦下（应用未签名），右键点击图标 → **打开** → 再点一次 **打开** 即可。之后就能正常双击启动。

> app 内置 Python 运行时和全部依赖，不需要装任何环境。仅支持 Apple Silicon（arm64）。

### 方式二：从源码运行

```bash
git clone https://github.com/Lucky7706/FirScan.git
cd FirScan
./run.sh
```

首次运行会自动创建虚拟环境并安装依赖（约 1-2 分钟），之后秒开。

需要 Python 3.10+ 且**带 tkinter**。Homebrew 的 Python 默认不带 Tk，如果 `run.sh` 提示找不到可用解释器：

```bash
brew install python-tk@3.12
```

---

## 使用

1. **目标** —— 输入域名（如 `example.edu.cn`），**也支持直接粘贴完整 URL**（会自动提取域名），或点「浏览文件」导入 `.txt`（每行一个域名）
   - **子域名会自动扩大到主域**（默认开）：输入 `my.sias.edu.cn` 会按 `sias.edu.cn` 扫描。因为搜索结果多落在兄弟子域（`www.`、`news.` 等）上，只按原样过滤会全被丢掉
2. **搜索页数** —— 每个关键词、每种文件类型各扫几页。默认 3 页
3. **搜索引擎** —— 默认「全部引擎」（搜狗 → 百度 → Yandex → Google → Bing 依次尝试），也可指定单个
4. **文件类型** —— 默认只扫 PDF + HTML。Excel 在公网上极罕见，少扫一类能把请求量降三分之一
5. **反爬绕过** —— 用 Scrapling 的 stealth 浏览器抓结果页，绕过百度等引擎的验证码
6. **人机验证时开浏览器** —— 默认开启。遇到验证码时弹出一个**可见的浏览器窗口**，让你手动过验证（最多等 3 分钟）
7. 点 **开始扫描**，日志实时滚动

### 遇到人机验证时怎么办

默认会在检测到验证码时**自动弹出一个浏览器窗口**（Chrome for Testing），页面就停在验证码那一步：

1. 在弹出的窗口里手动完成验证（拖滑块 / 点图片 / 点「我通过验证」）
2. 验证通过后页面变成正常搜索结果，程序会自动识别并继续扫描
3. 如果 180 秒内没完成，这个引擎会被记为失败，自动换下一个引擎

同时会发一条 macOS 系统通知提醒你（「FirScan 需要你处理人机验证」）。

日志里能看到：
```
🛑 [baidu] 触发人机验证 —— 正在打开浏览器窗口，请在弹出的窗口中手动完成验证（最多等 180 秒）
✅ [baidu] 人机验证通过，继续扫描
```

> 如果你不想被打断（比如挂着跑一晚上），把「人机验证时开浏览器」关掉即可 —— 那样遇到验证码就直接跳过换引擎。

### 搜索引擎：默认「全部引擎」

单靠一个引擎都不稳（会被封、语法会失效），所以默认走**多引擎聚合**：按 `搜狗 → 百度 → Yandex → Google → Bing` 的顺序试，**某个引擎拿到结果就跳到下一个关键词**，不再浪费请求。

任何引擎连续失败 2 次就本次扫描弃用，避免在已经被封的引擎上耗时间。

2026 年 12 月于中国大陆直连环境的实测结果：

| 引擎 | `site:` 语法 | 反爬 | 说明 |
|---|---|---|---|
| **搜狗** | ❌ 不支持 | 低 | 国内可用，把域名当普通关键词效果很好 |
| **百度** | ✅ 正常 | 高（封得快） | 国内首选，但要控频 |
| **Yandex** | ✅ 正常 | 低 | 国内可访问，结果偏俄语区 |
| **Google** | ✅ 正常 | 中（IP 限流） | 质量最好，**国内需代理** |
| **Bing** | ❌ 已失效 | 无 | 自动降级为「域名当关键词」 |

> **重要**：Bing 从 2025 年起废弃了 `site:` 语法，连 `site:example.com` 都返回无关结果 —— 这是原版 Fir-Fetch 失效的根本原因。搜狗同样不支持 `site:`，但它把域名当普通关键词搜索的效果反而很好。

**实测效果**：在无代理的国内直连环境下，「全部引擎」模式成功完成了对 `sias.edu.cn` 的扫描 —— 下载 18 个文件，其中包含真实的 PDF 公示名单：

```
郑州大学西亚斯国际学院 2020 年省级优秀毕业生拟推荐名单.pdf
关于开展2025-2026学年在校奖学金及入学奖学金年度评审....html
```

如果扫完是 0 结果，先看日志里有没有「返回了反爬验证页」—— 那说明出口 IP 被标记了，换代理或等一段时间。

### 关于百度封禁（实测数据）

百度对高频请求的容忍度非常低。实测一个域名扫 6 关键词 × 3 类型 = 18 次请求，前 1-2 次能成功，之后**连续 15 次以上全部被拦**，且封禁会持续一段时间。

因此本版做了三件事：

- **默认只扫 PDF + HTML**（请求量从 18 降到 12）
- **百度请求间隔 8-15 秒**（Google 是 1.5-3 秒）
- **连续被拦时指数退避**（4s × 次数，上限 30s）

即便这样，一次完整扫描仍可能中途被封。**最稳的做法是配代理** —— 用国内 IP 跑百度，或干净的境外 IP 跑 Google。

结果会按类型自动归档：

```
~/Desktop/firscan/
├── downloads/<域名>/          # 原始下载的临时文件（分析完就移走）
└── sensitive_files/<域名>/
    ├── 身份证/
    ├── 学号/
    ├── 手机号和邮箱/
    └── 未命中/                 # 扫过但没检出敏感信息的文件（保留，方便回看）
```

扫描结束会输出一份完整报告，列出每个命中文件的标题、URL 和检出详情。

### 关键词调优

点「设置」可以改四组词，改完自动存到 `~/.config/firscan/settings.json`，下次启动自动加载。

| 分组 | 作用 | 建议 |
|---|---|---|
| 搜索关键词 | 拼进 `intext:"..."` 的搜索词 | 教育行业加「拟录取」「推免」「复试」；企业加「员工」「花名册」 |
| 标题黑名单 | 命中即跳过 | 默认已过滤招聘、采购、招标等噪音 |
| 标题白名单 | 标题含这些词则通过 | 决定哪些结果值得下载 |
| 内容关键词 | 判断摘要相关性 | 敏感词 + 通用词两档，控制召回率 |

---

## 检测能力

| 模块 | 说明 |
|---|---|
| **身份证号** | 完整 18 位（含校验位验证）+ 后 6 位；支持表格列和正文上下文两种模式 |
| **学号** | 表格列识别，以及「姓名 + 学号」文本模式匹配 |
| **联系方式** | 手机号 / 邮箱，支持「姓名: 联系方式」组合提取（可选，默认关闭） |
| **PDF 解析** | pdfplumber 提取表格和纯文本，最多前 10 页 |
| **Excel 解析** | `.xls` / `.xlsx`，多 Sheet，自动定位表头行 |
| **HTML 解析** | Pandas 表格优先，失败降级到 BeautifulSoup 全文正则 |

稳定性方面：MD5 内容去重（同一文件不同 URL 只处理一次）、SSL 证书失败自动降级、25 并发上限、网络重试。

---

## 相比原版改了什么

原版是单文件 tkinter 程序，在 macOS 上跑不起来，卡在四处平台绑定：

| 问题 | 原版 | FirScan |
|---|---|---|
| 浏览器内核 | `launch(channel="msedge")` 硬编码 Edge | 自动探测 Chrome → Edge → 内置 Chromium，界面可手动选 |
| 字体 | `Microsoft YaHei UI` / `Courier New` | `PingFang SC` / `Menlo` |
| 结果目录 | 固定 `~/Desktop/sfz_scan` | `~/Desktop/firscan`，桌面缺失时回落 `~/FirScan-Results` |
| 依赖安装 | `playwright install-deps msedge` | macOS 不需要 install-deps，改为装 chromium |

### 搜索链路的三个真 bug（原版同样存在）

这三个是实际用起来「什么都搜不到」的根因：

| 问题 | 原版行为 | 修复 |
|---|---|---|
| **目标未规范化** | 粘贴完整 URL（`https://x.edu.cn/a/b.html#/`）会被原样塞进 `site:`，语法直接失效 | 自动提取裸域名，支持完整 URL / 带端口 / 带 `#/` 路由 |
| **`site:` 语法失效** | 死磕 Bing，而 Bing 已废弃 `site:` | 默认改 Google，可选百度；Bing 自动降级为「域名当关键词」 |
| **域名过滤可被伪造** | `netloc.endswith(domain)` 让 `evil-sias.edu.cn` 通过检查 | 改为 `host == domain or host.endswith('.' + domain)` |
| **学号误报** | 「姓名+长数字」正则把 `公网安备 41018402000137`（ICP 备案号）当成学号 | 加备案号/电话/版权等上下文黑名单，并排除 13 位以上 4101 开头的备案号 |

另外加了 **Scrapling 反爬绕过**（持久化浏览器 profile + stealth 指纹），并在返回页命中验证码时明确报错，而不是静默返回 0 结果。

### 顺手修的体验问题

- **配置持久化** —— 关键词和黑白名单落盘，原版关掉就丢，每次重填
- **txt 编码容错** —— 依次尝试 UTF-8 / UTF-8-BOM / GBK。原版只认 UTF-8，Windows 记事本存的域名文件会直接崩
- **窗口自适应** —— 按屏幕尺寸选大小并居中。原版固定 1440×900，小屏会跑出屏幕外
- **深色滚动条** —— macOS 原生 `tk.Scrollbar` 是系统 Aqua 渲染，`configure(background=...)` 被直接忽略，深色界面上是一条刺眼白条，换成 ttkbootstrap 的 `secondary-round`
- **Cmd+Q 退出确认** —— 扫描中退出会提示

扫描逻辑本身（解析器、正则、过滤规则、并发模型）保持原样，没有改动。

---

## 项目结构

```
FirScan/
├── firscan.py            # 主程序（单文件，约 1200 行）
├── run.sh                # 源码启动器，自动建 venv
├── requirements.txt
├── assets/
│   ├── icon.png          # 1024×1024
│   └── FirScan.icns      # macOS 图标
└── screenshots/
```

---

## 自己打包 .app

```bash
pip install pyinstaller
pyinstaller --noconfirm --clean --windowed \
  --name "FirScan" \
  --icon assets/FirScan.icns \
  --osx-bundle-identifier "com.le7.firscan" \
  --collect-all ttkbootstrap --collect-all pdfplumber --collect-all scrapling \
  --collect-all browserforge --collect-all camoufox --collect-all patchright \
  --hidden-import lxml._elementpath --hidden-import html5lib \
  --hidden-import openpyxl --hidden-import xlrd --hidden-import bs4 --hidden-import curl_cffi \
  firscan.py
```

产物在 `dist/FirScan.app`，约 320MB（主要是 Python 运行时 + pandas + lxml + 浏览器驱动）。

### 打包后一定要自检

Scrapling 这条链路在 PyInstaller 下很容易打包不全，症状是**运行期所有引擎都报 `No headers based on this input can be generated`**。所以提供了自检模式：

```bash
./dist/FirScan.app/Contents/MacOS/FirScan --selftest
```

正常输出应该是全部 `[OK]`。踩过的三个坑（都已修好，但重打包时别漏参数）：

| 坑 | 症状 | 解法 |
|---|---|---|
| `browserforge/data/*.json` 没打进去 | `No headers based on this input can be generated` | `--collect-all browserforge` |
| 只打包了 `playwright`，漏了 `patchright` | `No such file or directory: .../patchright/driver/node` | `--collect-all patchright`（Scrapling 底层用的是 patchright） |
| 打包后浏览器内核路径算错 | `Executable doesn't exist at .../FirScan.app/Contents/Resources/patchright/...` | 代码里 `fix_frozen_browser_path()` 已处理，启动时指回 `~/Library/Caches/ms-playwright` |

---

## 已知限制

- **仅 arm64** —— 在 Intel Mac 上需要用源码运行，或在 Intel 机器上重新打包
- **未签名** —— 没有 Apple 开发者证书，首次打开需右键绕过 Gatekeeper
- **Bing 反爬** —— 搜索量过大时会触发人机验证，日志显示「未找到任何结果」，换代理或等一会儿再试
- **不支持扫描件 PDF** —— 没有集成 OCR，图片型 PDF 提取不出文字

---

## 致谢

本项目基于 [firefly](https://github.com/11firefly11) 的 [Fir-Fetch](https://github.com/11firefly11/Fir-Fetch) 移植重构，扫描逻辑来自原项目，遵循 MIT 协议。

## License

[MIT](LICENSE)
