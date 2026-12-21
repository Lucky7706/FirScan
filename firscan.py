#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FirScan · macOS 版
===================
基于开源项目 Fir-Fetch 移植与重构（Windows 单文件 tkinter/ttkbootstrap 工具）。
原项目：https://github.com/11firefly11/Fir-Fetch （MIT License, by firefly）

本移植版在保持原有扫描逻辑完全不变的前提下，做了以下 macOS 适配：
  1. 浏览器内核：原版硬编码 Playwright 的 msedge 通道（Windows 专属），
     改为自动探测 Chrome → Edge → 内置 Chromium，并可在界面上手动选择。
  2. 字体：Microsoft YaHei UI / Courier New → PingFang SC / Menlo。
  3. 结果目录：Desktop 不存在时自动回落到 ~/FirScan-Results。
  4. Playwright 依赖安装：macOS 不需要 install-deps，改为 install chromium。
  5. Retina 缩放、Cmd+Q 退出、窗口置顶等 macOS 交互细节。
  6. 配置持久化：关键词与黑/白名单保存到 ~/.config/firscan/settings.json，
     下次启动自动加载（原版关掉就丢）。
  7. txt 目标文件编码容错：UTF-8 / UTF-8-BOM / GBK 依次尝试。

仅用于授权的安全测试与信息泄露自查。
"""

import asyncio
import hashlib
import json
import logging
import os
import platform
import queue
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pandas as pd
import pdfplumber
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright, Error as PlaywrightError

try:
    import lxml  # noqa: F401
except ImportError:
    print("警告: HTML 解析库 'lxml' 未找到。请运行 'pip install lxml'。")

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext

import ttkbootstrap as ttk
from ttkbootstrap.constants import *

# ============================================================================
# ==                        平台兼容层 (macOS PORT)                          ==
# ============================================================================

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

APP_NAME = "FirScan"
APP_VERSION = "1.0"

# --- 字体 ---
if IS_MAC:
    FONT_UI = "PingFang SC"
    FONT_MONO = "Menlo"
elif IS_WIN:
    FONT_UI = "Microsoft YaHei UI"
    FONT_MONO = "Courier New"
else:
    FONT_UI = "Noto Sans CJK SC"
    FONT_MONO = "DejaVu Sans Mono"

# --- 配置持久化 ---
CONFIG_DIR = Path.home() / ".config" / "firscan"
CONFIG_FILE = CONFIG_DIR / "settings.json"


def resolve_base_dir() -> Path:
    """结果根目录：优先桌面，macOS 上桌面缺失时回落到 ~/FirScan-Results。"""
    desktop = Path.home() / "Desktop"
    if desktop.is_dir():
        return desktop / "firscan"
    return Path.home() / "FirScan-Results"


BASE_DIR = resolve_base_dir()
RESULTS_ROOT = BASE_DIR / "sensitive_files"


def open_path_in_file_manager(path: Path) -> None:
    if IS_WIN:
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif IS_MAC:
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


# --- 浏览器内核探测 ---
# 原版：p.chromium.launch(channel="msedge")  ← Windows 专属
BROWSER_CHOICES = [
    ("自动选择", "auto"),
    ("Google Chrome", "chrome"),
    ("Microsoft Edge", "msedge"),
    ("内置 Chromium", "chromium"),
]


def _channel_installed(channel: str) -> bool:
    """判断 Playwright 的某个 channel 在本机是否可用（不启动浏览器）。"""
    if channel == "chromium":
        return True  # 内置 chromium 由 playwright 自己管理
    if IS_MAC:
        paths = {
            "chrome": ["/Applications/Google Chrome.app"],
            "msedge": ["/Applications/Microsoft Edge.app"],
        }.get(channel, [])
    elif IS_WIN:
        paths = {
            "chrome": [
                os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
                os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
                os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
            ],
            "msedge": [
                os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
                os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
            ],
        }.get(channel, [])
    else:
        paths = {
            "chrome": ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable"],
            "msedge": ["/usr/bin/microsoft-edge"],
        }.get(channel, [])
    return any(Path(p).exists() for p in paths)


def resolve_browser_preference(pref: str) -> list:
    """返回候选 channel 列表，按优先级排列。'auto' 时自动挑一个装了的。"""
    if pref and pref != "auto":
        return [pref]
    order = ["chrome", "msedge", "chromium"]
    available = [c for c in order if _channel_installed(c)]
    return available or ["chromium"]


# ============================================================================
# ==                        CORE SCANNING LOGIC                              ==
# ============================================================================

logger = logging.getLogger(__name__)

# --- 默认值，可被设置界面覆盖，并持久化到 ~/.config/firscan/settings.json ---
SEARCH_KEYWORDS = ["身份证", "奖学金", "公示", "名单", "学号", "联系方式"]
BLACKLIST = ["课表", "选课", "培养方案", "招聘", "引进", "聘用", "应聘", "面试",
             "采购", "招标", "中标", "预算", "决算", "项目", "会议", "供应商", "教材",
             "统一身份认证平台", "智慧校园", "登录"]

TITLE_FILTER_KEYWORDS = ["奖学金", "助学金", "名单", "公示", "评审表", "毕业生", "拟录取", "联系", "通讯录"]
SENSITIVE_KEYWORDS = {"学号", "身份证", "手机", "邮箱"}
GENERAL_KEYWORDS = {"名单", "信息", "表", "公示", "通讯录"}

CHINESE_NAME_REGEX = re.compile(r'[\u4e00-\u9fa5]{2,4}')
ID_LIKE_NUMBER_REGEX = re.compile(r'(?<!\d)(?!\d{11}(?!\d))\d{8,}(?!\d)')


def load_settings() -> None:
    """从磁盘恢复用户自定义关键词。"""
    global SEARCH_KEYWORDS, BLACKLIST, TITLE_FILTER_KEYWORDS, SENSITIVE_KEYWORDS, GENERAL_KEYWORDS
    if not CONFIG_FILE.exists():
        return
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取配置文件失败，使用默认设置: {e}")
        return
    if isinstance(data.get("search_keywords"), list):
        SEARCH_KEYWORDS = [str(x) for x in data["search_keywords"] if str(x).strip()]
    if isinstance(data.get("blacklist"), list):
        BLACKLIST = [str(x) for x in data["blacklist"] if str(x).strip()]
    if isinstance(data.get("title_filter"), list):
        TITLE_FILTER_KEYWORDS = [str(x) for x in data["title_filter"] if str(x).strip()]
    if isinstance(data.get("sensitive_keywords"), list):
        SENSITIVE_KEYWORDS = {str(x) for x in data["sensitive_keywords"] if str(x).strip()}
    if isinstance(data.get("general_keywords"), list):
        GENERAL_KEYWORDS = {str(x) for x in data["general_keywords"] if str(x).strip()}


def save_settings_to_disk() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "search_keywords": SEARCH_KEYWORDS,
        "blacklist": BLACKLIST,
        "title_filter": TITLE_FILTER_KEYWORDS,
        "sensitive_keywords": sorted(SENSITIVE_KEYWORDS),
        "general_keywords": sorted(GENERAL_KEYWORDS),
    }
    CONFIG_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


# --- 深色文本框统一样式 ---
TEXT_BG = "#1C2833"
TEXT_FG = "#ECF0F1"
SCROLL_BG = "#33475B"
SCROLL_TROUGH = "#1C2833"
SCROLL_ACTIVE = "#4A6A8A"


def make_dark_text(master, font, height=None, **kwargs):
    """ScrolledText，但把滚动条换成 ttkbootstrap 的深色样式。

    macOS 原生 tk.Scrollbar 走的是系统 Aqua 渲染，configure(background=...) 会被
    直接忽略，在深色界面上就是一条刺眼的白条。这里把 ScrolledText 自带的
    tk.Scrollbar 换成 ttk.Scrollbar(bootstyle="secondary-round")。
    """
    opts = dict(
        relief="flat", borderwidth=0, highlightthickness=0,
        bg=TEXT_BG, fg=TEXT_FG, insertbackground=TEXT_FG,
        selectbackground="#2E5A88", selectforeground="white",
        font=font,
    )
    if height is not None:
        opts["height"] = height
    opts.update(kwargs)
    widget = scrolledtext.ScrolledText(master, **opts)

    try:
        old_bar = widget.vbar
        pack_info = old_bar.pack_info()
        old_bar.destroy()
        new_bar = ttk.Scrollbar(widget, orient="vertical", bootstyle="secondary-round",
                                command=widget.yview)
        new_bar.pack(side=pack_info.get("side", "right"), fill=pack_info.get("fill", "y"))
        widget.configure(yscrollcommand=new_bar.set)
        widget.vbar = new_bar
    except Exception:  # noqa: BLE001
        pass
    return widget


def normalize_domain(raw: str) -> str:
    """把用户输入的目标统一规范化成裸域名。

    支持粘贴完整 URL、带路径、带 #/ 路由、带端口、带协议头：
        https://my.sias.edu.cn/portal-pc/pc/sias/index.html#/  ->  my.sias.edu.cn
        http://Example.EDU.cn:8080/a/b                          ->  example.edu.cn
        my.sias.edu.cn                                          ->  my.sias.edu.cn

    原版直接拿用户输入拼 site: 语法并做 netloc.endswith() 判断，
    粘贴完整 URL 时搜索语法失效（site:https://... 无结果），
    且 endswith 判断会让 evil-my.sias.edu.cn 通过（域名伪造）。
    """
    s = (raw or "").strip()
    if not s:
        return ""

    # 去掉协议前缀（含 // 开头）
    s = re.sub(r'^[a-zA-Z][a-zA-Z0-9+.\-]*://', '', s)
    if s.startswith('//'):
        s = s[2:]

    # 截掉路径 / 查询 / 锚点
    for sep in ('/', '?', '#'):
        idx = s.find(sep)
        if idx != -1:
            s = s[:idx]

    # 去掉 userinfo 和端口
    if '@' in s:
        s = s.rsplit('@', 1)[1]
    s = re.sub(r':\d+$', '', s)

    return s.strip().strip('.').lower()


def host_matches_domain(host: str, domain: str) -> bool:
    """判断 host 是否属于 domain（含子域名），且不会误判伪造域名。

    my.sias.edu.cn  -> sias.edu.cn        True
    sias.edu.cn     -> sias.edu.cn        True
    evil-sias.edu.cn -> sias.edu.cn       False   （原版 endswith 会误判为 True）
    """
    host = (host or "").lower().strip('.')
    domain = (domain or "").lower().strip('.')
    if not host or not domain:
        return False
    return host == domain or host.endswith('.' + domain)


# 常见二级公共后缀（近似 eTLD+1 用，不依赖外部库）
_MULTI_LABEL_SUFFIXES = {
    "edu.cn", "com.cn", "gov.cn", "org.cn", "net.cn", "ac.cn", "mil.cn",
    "com.hk", "edu.hk", "gov.hk", "org.hk", "net.hk", "edu.mo",
    "com.tw", "edu.tw", "gov.tw", "org.tw", "net.tw",
    "co.uk", "ac.uk", "gov.uk", "org.uk",
    "co.jp", "ne.jp", "or.jp", "ac.jp", "go.jp",
    "com.au", "edu.au", "gov.au", "org.au",
    "com.sg", "edu.sg", "gov.sg", "org.sg",
    "com.br", "com.mx", "co.kr", "or.kr", "go.kr", "ac.kr",
    "com.my", "edu.my", "gov.my",
}


def registrable_domain(host: str) -> str:
    """把子域名归约到主域名（近似 eTLD+1）。

    搜索结果往往落在兄弟子域上（搜 my.sias.edu.cn 会返回 www.sias.edu.cn），
    所以用户输入子域名时需要能扩大到主域才搜得到。
    """
    host = (host or "").lower().strip('.')
    if not host:
        return ""
    parts = host.split('.')
    if len(parts) <= 2:
        return host
    if '.'.join(parts[-2:]) in _MULTI_LABEL_SUFFIXES:
        return '.'.join(parts[-3:]) if len(parts) >= 3 else host
    return '.'.join(parts[-2:])


def check_title_is_relevant(title: str) -> bool:
    return any(keyword in title for keyword in TITLE_FILTER_KEYWORDS)


def check_content_is_relevant(snippet: str) -> bool:
    contains_sensitive = any(kw in snippet for kw in SENSITIVE_KEYWORDS)
    contains_general = any(kw in snippet for kw in GENERAL_KEYWORDS)
    contains_name = CHINESE_NAME_REGEX.search(snippet)
    contains_long_num = ID_LIKE_NUMBER_REGEX.search(snippet)

    if contains_sensitive and (contains_name or contains_long_num):
        return True
    if contains_general:
        return True
    if contains_name and contains_long_num:
        return True
    return False


_ID_CARD_PATTERN = r'[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx]'
PDF_ID_CARD_CONTEXT_REGEX = re.compile(r'(?:居民身份证号|居民身份证|身份证号码|身份证号|身份证)\s*[:：]?\s*(' + _ID_CARD_PATTERN + r')')
ID_CARD_FORMAT_REGEX = re.compile(r'^' + _ID_CARD_PATTERN + r'$')
ID_LAST6_REGEX = re.compile(r'^\d{5}[\dxX]$')
STUDENT_ID_FORMAT_REGEX = re.compile(r'^\d{4,20}$')
PDF_STUDENT_ID_CONTEXT_REGEX = re.compile(r'(?:学号|学生证号)\s*[:：]?\s*(\d{4,20})')
PDF_NAME_STUDENT_ID_REGEX = re.compile(r'([\u4e00-\u9fa5]{2,4})\s+(\d{8,20})')
PHONE_REGEX = re.compile(r'1[3-9]\d{9}')
EMAIL_REGEX = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b')
NAME_PHONE_REGEX = re.compile(r'([\u4e00-\u9fa5]{2,4})\s*[:：]?\s*(1[3-9]\d{9})')
NAME_EMAIL_REGEX = re.compile(r'([\u4e00-\u9fa5]{2,4})\s*[:：]?\s*([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,})')

MIN_FILE_SIZE = 256
MAX_PDF_PAGES = 10
MAX_XLS_SHEETS = 4
HEADER_RANGE = 5
ID_HEADERS = {"身份证", "身份证号", "身份证号码", "居民身份证", "居民身份证号"}
STUDENT_ID_HEADERS = {"学号", "学生证号"}
PHONE_EMAIL_HEADERS = {"手机", "电话", "联系方式", "邮箱", "email", "e-mail"}
NAME_HEADERS = {"姓名", "联系人"}

MAX_CONCURRENT_TASKS = 25
semaphore = asyncio.Semaphore(MAX_CONCURRENT_TASKS)

domain_reports = {}
report_lock = threading.Lock()
ssl_failed_domains = set()


def is_valid_id_full(id_str: str) -> bool:
    if not isinstance(id_str, str) or not ID_CARD_FORMAT_REGEX.fullmatch(id_str):
        return False
    factors = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
    checksum_map = {0: '1', 1: '0', 2: 'X', 3: '9', 4: '8', 5: '7', 6: '6', 7: '5', 8: '4', 9: '3', 10: '2'}
    try:
        body = id_str[:-1]
        s = sum(int(a) * b for a, b in zip(body, factors))
        return id_str[-1].upper() == checksum_map[s % 11]
    except (ValueError, KeyError):
        return False


def is_valid_id_last6(id_str: str) -> bool:
    return isinstance(id_str, str) and bool(ID_LAST6_REGEX.fullmatch(id_str))


# 「姓名 + 长数字」模式里的假阳性来源：ICP 备案号、电话号码、邮编、组织机构代码等。
# 实测 sias.edu.cn 首页的「公网安备 41018402000137」会被误判成「姓名+学号」。
STUDENT_ID_CONTEXT_BLACKLIST = (
    "公网安备", "公安备案", "ICP", "icp", "备案号", "备号",
    "邮编", "邮政编码", "电话", "传真", "热线", "客服",
    "统一社会信用代码", "组织机构代码", "登记号", "许可证",
    "Copyright", "copyright", "版权",
)


def is_valid_student_id_format(id_str: str, context: str = "") -> bool:
    """校验学号格式。

    context 传入匹配到的前缀文字（如「公网安备」），用于排除备案号之类的噪声。
    """
    if not isinstance(id_str, str):
        return False
    if not STUDENT_ID_FORMAT_REGEX.fullmatch(id_str):
        return False
    if '*' in id_str:
        return False
    # 13 位以上且以 4101 开头的多为公安备案号，排除
    if len(id_str) >= 14 and id_str.startswith("4101"):
        return False
    if context and any(b in context for b in STUDENT_ID_CONTEXT_BLACKLIST):
        return False
    return True


def extract_pdf_ids(file_path: Path, collect_contacts: bool) -> tuple[dict, dict, dict, list]:
    full_ids, last6_ids, student_ids = {}, {}, {}
    phone_email_results = []
    try:
        with pdfplumber.open(file_path) as pdf:
            for page_num, page in enumerate(pdf.pages[:MAX_PDF_PAGES], 1):
                for table in page.extract_tables():
                    if not table or len(table) < 2:
                        continue
                    header = [str(cell).strip() if cell else "" for cell in table[0]]
                    id_cols = [i for i, col in enumerate(header) if any(h in col for h in ID_HEADERS)]
                    student_id_cols = [i for i, col in enumerate(header) if any(h in col for h in STUDENT_ID_HEADERS)]
                    for col_idx in id_cols:
                        for row in table[1:]:
                            if len(row) > col_idx and row[col_idx]:
                                cell = str(row[col_idx]).strip().split('.')[0]
                                if is_valid_id_full(cell):
                                    full_ids[f"第{page_num}页-表格"] = full_ids.get(f"第{page_num}页-表格", 0) + 1
                                elif len(cell) >= 6 and is_valid_id_last6(cell[-6:].upper()):
                                    last6_ids[f"第{page_num}页-表格"] = last6_ids.get(f"第{page_num}页-表格", 0) + 1
                    for col_idx in student_id_cols:
                        for row in table[1:]:
                            if len(row) > col_idx and row[col_idx]:
                                cell = str(row[col_idx]).strip().split('.')[0]
                                if is_valid_student_id_format(cell):
                                    student_ids[f"第{page_num}页-表格"] = student_ids.get(f"第{page_num}页-表格", 0) + 1
                    if collect_contacts:
                        name_cols = [i for i, col in enumerate(header) if any(h in col for h in NAME_HEADERS)]
                        phone_email_cols = [i for i, col in enumerate(header) if any(h in col for h in PHONE_EMAIL_HEADERS)]
                        if name_cols and phone_email_cols:
                            name_col_idx = name_cols[0]
                            for pe_col_idx in phone_email_cols:
                                for row in table[1:]:
                                    if len(row) > name_col_idx and len(row) > pe_col_idx and row[name_col_idx] and row[pe_col_idx]:
                                        name = str(row[name_col_idx]).strip()
                                        contact_info = str(row[pe_col_idx]).strip()
                                        if name and (PHONE_REGEX.search(contact_info) or EMAIL_REGEX.search(contact_info)):
                                            phone_email_results.append(f"{name}: {contact_info}")

                text = page.extract_text() or ""
                for match in PDF_ID_CARD_CONTEXT_REGEX.finditer(text):
                    if is_valid_id_full(match.group(1)):
                        full_ids[f"第{page_num}页-文本"] = full_ids.get(f"第{page_num}页-文本", 0) + 1
                for match in PDF_STUDENT_ID_CONTEXT_REGEX.finditer(text):
                    if is_valid_student_id_format(match.group(1)):
                        student_ids[f"第{page_num}页-文本"] = student_ids.get(f"第{page_num}页-文本", 0) + 1
                # 「姓名+学号」是纯格式猜测，只有在文档确实提到「学号」时才启用，
                # 否则会把页脚服务电话之类误判成学号（如 "常见问题 62600100"）。
                if "学号" in text or "学生证号" in text:
                    for match in PDF_NAME_STUDENT_ID_REGEX.finditer(text):
                        if is_valid_student_id_format(match.group(2), match.group(1)):
                            student_ids[f"第{page_num}页-文本(姓名+学号)"] = student_ids.get(f"第{page_num}页-文本(姓名+学号)", 0) + 1

                if collect_contacts:
                    for match in NAME_PHONE_REGEX.finditer(text):
                        phone_email_results.append(f"{match.group(1)}: {match.group(2)}")
                    for match in NAME_EMAIL_REGEX.finditer(text):
                        phone_email_results.append(f"{match.group(1)}: {match.group(2)}")
                    for phone in PHONE_REGEX.findall(text):
                        phone_email_results.append(f"单独手机号: {phone}")
                    for email in EMAIL_REGEX.findall(text):
                        phone_email_results.append(f"单独邮箱: {email}")
    except Exception as e:  # noqa: BLE001
        logger.error(f"PDF解析失败: {file_path.name} - {e}")
    return full_ids, last6_ids, student_ids, phone_email_results


def extract_xlsx_ids(file_path: Path, collect_contacts: bool) -> tuple[dict, dict, dict, bool]:
    full_ids, last6_ids, student_ids = {}, {}, {}
    has_phone_email = False
    try:
        with pd.ExcelFile(file_path) as xls:
            for sheet in xls.sheet_names[:MAX_XLS_SHEETS]:
                df = pd.read_excel(xls, sheet_name=sheet, header=None)
                if df.empty:
                    continue
                id_col, student_id_col, header_row = -1, -1, -1
                temp_student_id_col = -1
                for r in range(min(HEADER_RANGE, len(df))):
                    for c in range(len(df.columns)):
                        cell = str(df.iloc[r, c]).strip()
                        if id_col == -1 and any(h in cell for h in ID_HEADERS):
                            id_col = c
                        if temp_student_id_col == -1 and "学号" in cell:
                            temp_student_id_col = c
                        if collect_contacts and not has_phone_email and (
                            any(h in cell for h in PHONE_EMAIL_HEADERS) or any(h in cell for h in NAME_HEADERS)
                        ):
                            has_phone_email = True
                    if temp_student_id_col != -1:
                        student_id_col = temp_student_id_col
                        header_row = r
                        break
                if id_col != -1 and header_row == -1:
                    header_row = 0
                start_row = header_row + 1 if header_row != -1 else 0
                if id_col != -1:
                    for cell in df.iloc[start_row:, id_col].dropna():
                        cell_str = str(cell).strip().split('.')[0]
                        if is_valid_id_full(cell_str):
                            full_ids[sheet] = full_ids.get(sheet, 0) + 1
                        elif len(cell_str) >= 6 and is_valid_id_last6(cell_str[-6:].upper()):
                            last6_ids[sheet] = last6_ids.get(sheet, 0) + 1
                if student_id_col != -1 and not student_ids:
                    for cell in df.iloc[start_row:, student_id_col].dropna():
                        cell_str = str(cell).strip().split('.')[0]
                        if cell_str.isdigit() and len(cell_str) >= 4:
                            student_ids['found'] = True
                            break
    except Exception as e:  # noqa: BLE001
        logger.error(f"Excel解析失败: {file_path.name} - {e}")
    return full_ids, last6_ids, student_ids, has_phone_email


def extract_html_ids(file_path: Path, collect_contacts: bool) -> tuple[dict, dict, dict, list]:
    full_ids, last6_ids, student_ids = {}, {}, {}
    phone_email_results = []

    # 优先级1：Pandas 结构化解析
    try:
        dfs = pd.read_html(str(file_path), encoding='utf-8', flavor='html5lib')
        for i, df in enumerate(dfs):
            if df.empty:
                continue
            sheet_name = f"表格-{i+1}"
            id_col, student_id_col, name_col, pe_col, header_row = -1, -1, -1, -1, -1
            for r in range(min(HEADER_RANGE, len(df))):
                for c_idx in range(len(df.columns)):
                    header_val = df.columns[c_idx]
                    content_val = df.iloc[r, c_idx]
                    cell_header = str(header_val) if header_val is not None else ""
                    cell_content = str(content_val) if pd.notna(content_val) else ""
                    cell = f"{cell_header} {cell_content}"

                    if any(h in cell for h in ID_HEADERS):
                        id_col = c_idx
                    if any(h in cell for h in STUDENT_ID_HEADERS):
                        student_id_col = c_idx
                    if collect_contacts:
                        if any(h in cell for h in NAME_HEADERS):
                            name_col = c_idx
                        if any(h in cell for h in PHONE_EMAIL_HEADERS):
                            pe_col = c_idx
                if any(c != -1 for c in [id_col, student_id_col, name_col, pe_col]):
                    header_row = r
                    break
            if header_row == -1:
                continue
            data_df = df.iloc[header_row + 1:]
            if id_col != -1:
                for cell in data_df.iloc[:, id_col].dropna():
                    cell_str = str(cell).strip().split('.')[0]
                    if is_valid_id_full(cell_str):
                        full_ids[sheet_name] = full_ids.get(sheet_name, 0) + 1
                    elif len(cell_str) >= 6 and is_valid_id_last6(cell_str[-6:].upper()):
                        last6_ids[sheet_name] = last6_ids.get(sheet_name, 0) + 1
            if student_id_col != -1:
                for cell in data_df.iloc[:, student_id_col].dropna():
                    cell_str = str(cell).strip().split('.')[0]
                    if is_valid_student_id_format(cell_str):
                        student_ids[sheet_name] = student_ids.get(sheet_name, 0) + 1
            if collect_contacts and name_col != -1 and pe_col != -1:
                for _, row in data_df.iterrows():
                    name = str(row.iloc[name_col]).strip()
                    contact = str(row.iloc[pe_col]).strip()
                    if name and contact and (PHONE_REGEX.search(contact) or EMAIL_REGEX.search(contact)):
                        phone_email_results.append(f"{name}: {contact}")
    except ValueError:
        logger.debug(f"在 {file_path.name} 中未找到HTML表格 (Pandas)，将尝试纯文本正则匹配。")
    except Exception as e:  # noqa: BLE001
        logger.error(f"Pandas HTML表格解析失败: {file_path.name} - {e}")

    # 优先级2：BeautifulSoup 纯文本正则
    if not student_ids:
        try:
            html_content = file_path.read_text(encoding='utf-8', errors='ignore')
            soup = BeautifulSoup(html_content, 'lxml')
            text = soup.get_text(separator=' ')

            for match in PDF_ID_CARD_CONTEXT_REGEX.finditer(text):
                if is_valid_id_full(match.group(1)):
                    full_ids["页面文本"] = full_ids.get("页面文本", 0) + 1
            for match in PDF_STUDENT_ID_CONTEXT_REGEX.finditer(text):
                if is_valid_student_id_format(match.group(1)):
                    student_ids["页面文本"] = student_ids.get("页面文本", 0) + 1

            # 「姓名+学号」是纯格式猜测，只有在页面确实提到「学号」时才启用，
            # 否则会把页脚服务电话误判成学号（如 "常见问题 62600100"）。
            if "学号" in text or "学生证号" in text:
                name_sid_matches = PDF_NAME_STUDENT_ID_REGEX.findall(text)
                valid_student_ids_from_regex = [sid for name, sid in name_sid_matches
                                                if is_valid_student_id_format(sid, name)]
                if valid_student_ids_from_regex:
                    student_ids["页面文本(姓名+学号)"] = student_ids.get("页面文本(姓名+学号)", 0) + len(valid_student_ids_from_regex)

            if collect_contacts:
                for match in NAME_PHONE_REGEX.finditer(text):
                    phone_email_results.append(f"{match.group(1)}: {match.group(2)}")
                for match in NAME_EMAIL_REGEX.finditer(text):
                    phone_email_results.append(f"{match.group(1)}: {match.group(2)}")
                for phone in PHONE_REGEX.findall(text):
                    phone_email_results.append(f"单独手机号: {phone}")
                for email in EMAIL_REGEX.findall(text):
                    phone_email_results.append(f"单独邮箱: {email}")
        except Exception as e:  # noqa: BLE001
            logger.error(f"HTML纯文本解析失败 (BeautifulSoup): {file_path.name} - {e}")

    return full_ids, last6_ids, student_ids, phone_email_results


def process_file(file_path: Path, title: str, url: str, domain: str, id_card_dir: Path,
                 student_id_dir: Path, phone_email_dir: Path, processed_phone_email: set,
                 collect_contacts: bool):
    full_ids, last6_ids, student_ids, has_phone_email_flag = {}, {}, {}, False
    phone_email_list = []
    suffix = file_path.suffix.lower()

    if suffix == '.pdf':
        full_ids, last6_ids, student_ids, phone_email_list = extract_pdf_ids(file_path, collect_contacts)
    elif suffix in ['.xlsx', '.xls']:
        full_ids, last6_ids, student_ids, has_phone_email_flag = extract_xlsx_ids(file_path, collect_contacts)
    elif suffix in ['.html', '.htm']:
        full_ids, last6_ids, student_ids, phone_email_list = extract_html_ids(file_path, collect_contacts)

    if phone_email_list:
        with report_lock:
            processed_phone_email.update(phone_email_list)

    details, report_type, target_dir = [], "", None
    is_sensitive = False

    if full_ids or last6_ids:
        report_type, target_dir = "身份证", id_card_dir
        if full_ids:
            details.append(f"完整身份证号: {'; '.join(f'{k}:{v}' for k, v in full_ids.items())}")
        if last6_ids:
            details.append(f"身份证后6位: {'; '.join(f'{k}:{v}' for k, v in last6_ids.items())}")
        is_sensitive = True
    elif student_ids:
        report_type, target_dir = "学号", student_id_dir
        details.append(f"检测到学号 (来源: {'; '.join(student_ids.keys())})")
        is_sensitive = True
    elif (has_phone_email_flag or phone_email_list) and collect_contacts:
        report_type, target_dir = "手机号和邮箱", phone_email_dir
        is_sensitive = True

    if is_sensitive and target_dir:
        details_str = '; '.join(details) if details else "检测到手机号/邮箱等联系方式"
        logger.warning(f"🚨 敏感文件({report_type}) [{domain}]: {file_path.name} → {details_str}")
        with report_lock:
            domain_reports[domain].append({"file": file_path.name, "title": title, "url": url,
                                           "type": report_type, "details": details_str})
        try:
            dst = target_dir / file_path.name
            if dst.exists():
                dst = target_dir / f"{file_path.stem}_{int(time.time())}{file_path.suffix}"
            file_path.rename(dst)
        except Exception as e:  # noqa: BLE001
            logger.error(f"移动敏感文件失败: {e}")
    else:
        logger.info(f"✅ 无敏感信息 [{domain}]: {file_path.name}")
        try:
            # 未命中的文件不删除，归档到同级「未命中」文件夹，方便回看排查
            miss_dir = id_card_dir.parent / "未命中"
            miss_dir.mkdir(parents=True, exist_ok=True)
            dst = miss_dir / file_path.name
            if dst.exists():
                dst = miss_dir / f"{file_path.stem}_{int(time.time())}{file_path.suffix}"
            file_path.rename(dst)
        except Exception as e:  # noqa: BLE001
            logger.error(f"归档未命中文件失败: {e}")


def sanitize_name(name: str) -> str:
    return re.sub(r'[\\/*?:"<>|]', '_', name).strip()[:150]


def check_blacklist(title: str, content: str) -> bool:
    return any(word.lower() in (title + ' ' + content).lower() for word in BLACKLIST)


async def download_and_analyze(url: str, title: str, domain: str, download_dir: Path,
                               id_card_dir: Path, student_id_dir: Path, phone_email_dir: Path,
                               file_counter_state: dict, processed_phone_email: set,
                               processed_content_hashes: set, collect_contacts: bool):
    async with semaphore:
        save_path = None

        parsed_url = urlparse(url)
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'Referer': f"{parsed_url.scheme}://{parsed_url.netloc}/"
        }

        with report_lock:
            verify_param = domain not in ssl_failed_domains
        for attempt in range(2):
            try:
                async with httpx.AsyncClient(verify=verify_param, follow_redirects=True, timeout=30) as client:
                    resp = await client.get(url, headers=headers)
                    resp.raise_for_status()

                content_hash = hashlib.md5(resp.content).hexdigest()
                with report_lock:
                    if content_hash in processed_content_hashes:
                        logger.info(f"🔄️ 文件内容重复 (不同URL), 跳过: {url}")
                        return
                    processed_content_hashes.add(content_hash)

                if len(resp.content) < MIN_FILE_SIZE:
                    logger.debug(f"文件过小，跳过: {url}")
                    return

                content_type = resp.headers.get('content-type', '').lower()
                url_path = Path(urlparse(str(resp.url)).path)
                ext = url_path.suffix.lower()
                final_ext = ""
                if 'html' in content_type or ext in ['.html', '.htm']:
                    final_ext = '.html'
                elif ext in ['.pdf', '.xlsx', '.xls']:
                    final_ext = ext
                elif 'excel' in content_type or 'spreadsheet' in content_type:
                    final_ext = '.xlsx'
                else:
                    logger.debug(f"非目标文件类型({ext if ext else content_type})，跳过: {url}")
                    return

                with report_lock:
                    save_name = f"{file_counter_state['count']} - {sanitize_name(title)}{final_ext}"
                    file_counter_state['count'] += 1
                save_path = download_dir / save_name
                save_path.write_bytes(resp.content)
                logger.info(f"HTTP下载成功 [{domain}]: {save_path.name}")
                break
            except httpx.ConnectError as e:
                if "CERTIFICATE_VERIFY_FAILED" in str(e) and verify_param:
                    logger.warning(f"🚨 域名 '{domain}' 首次SSL证书验证失败。该域名后续请求将自动禁用验证。")
                    with report_lock:
                        ssl_failed_domains.add(domain)
                    verify_param = False
                    continue
                else:
                    logger.error(f"下载时发生网络连接错误 ({attempt+1}/2): {url} - {e}")
                    break
            except httpx.HTTPStatusError as e:
                logger.error(f"下载时发生HTTP错误 ({attempt+1}/2): {url} - {e}")
                break
            except Exception as e:  # noqa: BLE001
                logger.error(f"下载时发生未知错误 ({attempt+1}/2): {url} - {e}")
                break

        if save_path and save_path.exists():
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, process_file, save_path, title, url, domain,
                id_card_dir, student_id_dir, phone_email_dir, processed_phone_email, collect_contacts
            )


# ============================================================================
# ==                          搜索引擎抽象层                                  ==
# ============================================================================
# 2026 年实测：
#   Bing   —— site: 语法已彻底失效（连 site:example.com 都返回无关结果），不可用
#   百度   —— site: 语法有效，但有反爬，需 StealthyFetcher 绕过
#   Google —— site: 语法有效，直连可用（国内网络可能需要代理）
# 因此默认引擎为 Google，百度作为备选，Bing 保留但标记为不推荐。

# 引擎能力实测（2026-12 于中国大陆直连环境）：
#   google  site: ✓  反爬 中（IP 限流）    需要代理
#   baidu   site: ✓  反爬 高（封得很快）   国内首选
#   sogou   site: ✗  反爬 低              国内可用，只认裸域名当关键词
#   yandex  site: ✓  反爬 低              国内可访问
#   bing    site: ✗  反爬 无              语法已废弃
ENGINE_CHOICES = [
    ("全部引擎（推荐）", "all"),
    ("Google", "google"),
    ("百度", "baidu"),
    ("搜狗", "sogou"),
    ("Yandex", "yandex"),
    ("Bing（语法已失效）", "bing"),
]

# 「全部引擎」模式下依次尝试的顺序：先国内可用的，再需要代理的
ENGINE_FALLBACK_ORDER = ["sogou", "baidu", "yandex", "google", "bing"]

# 默认只扫 PDF 和 HTML：
#   - 绝大多数含个人信息的公示表是 PDF，网页表格是 HTML
#   - xlsx 在公网上极其少见，却要额外消耗 1/3 的请求配额
#   - 百度对高频请求容忍度很低，减类型是最有效的降频手段
DEFAULT_FILE_TYPES = ("pdf", "html")
ALL_FILE_TYPES = ("pdf", "html", "xlsx")

# 每次请求之间的等待区间（秒），可按引擎调整
REQUEST_DELAY = (8.0, 15.0)
REQUEST_DELAY_FAST = (1.5, 3.0)

# 各引擎的 site: 语法是否还能正常工作
ENGINE_SITE_WORKS = {
    "google": True,
    "baidu": True,
    "yandex": True,
    "sogou": False,   # 实测传 site: 会返回 0 结果，只能把域名当普通关键词
    "bing": False,    # 语法已废弃
}

UA_DESKTOP = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def build_query(engine: str, domain: str, keyword: str, file_type: str) -> str:
    """构造搜索语句。

    site: 失效的引擎（Bing）改为把域名当普通关键词 —— 实测这样反而能搜到目标域。
    """
    if ENGINE_SITE_WORKS.get(engine, True):
        return f'site:{domain} intext:"{keyword}" filetype:{file_type}'
    # 降级：域名当普通关键词，靠 host 过滤兜底
    return f'{domain} "{keyword}" filetype:{file_type}'


def engine_search_url(engine: str, query: str, page_num: int) -> str:
    from urllib.parse import quote
    q = quote(query)
    if engine == "google":
        return f"https://www.google.com/search?q={q}&num=20&start={page_num * 10}"
    if engine == "baidu":
        return f"https://www.baidu.com/s?wd={q}&pn={page_num * 10}"
    if engine == "sogou":
        return f"https://www.sogou.com/web?query={q}&page={page_num + 1}"
    if engine == "yandex":
        return f"https://yandex.com/search/?text={q}&p={page_num}"
    # bing
    return f"https://www.bing.com/search?q={q}&first={page_num * 10 + 1}"


def engine_needs_proxy(engine: str) -> bool:
    """Google 在国内容易连不上，其余引擎国内可直连。"""
    return engine == "google"


async def fetch_search_page_playwright(page, engine: str, query: str, page_num: int):
    """用已有的 Playwright page 打开搜索结果页。"""
    url = engine_search_url(engine, query, page_num)
    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    await asyncio.sleep(random.uniform(2.0, 3.5))
    return page


BROWSER_PROFILE_DIR = CONFIG_DIR / "browser_profile"

# Scrapling 的持久化 profile 是「单实例」的：同一个 user_data_dir 不能被两个浏览器
# 进程同时打开（Chrome 会报 ProcessSingleton 错误）。扫描时 pdf/xlsx/html 三个
# worker 并发跑，因此这里用一把全局锁让 Scrapling 抓取串行化。
_SCRAPLING_LOCK = threading.Lock()

# 连续被反爬拦截的次数，用于触发退避
_blocked_streak = {"count": 0}

# 遇到人机验证时是否打开可见浏览器让用户手动通过（GUI 开关控制，默认开）
_manual_verify_enabled = True

# 手动验证最多等多久（秒）
MANUAL_VERIFY_TIMEOUT = 180


def _notify_user(title: str, body: str):
    """macOS 系统通知，提醒用户去浏览器窗口里过验证。"""
    if sys.platform == "darwin":
        try:
            subprocess.Popen(
                ["osascript", "-e",
                 f'display notification "{body}" with title "{title}" sound name "Glass"'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:  # noqa: BLE001
            pass


def _manual_verify_fetch(engine: str, url: str, proxy: str = ""):
    """打开可见浏览器窗口，让用户手动完成人机验证。

    通过验证后返回该次 Response（页面已经是正常结果页）；
    超时或未通过返回 None。
    """
    from scrapling.fetchers import StealthyFetcher

    state = {"passed": False}

    def _wait_action(page):
        """StealthyFetcher 在页面加载完后回调，这里循环等用户把验证过掉。"""
        deadline = time.time() + MANUAL_VERIFY_TIMEOUT
        while time.time() < deadline:
            try:
                page.wait_for_timeout(1500)
                body = page.inner_text("body") or ""
            except Exception:  # noqa: BLE001
                continue
            if body and not is_blocked_page(body):
                state["passed"] = True
                return

    kwargs = dict(
        headless=False,
        network_idle=True,
        timeout=MANUAL_VERIFY_TIMEOUT * 1000 + 30000,
        user_data_dir=str(BROWSER_PROFILE_DIR),
        retries=1,
        locale="zh-CN",
        wait=800,
        page_action=_wait_action,
    )
    if proxy:
        kwargs["proxy"] = proxy

    try:
        resp = StealthyFetcher.fetch(url, **kwargs)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[{engine}] 手动验证窗口异常: {str(e)[:120]}")
        return None
    return resp if state["passed"] else None


def fix_frozen_browser_path():
    """打包成 .app 后，patchright/playwright 会去 app 包内部找浏览器内核。

    但浏览器实际安装在 ~/Library/Caches/ms-playwright（或 PLAYWRIGHT_BROWSERS_PATH
    指定的位置）。这里显式指回去，否则会报
    "Executable doesn't exist at .../FirScan.app/Contents/Resources/patchright/...".
    """
    if not getattr(sys, "frozen", False):
        return
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return
    candidates = [
        Path.home() / "Library" / "Caches" / "ms-playwright",
        Path.home() / ".cache" / "ms-playwright",
    ]
    for c in candidates:
        if c.is_dir():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(c)
            return


def is_blocked_page(text: str) -> bool:
    """判断返回的是不是反爬验证页而不是真实结果。"""
    markers = (
        "安全验证", "验证码", "拖动滑块", "异常流量", "unusual traffic",
        "not a robot", "captcha", "人机验证", "确认这些请求是由您",
    )
    low = (text or "").lower()
    return any(m.lower() in low for m in markers)


def fetch_search_page_scrapling(engine: str, query: str, page_num: int, proxy: str = "",
                                headless: bool = True):
    """用 Scrapling 的 StealthyFetcher 抓搜索结果页。

    相比裸 Playwright，这里额外做了：
      - 持久化浏览器 profile（保留 Cookie / 指纹，显著降低被拦概率）
      - 自动重试
      - 失败时抛出明确异常，让上层记录「被反爬拦截」而不是静默 0 结果
    """
    from scrapling.fetchers import StealthyFetcher

    url = engine_search_url(engine, query, page_num)
    BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    kwargs = dict(
        headless=headless,
        network_idle=True,
        timeout=60000,
        user_data_dir=str(BROWSER_PROFILE_DIR),
        retries=2,
        retry_delay=3,
        locale="zh-CN",
        wait=2000,
    )
    if proxy:
        kwargs["proxy"] = proxy

    # 串行化：持久化 profile 不能被并发打开
    with _SCRAPLING_LOCK:
        # 连续被拦时先退避一会儿，别继续硬撞
        if _blocked_streak["count"] > 0:
            backoff = min(4 * _blocked_streak["count"], 30)
            time.sleep(backoff)
        resp = StealthyFetcher.fetch(url, **kwargs)

    text = resp.get_all_text() or ""
    if is_blocked_page(text):
        _blocked_streak["count"] += 1

        # 开了「人机验证时打开浏览器」→ 弹个可见窗口让用户自己过
        if _manual_verify_enabled:
            logger.warning(
                f"🛑 [{engine}] 触发人机验证 —— 正在打开浏览器窗口，"
                f"请在弹出的窗口中手动完成验证（最多等 {MANUAL_VERIFY_TIMEOUT} 秒）"
            )
            _notify_user("FirScan 需要你处理人机验证", f"{engine} 弹出了验证，请到浏览器窗口完成")
            with _SCRAPLING_LOCK:
                resp2 = _manual_verify_fetch(engine, url, proxy)
            if resp2 is not None:
                logger.info(f"✅ [{engine}] 人机验证通过，继续扫描")
                _blocked_streak["count"] = 0
                return resp2
            logger.warning(f"⚠️  [{engine}] 等待人机验证超时（{MANUAL_VERIFY_TIMEOUT} 秒）")

        raise RuntimeError(
            f"{engine} 返回了反爬验证页（连续第 {_blocked_streak['count']} 次）。"
            "出口 IP 可能已被标记，建议配置代理或稍后重试。"
        )
    _blocked_streak["count"] = 0
    return resp


def parse_scrapling_results(resp, engine: str) -> list:
    """从 Scrapling 的响应里提取 (title, href, snippet)。

    各引擎的 DOM 结构差异很大，这里按引擎分别取：
      baidu  —— h3 > a，href 是 /link?url= 跳转
      sogou  —— h3 > a，href 直接是目标地址
      yandex —— 标题在 a 里，用 h2 或 .OrganicTitle
      google —— h3 的祖先 a，href 是 /url?q= 跳转
    """
    out = []
    seen = set()

    def add(title, href):
        title = (title or "").strip()
        href = (href or "").strip()
        if not title or not href or href.startswith("#"):
            return
        key = (title[:60], href[:120])
        if key in seen:
            return
        seen.add(key)
        out.append((title, href, title))

    if engine in ("baidu", "sogou"):
        for h3 in resp.css('h3'):
            a = h3.css('a')
            if a:
                add(h3.get_all_text(), a[0].attrib.get('href', ''))
        # 搜狗部分结果是 a > h3 结构
        if not out:
            for a in resp.css('a'):
                href = a.attrib.get('href', '')
                if 'sogou.com' in href or not href.startswith('http'):
                    continue
                txt = a.get_all_text().strip()
                if len(txt) > 4:
                    add(txt, href)
    elif engine == "yandex":
        for h2 in resp.css('h2'):
            a = h2.css('a')
            target = a[0] if a else h2
            add(h2.get_all_text(), target.attrib.get('href', ''))
        if not out:
            for a in resp.css('a'):
                href = a.attrib.get('href', '')
                if not href.startswith('http') or 'yandex' in href:
                    continue
                txt = a.get_all_text().strip()
                if len(txt) > 6:
                    add(txt, href)
    else:  # google
        for h3 in resp.css('h3'):
            href = ''
            try:
                a = h3.find_ancestor(lambda e: e.tag == 'a') if hasattr(h3, 'find_ancestor') else None
                if a is not None:
                    href = a.attrib.get('href', '')
            except Exception:  # noqa: BLE001
                href = ''
            add(h3.get_all_text(), href)
    return out


async def resolve_redirect(page, href: str) -> str:
    """百度/Google 的结果链接是跳转链接，解析出真实 URL。"""
    if not href:
        return ""
    low = href.lower()
    if "baidu.com/link" in low or "google.com/url" in low:
        try:
            await page.goto(href, wait_until="domcontentloaded", timeout=20000)
            return page.url
        except Exception:  # noqa: BLE001
            return ""
    return href


async def _handle_result(page, title: str, href: str, snippet: str, domain: str,
                         download_dir: Path, id_card_dir: Path, student_id_dir: Path,
                         phone_email_dir: Path, file_counter_state: dict, processed_urls: set,
                         processed_phone_email: set, processed_content_hashes: set,
                         collect_contacts: bool, tasks: list):
    """对一个搜索结果做域名校验 → 过滤 → 投递下载任务。"""
    if not href:
        return
    # 跳转链接需要先解析真实地址（百度/Google）
    if "baidu.com/link" in href.lower() or "google.com/url" in href.lower():
        real = await resolve_redirect(page, href)
        if not real:
            return
        href = real

    host = urlparse(href).netloc
    if not host_matches_domain(host, domain):
        logger.debug(f"跳过非目标域: {host} (目标 {domain})")
        return
    if check_blacklist(title, snippet):
        logger.debug(f"跳过黑名单内容: {title[:40]}")
        return
    if not (check_title_is_relevant(title) or check_content_is_relevant(snippet)):
        logger.debug(f"不满足白名单规则，跳过: {title[:40]}")
        return
    with report_lock:
        if href in processed_urls:
            return
        processed_urls.add(href)
    logger.warning(f"🎯 命中 [{domain}]: {title[:60]}")
    tasks.append(asyncio.create_task(
        download_and_analyze(href, title, domain, download_dir, id_card_dir, student_id_dir,
                             phone_email_dir, file_counter_state, processed_phone_email,
                             processed_content_hashes, collect_contacts)
    ))


async def extract_results_from_page(page, domain: str, download_dir: Path, id_card_dir: Path,
                                    student_id_dir: Path, phone_email_dir: Path, file_counter_state: dict,
                                    processed_urls: set, processed_phone_email: set,
                                    processed_content_hashes: set, collect_contacts: bool,
                                    engine: str = "google"):
    """从搜索引擎结果页提取条目（Playwright 路径）。"""
    tasks = []
    # 各引擎的结果容器
    selectors = {
        "google": "//div[@data-hveid]//h3 | //h3",
        "baidu": "//h3",
        "bing": "//li[@class='b_algo']",
    }
    sel = selectors.get(engine, "//h3")
    try:
        await page.wait_for_selector(sel, timeout=15000)
    except PlaywrightError:
        logger.info(f"页面上未找到结果元素（{engine}），可能触发人机验证或无结果。")
        return [], False

    if engine == "bing":
        results = await page.locator("//li[@class='b_algo']").all()
        for result in results:
            try:
                title_elem = result.locator("h2 a").first
                href = await title_elem.get_attribute('href', timeout=5000)
                title = await title_elem.inner_text(timeout=5000)
                snippet = await result.inner_text(timeout=5000)
                await _handle_result(page, title, href, snippet, domain, download_dir, id_card_dir,
                                     student_id_dir, phone_email_dir, file_counter_state,
                                     processed_urls, processed_phone_email, processed_content_hashes,
                                     collect_contacts, tasks)
            except PlaywrightError as e:
                logger.error(f"处理单个搜索结果时失败: {e.name}")
            except Exception as e:  # noqa: BLE001
                logger.error(f"处理结果时发生未知错误: {e}")
        return tasks, True

    # Google / 百度：h3 是标题，链接在祖先 a 上
    hs = await page.locator(sel).all()
    seen_titles = set()
    for h in hs:
        try:
            title = (await h.inner_text(timeout=5000)).strip()
            if not title or title in seen_titles:
                continue
            seen_titles.add(title)
            href = await h.evaluate("el => { const a = el.closest('a'); return a ? a.href : ''; }")
            snippet = await h.evaluate("el => { const r = el.closest('div.g, div.result, div.c-container'); return r ? r.innerText : el.innerText; }")
            await _handle_result(page, title, href, snippet, domain, download_dir, id_card_dir,
                                 student_id_dir, phone_email_dir, file_counter_state,
                                 processed_urls, processed_phone_email, processed_content_hashes,
                                 collect_contacts, tasks)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"解析单条结果失败: {e}")
    return tasks, bool(hs)


async def extract_results_from_scrapling(resp, page, domain: str, download_dir: Path,
                                         id_card_dir: Path, student_id_dir: Path,
                                         phone_email_dir: Path, file_counter_state: dict,
                                         processed_urls: set, processed_phone_email: set,
                                         processed_content_hashes: set, collect_contacts: bool,
                                         engine: str):
    """从 Scrapling 响应里提取条目（绕过反爬的路径）。"""
    tasks = []
    entries = parse_scrapling_results(resp, engine)
    for title, href, snippet in entries:
        try:
            await _handle_result(page, title, href, snippet, domain, download_dir, id_card_dir,
                                 student_id_dir, phone_email_dir, file_counter_state,
                                 processed_urls, processed_phone_email, processed_content_hashes,
                                 collect_contacts, tasks)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"解析单条结果失败: {e}")
    return tasks, bool(entries)


async def search_worker(context, file_type: str, domain: str, pages: int, download_dir: Path,
                        id_card_dir: Path, student_id_dir: Path, phone_email_dir: Path,
                        file_counter_state: dict, processed_urls: set, processed_phone_email: set,
                        processed_content_hashes: set, collect_contacts: bool, search_keywords: list,
                        engine: str = "all", use_scrapling: bool = True,
                        show_browser: bool = False, proxy: str = ""):
    page = await context.new_page()
    await page.route("**/*", lambda route: route.abort() if route.request.resource_type not in
                     ["document", "script", "xhr", "fetch"] else route.continue_())
    tasks = []
    loop = asyncio.get_running_loop()

    # 决定本次要用哪些引擎
    if engine == "all":
        engines = list(ENGINE_FALLBACK_ORDER)
    else:
        engines = [engine]

    # 记录每个引擎的连续失败次数，连续失败 2 次就跳过它，避免浪费时间
    fail_streak = {e: 0 for e in engines}

    for keyword in search_keywords:
        await asyncio.sleep(0)
        # 这个关键词是否已经有引擎交出了结果
        got_results_this_keyword = False

        for eng in engines:
            if fail_streak.get(eng, 0) >= 2:
                continue  # 这个引擎已经连续失败两次，本次扫描不再用
            # 「全部引擎」模式下，前一个引擎已经拿到结果就不再往下试
            if engine == "all" and got_results_this_keyword:
                break
            if engine == "all" and engine_needs_proxy(eng) and not proxy:
                logger.info(f"⏭️  跳过 {eng}（需要代理，未配置）")
                continue

            query = build_query(eng, domain, keyword, file_type)
            logger.info(f"🔍 [{eng}] {query}")
            delay = REQUEST_DELAY if eng in ("baidu", "sogou") else REQUEST_DELAY_FAST
            eng_failed = False

            for page_num in range(pages):
                await asyncio.sleep(0)
                current_tasks, page_had_results = [], False
                try:
                    if use_scrapling and eng in ("baidu", "google", "sogou", "yandex"):
                        try:
                            resp = await loop.run_in_executor(
                                None, fetch_search_page_scrapling, eng, query, page_num,
                                proxy, not show_browser
                            )
                            current_tasks, page_had_results = await extract_results_from_scrapling(
                                resp, page, domain, download_dir, id_card_dir, student_id_dir,
                                phone_email_dir, file_counter_state, processed_urls,
                                processed_phone_email, processed_content_hashes,
                                collect_contacts, eng
                            )
                        except Exception as e:  # noqa: BLE001
                            logger.warning(f"[{eng}] Scrapling 失败: {str(e)[:90]}")
                            eng_failed = True
                            break
                    else:
                        await fetch_search_page_playwright(page, eng, query, page_num)
                        current_tasks, page_had_results = await extract_results_from_page(
                            page, domain, download_dir, id_card_dir, student_id_dir, phone_email_dir,
                            file_counter_state, processed_urls, processed_phone_email,
                            processed_content_hashes, collect_contacts, eng
                        )
                except Exception as e:  # noqa: BLE001
                    logger.error(f"[{eng}] 第{page_num+1}页处理失败: {str(e)[:110]}")
                    eng_failed = True
                    break

                if not page_had_results:
                    logger.info(f"❌ [{eng}] 第{page_num+1}页无结果")
                    break
                if current_tasks:
                    got_results_this_keyword = True
                elif page_had_results:
                    logger.info(f"ℹ️  [{eng}] 第{page_num+1}页结果均被过滤，继续翻页...")
                tasks.extend(current_tasks)
                await asyncio.sleep(random.uniform(*delay))

            # 更新该引擎的失败计数
            if eng_failed:
                fail_streak[eng] = fail_streak.get(eng, 0) + 1
                if fail_streak[eng] >= 2:
                    logger.warning(f"⚠️  {eng} 连续失败 {fail_streak[eng]} 次，本次扫描不再使用")
            else:
                fail_streak[eng] = 0

            await asyncio.sleep(random.uniform(*delay))

    await page.close()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def scan_domain(browser, domain: str, pages: int, show_browser: bool, proxy: str,
                      collect_contacts: bool, engine: str = "all", use_scrapling: bool = True,
                      file_types=None):
    logger.info(f"\n{'='*20} 开始扫描域名: {domain} {'='*20}")
    download_dir = BASE_DIR / "downloads" / domain
    sensitive_base_dir = RESULTS_ROOT / domain
    id_card_dir = sensitive_base_dir / "身份证"
    student_id_dir = sensitive_base_dir / "学号"
    phone_email_dir = sensitive_base_dir / "手机号和邮箱"
    miss_dir = sensitive_base_dir / "未命中"
    for dir_path in [download_dir, id_card_dir, student_id_dir, phone_email_dir, miss_dir]:
        dir_path.mkdir(parents=True, exist_ok=True)
    with report_lock:
        domain_reports[domain] = []

    processed_urls_domain = set()
    processed_content_hashes = set()
    file_counter_domain = {'count': 1}
    processed_phone_email = set()

    current_search_keywords = SEARCH_KEYWORDS.copy()
    if not collect_contacts:
        logger.info("ℹ️ 已禁用联系方式收集，将跳过相关关键字搜索和文件内容解析。")
        if "联系方式" in current_search_keywords:
            current_search_keywords.remove("联系方式")

    try:
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0",
            java_script_enabled=True)
        search_tasks = [
            search_worker(context, ft, domain, pages, download_dir, id_card_dir, student_id_dir,
                          phone_email_dir, file_counter_domain, processed_urls_domain,
                          processed_phone_email, processed_content_hashes, collect_contacts,
                          current_search_keywords, engine, use_scrapling, show_browser, proxy)
            for ft in (file_types or DEFAULT_FILE_TYPES)
        ]
        await asyncio.gather(*search_tasks, return_exceptions=True)
        await context.close()
        if processed_phone_email:
            output_file = phone_email_dir / "手机号和邮箱提取结果.txt"
            sorted_results = sorted(list(processed_phone_email))
            output_file.write_text('\n'.join(sorted_results) + '\n', encoding='utf-8')
            logger.info(f"✅ [{domain}] 手机号/邮箱信息已收集并保存到结果文件夹")
    except PlaywrightError as e:
        logger.critical(f"浏览器操作失败 [{domain}]: {e}")


def print_final_report():
    logger.info(f"\n{'='*25} 扫描完成 - 检测报告 {'='*25}")
    found_any = False
    for domain, report in domain_reports.items():
        if not report:
            logger.info(f"\n✅ 域名: {domain} → 未发现敏感文件！")
        else:
            found_any = True
            logger.warning(f"\n🚨 域名: {domain} → 发现 {len(report)} 个敏感文件/记录:")
            try:
                sorted_report = sorted(report, key=lambda x: int(x['file'].split(' - ')[0]))
            except (ValueError, IndexError):
                sorted_report = report

            phone_email_reported = False
            for i, item in enumerate(sorted_report, 1):
                if item['type'] == '手机号和邮箱' and phone_email_reported:
                    continue
                log_message = (f"\n  --- [{i}] 文件名/来源: {item['file']}\n"
                               f"    类型: {item['type']}\n    标题: {item['title']}\n"
                               f"    URL: {item['url']}\n    详情: {item['details']}")
                logger.warning(log_message)
                if item['type'] == '手机号和邮箱':
                    phone_email_reported = True

    if not found_any:
        logger.info("\n🎉 未发现任何敏感文件！")
    else:
        logger.warning(f"\n👉 敏感文件保存路径: {RESULTS_ROOT}")


async def launch_browser(p, show_browser: bool, proxy: str, browser_pref: str):
    """按候选 channel 依次尝试启动浏览器（macOS 上没有 msedge 也能跑）。"""
    browser_opts = {"headless": not show_browser, "args": ["--no-sandbox", "--disable-gpu"]}
    if proxy:
        browser_opts["proxy"] = {"server": proxy}

    candidates = resolve_browser_preference(browser_pref)
    last_error = None
    for channel in candidates:
        try:
            logger.info(f"正在启动浏览器内核: {channel}")
            if channel == "chromium":
                browser = await p.chromium.launch(**browser_opts)
            else:
                browser = await p.chromium.launch(channel=channel, **browser_opts)
            logger.info(f"浏览器已启动 ({channel})")
            return browser
        except PlaywrightError as e:
            last_error = e
            logger.warning(f"内核 {channel} 启动失败: {str(e).splitlines()[0] if str(e) else e}")
            continue
    raise last_error or PlaywrightError("没有可用的浏览器内核")


async def async_main_logic(target_domains, pages, show_browser, proxy, collect_contacts,
                           browser_pref="auto", engine="all", use_scrapling=True,
                           file_types=None):
    async with async_playwright() as p:
        try:
            browser = await launch_browser(p, show_browser, proxy, browser_pref)
        except PlaywrightError:
            logger.critical("所有浏览器内核都启动失败。")
            logger.info("请先安装 Chrome，或在终端执行: playwright install chromium")
            try:
                if 'app_instance' in globals():
                    globals()['app_instance'].show_playwright_install_prompt()
            except Exception as install_e:  # noqa: BLE001
                logger.critical(f"提示安装失败: {install_e}")
            return
        fts = file_types or DEFAULT_FILE_TYPES
        logger.info(f"开始扫描（引擎: {engine}，类型: {'/'.join(fts)}，每个关键词最多 {pages} 页）...")
        if engine == "all":
            logger.info(f"引擎顺序: {' → '.join(ENGINE_FALLBACK_ORDER)}（任一引擎拿到结果即继续下一关键词）")
        elif not ENGINE_SITE_WORKS.get(engine, True):
            logger.warning(f"⚠️ {engine} 不支持 site: 语法，改用「域名当关键词」模式，结果依赖本地域名过滤")
        for domain in target_domains:
            await asyncio.sleep(0)
            await scan_domain(browser, domain, pages, show_browser, proxy, collect_contacts,
                              engine, use_scrapling, file_types)
        await browser.close()
        logger.info("浏览器已关闭")
    print_final_report()


# ============================================================================
# ==                              GUI APPLICATION                            ==
# ============================================================================

class QueueHandler(logging.Handler):
    def __init__(self, log_queue):
        super().__init__()
        self.log_queue = log_queue

    def emit(self, record):
        self.log_queue.put(self.format(record))


class SettingsWindow(tk.Toplevel):
    def __init__(self, parent):
        super().__init__(parent)
        self.title("设置")
        self.transient(parent)
        self.grab_set()

        self.bg_color = parent.style.colors.get('bg')
        self.configure(bg=self.bg_color)
        self.create_widgets()
        self.center_window()

    def center_window(self):
        self.update_idletasks()
        width, height = 760, 620
        parent = self.master
        x = parent.winfo_x() + (parent.winfo_width() // 2) - (width // 2)
        y = parent.winfo_y() + (parent.winfo_height() // 2) - (height // 2)
        self.geometry(f'{width}x{height}+{max(x, 0)}+{max(y, 0)}')

    def _make_text(self, master, height):
        return make_dark_text(master, font=(FONT_UI, 12), height=height, bg="#2C3E50")

    def create_widgets(self):
        main_container = ttk.Frame(self, padding=10)
        main_container.pack(fill=BOTH, expand=True)

        notebook = ttk.Notebook(main_container)
        notebook.pack(fill=BOTH, expand=True, pady=(0, 10))

        # --- Tab 1: Search Keywords ---
        tab_search = ttk.Frame(notebook, padding=10)
        notebook.add(tab_search, text="搜索关键词")
        ttk.Label(tab_search, text="搜索关键词 (每行一个):", style='White.TLabel').pack(fill=X, pady=(5, 5), anchor='w')
        self.search_keywords_text = self._make_text(tab_search, 15)
        self.search_keywords_text.pack(fill=BOTH, expand=True)
        self.search_keywords_text.insert(tk.END, "\n".join(SEARCH_KEYWORDS))

        # --- Tab 2: Blacklist ---
        tab_blacklist = ttk.Frame(notebook, padding=10)
        notebook.add(tab_blacklist, text="标题黑名单")
        ttk.Label(tab_blacklist, text="黑名单关键词 (每行一个):", style='White.TLabel').pack(fill=X, pady=(5, 5), anchor='w')
        self.blacklist_text = self._make_text(tab_blacklist, 15)
        self.blacklist_text.pack(fill=BOTH, expand=True)
        self.blacklist_text.insert(tk.END, "\n".join(BLACKLIST))

        # --- Tab 3: Title Whitelist ---
        tab_title_whitelist = ttk.Frame(notebook, padding=10)
        notebook.add(tab_title_whitelist, text="标题白名单")
        ttk.Label(tab_title_whitelist, text="标题白名单关键词 (每行一个):", style='White.TLabel').pack(fill=X, pady=(5, 5), anchor='w')
        self.title_filter_text = self._make_text(tab_title_whitelist, 15)
        self.title_filter_text.pack(fill=BOTH, expand=True)
        self.title_filter_text.insert(tk.END, "\n".join(TITLE_FILTER_KEYWORDS))

        # --- Tab 4: Content Detection Keywords ---
        tab_content_keywords = ttk.Frame(notebook, padding=10)
        tab_content_keywords.columnconfigure(0, weight=1)
        tab_content_keywords.rowconfigure(1, weight=1)
        tab_content_keywords.rowconfigure(3, weight=1)
        notebook.add(tab_content_keywords, text="内容检测关键字")

        ttk.Label(tab_content_keywords, text="内容敏感关键词 (用于判断相关性, 每行一个):", style='White.TLabel').grid(row=0, column=0, sticky='w', pady=(5, 5))
        self.sensitive_keywords_text = self._make_text(tab_content_keywords, 6)
        self.sensitive_keywords_text.grid(row=1, column=0, sticky='nsew')
        self.sensitive_keywords_text.insert(tk.END, "\n".join(sorted(SENSITIVE_KEYWORDS)))

        ttk.Label(tab_content_keywords, text="内容通用关键词 (用于判断相关性, 每行一个):", style='White.TLabel').grid(row=2, column=0, sticky='w', pady=(15, 5))
        self.general_keywords_text = self._make_text(tab_content_keywords, 6)
        self.general_keywords_text.grid(row=3, column=0, sticky='nsew')
        self.general_keywords_text.insert(tk.END, "\n".join(sorted(GENERAL_KEYWORDS)))

        button_frame = ttk.Frame(main_container)
        button_frame.pack(side=BOTTOM, fill=X, pady=(10, 0))
        button_frame.columnconfigure(0, weight=1)
        ttk.Button(button_frame, text="保存", command=self.save_settings, bootstyle="success").pack(side=RIGHT)
        ttk.Button(button_frame, text="取消", command=self.destroy, bootstyle="secondary-outline").pack(side=RIGHT, padx=5)

    def save_settings(self):
        global SEARCH_KEYWORDS, BLACKLIST, TITLE_FILTER_KEYWORDS, SENSITIVE_KEYWORDS, GENERAL_KEYWORDS
        SEARCH_KEYWORDS = [line.strip() for line in self.search_keywords_text.get("1.0", tk.END).splitlines() if line.strip()]
        BLACKLIST = [line.strip() for line in self.blacklist_text.get("1.0", tk.END).splitlines() if line.strip()]
        TITLE_FILTER_KEYWORDS = [line.strip() for line in self.title_filter_text.get("1.0", tk.END).splitlines() if line.strip()]
        SENSITIVE_KEYWORDS = {line.strip() for line in self.sensitive_keywords_text.get("1.0", tk.END).splitlines() if line.strip()}
        GENERAL_KEYWORDS = {line.strip() for line in self.general_keywords_text.get("1.0", tk.END).splitlines() if line.strip()}
        try:
            save_settings_to_disk()
            messagebox.showinfo("成功", f"设置已保存。\n配置文件: {CONFIG_FILE}", parent=self)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("保存失败", f"写入配置文件失败: {e}", parent=self)
        self.destroy()


class GradientFrame(tk.Canvas):
    def __init__(self, parent, colors=("gray20", "gray10"), **kwargs):
        tk.Canvas.__init__(self, parent, **kwargs)
        self.colors = colors
        self.bind("<Configure>", self.draw_gradient)

    def draw_gradient(self, event=None):
        self.delete("gradient")
        width = self.winfo_width()
        height = self.winfo_height()
        (r1, g1, b1) = self.winfo_rgb(self.colors[0])
        (r2, g2, b2) = self.winfo_rgb(self.colors[1])
        r_ratio = float(r2 - r1) / height
        g_ratio = float(g2 - g1) / height
        b_ratio = float(b2 - b1) / height

        for i in range(height):
            nr = int(r1 + (r_ratio * i))
            ng = int(g1 + (g_ratio * i))
            nb = int(b1 + (b_ratio * i))
            color = f"#{nr//256:02x}{ng//256:02x}{nb//256:02x}"
            self.create_line(0, i, width, i, tags=("gradient",), fill=color)


class App(ttk.Window):
    def __init__(self, themename='darkly'):
        super().__init__(themename=themename)
        self.title(f"{APP_NAME} {APP_VERSION}")
        self._fit_to_screen()

        self.bg_color = self.style.colors.get('bg')
        self.style.configure('Transparent.TFrame', background=self.bg_color)
        self.style.configure('White.TLabel', foreground=self.style.colors.get('fg'),
                             background=self.bg_color, font=(FONT_UI, 12))
        self.style.configure('White.TLabelframe.Label', foreground=self.style.colors.get('fg'),
                             background=self.bg_color, font=(FONT_UI, 12))

        self.placeholder_text = "输入单个域名或浏览文件..."
        self.placeholder_color = 'grey'
        self.default_fg_color = self.style.lookup('TEntry', 'foreground')

        self.create_widgets()
        self.setup_logging()
        self.setup_macos_extras()
        self.scan_thread = None
        self.scan_loop = None

    # ---- 窗口自适应：按屏幕尺寸选大小并居中 ----
    def _fit_to_screen(self):
        self.update_idletasks()
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        width = min(1440, int(sw * 0.92))
        height = min(900, int(sh * 0.86))
        x = max((sw - width) // 2, 0)
        y = max((sh - height) // 3, 30)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(min(1120, width), min(700, height))

    # ---- macOS 交互细节 ----
    def setup_macos_extras(self):
        if IS_MAC:
            try:
                self.tk.call('tk', 'scaling', 2.0)
            except Exception:  # noqa: BLE001
                pass
            self.bind_all("<Command-q>", lambda e: self.on_close())
            self.protocol("WM_DELETE_WINDOW", self.on_close)

    def on_close(self):
        if self.scan_thread and self.scan_thread.is_alive():
            if not messagebox.askyesno("确认退出", "扫描仍在进行，确定要退出吗？", parent=self):
                return
            try:
                if self.scan_loop and self.scan_loop.is_running():
                    self.scan_loop.call_soon_threadsafe(self.shutdown_async_tasks)
            except Exception:  # noqa: BLE001
                pass
        self.destroy()

    def create_widgets(self):
        bg_frame = GradientFrame(self, colors=("#2E3B55", "#1C2833"), highlightthickness=0)
        bg_frame.pack(fill=BOTH, expand=True)

        main_frame = ttk.Frame(bg_frame, padding="15", style='Transparent.TFrame')
        main_frame.pack(fill=BOTH, expand=True)
        main_frame.grid_rowconfigure(1, weight=1)
        main_frame.grid_columnconfigure(0, weight=1)

        controls_frame = ttk.Labelframe(main_frame, text="扫描配置", padding="10", style='White.TLabelframe')
        controls_frame.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        controls_frame.grid_columnconfigure(1, weight=1)

        ttk.Label(controls_frame, text="目标:", style='White.TLabel').grid(row=0, column=0, sticky="w", padx=5, pady=5)

        self.target_var = tk.StringVar()
        self.target_entry = ttk.Entry(controls_frame, textvariable=self.target_var, font=(FONT_UI, 12))
        self.target_entry.grid(row=0, column=1, sticky="ew", padx=(0, 5), pady=5)

        self.target_entry.insert(0, self.placeholder_text)
        self.target_entry.config(foreground=self.placeholder_color)
        self.target_entry.bind('<FocusIn>', self.on_target_focus_in)
        self.target_entry.bind('<FocusOut>', self.on_target_focus_out)

        self.browse_button = ttk.Button(controls_frame, text="浏览文件", command=self.browse_file, bootstyle="light-outline")
        self.browse_button.grid(row=0, column=2, padx=5, pady=5)

        self.start_button = ttk.Button(controls_frame, text="开始扫描", command=self.start_scan, bootstyle="success")
        self.start_button.grid(row=0, column=3, padx=5, pady=5)

        self.settings_button = ttk.Button(controls_frame, text="设置", command=self.open_settings, bootstyle="secondary")
        self.settings_button.grid(row=0, column=4, padx=5, pady=5)

        self.open_folder_button = ttk.Button(controls_frame, text="打开结果文件夹", command=self.open_results_folder, bootstyle="info")
        self.open_folder_button.grid(row=0, column=5, padx=5, pady=5)

        ttk.Label(controls_frame, text="选项:", style='White.TLabel').grid(row=1, column=0, sticky="w", padx=5, pady=5)

        options_frame = ttk.Frame(controls_frame, style='Transparent.TFrame')
        options_frame.grid(row=1, column=1, columnspan=5, sticky="ew", padx=0, pady=5)
        options_frame.grid_columnconfigure(9, weight=1)

        # --- 第一行：页数 / 搜索引擎 / 浏览器 ---
        ttk.Label(options_frame, text="搜索页数:", style='White.TLabel').grid(row=0, column=0, sticky='w')
        self.pages_var = tk.IntVar(value=3)
        self.pages_spinbox = ttk.Spinbox(options_frame, from_=1, to=20, textvariable=self.pages_var, width=5)
        self.pages_spinbox.grid(row=0, column=1, padx=(5, 15), sticky='w')

        ttk.Label(options_frame, text="搜索引擎:", style='White.TLabel').grid(row=0, column=2, sticky='w')
        self.engine_var = tk.StringVar(value=ENGINE_CHOICES[0][0])
        self.engine_combo = ttk.Combobox(
            options_frame, textvariable=self.engine_var, state="readonly", width=18,
            values=[label for label, _ in ENGINE_CHOICES]
        )
        self.engine_combo.grid(row=0, column=3, padx=(5, 15), sticky='w')

        ttk.Label(options_frame, text="浏览器:", style='White.TLabel').grid(row=0, column=4, sticky='w')
        self.browser_var = tk.StringVar(value="自动选择")
        self.browser_combo = ttk.Combobox(
            options_frame, textvariable=self.browser_var, state="readonly", width=14,
            values=[label for label, _ in BROWSER_CHOICES]
        )
        self.browser_combo.grid(row=0, column=5, padx=(5, 15), sticky='w')

        ttk.Label(options_frame, text="代理:", style='White.TLabel').grid(row=0, column=6, sticky='w')
        self.proxy_var = tk.StringVar(value="")
        self.proxy_entry = ttk.Entry(options_frame, textvariable=self.proxy_var)
        self.proxy_entry.grid(row=0, column=7, columnspan=3, padx=(5, 15), sticky='ew')

        # --- 第二行：开关 ---
        self.show_browser_var = tk.BooleanVar(value=False)
        self.show_browser_check = ttk.Checkbutton(options_frame, text="显示浏览器", variable=self.show_browser_var, bootstyle="round-toggle")
        self.show_browser_check.grid(row=1, column=0, columnspan=2, padx=(0, 5), pady=(8, 0), sticky='w')

        self.verbose_var = tk.BooleanVar(value=False)
        self.verbose_check = ttk.Checkbutton(options_frame, text="显示详细信息", variable=self.verbose_var, bootstyle="round-toggle")
        self.verbose_check.grid(row=1, column=2, columnspan=2, padx=(0, 15), pady=(8, 0), sticky='w')

        self.collect_contacts_var = tk.BooleanVar(value=False)
        self.collect_contacts_check = ttk.Checkbutton(options_frame, text="收集联系方式", variable=self.collect_contacts_var, bootstyle="round-toggle")
        self.collect_contacts_check.grid(row=1, column=4, columnspan=2, padx=(0, 15), pady=(8, 0), sticky='w')

        self.scrapling_var = tk.BooleanVar(value=True)
        self.scrapling_check = ttk.Checkbutton(options_frame, text="反爬绕过 (Scrapling)", variable=self.scrapling_var, bootstyle="round-toggle")
        self.scrapling_check.grid(row=1, column=6, columnspan=3, padx=(0, 15), pady=(8, 0), sticky='w')

        self.manual_verify_var = tk.BooleanVar(value=True)
        self.manual_verify_check = ttk.Checkbutton(
            options_frame, text="人机验证时开浏览器", variable=self.manual_verify_var,
            bootstyle="round-toggle"
        )
        self.manual_verify_check.grid(row=1, column=9, padx=(0, 0), pady=(8, 0), sticky='w')

        # --- 第三行：文件类型 ---
        ttk.Label(options_frame, text="文件类型:", style='White.TLabel').grid(row=2, column=0, sticky='w', pady=(8, 0))
        self.ft_vars = {}
        ft_labels = {"pdf": "PDF", "html": "HTML", "xlsx": "Excel"}
        for idx, ft in enumerate(ALL_FILE_TYPES):
            var = tk.BooleanVar(value=(ft in DEFAULT_FILE_TYPES))
            self.ft_vars[ft] = var
            cb = ttk.Checkbutton(options_frame, text=ft_labels[ft], variable=var)
            cb.grid(row=2, column=1 + idx, sticky='w', padx=(5, 10), pady=(8, 0))
        ttk.Label(
            options_frame,
            text="（默认只扫 PDF + HTML：xlsx 公网少见，少扫一类可显著降低被封概率）",
            style='White.TLabel', font=(FONT_UI, 10)
        ).grid(row=2, column=4, columnspan=5, sticky='w', padx=(5, 0), pady=(8, 0))

        # --- 第四行：子域名扩大到主域 ---
        self.expand_root_var = tk.BooleanVar(value=True)
        self.expand_root_check = ttk.Checkbutton(
            options_frame, text="子域名扩大到主域（搜 my.x.edu.cn 会连 x.edu.cn 一起扫）",
            variable=self.expand_root_var, bootstyle="round-toggle"
        )
        self.expand_root_check.grid(row=2, column=9, padx=(0, 0), pady=(8, 0), sticky='w')

        log_frame = ttk.Labelframe(main_frame, text=f"日志输出   ·   结果目录: {RESULTS_ROOT}", padding="10", style='White.TLabelframe')
        log_frame.grid(row=1, column=0, sticky="nsew", pady=(10, 0))
        log_frame.grid_rowconfigure(0, weight=1)
        log_frame.grid_columnconfigure(0, weight=1)
        self.log_text = make_dark_text(
            log_frame, font=(FONT_MONO, 12), state='disabled', wrap=tk.WORD
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        self.log_text.tag_config('INFO', foreground=TEXT_FG)
        self.log_text.tag_config('WARNING', foreground='#F39C12')
        self.log_text.tag_config('ERROR', foreground='#E74C3C')
        self.log_text.tag_config('CRITICAL', foreground='#C0392B', font=(FONT_MONO, 12, "bold"))
        self.log_text.tag_config('DEBUG', foreground='#7F8C8D')

    def on_target_focus_in(self, event):
        if self.target_entry.get() == self.placeholder_text:
            self.target_entry.delete(0, "end")
            self.target_entry.config(foreground=self.default_fg_color)

    def on_target_focus_out(self, event):
        if not self.target_entry.get():
            self.target_entry.insert(0, self.placeholder_text)
            self.target_entry.config(foreground=self.placeholder_color)

    def open_settings(self):
        SettingsWindow(self)

    def open_results_folder(self):
        results_path = RESULTS_ROOT
        if not results_path.exists():
            results_path.mkdir(parents=True, exist_ok=True)
            messagebox.showinfo("提示", f"结果文件夹已创建于:\n{results_path}", parent=self)
        try:
            open_path_in_file_manager(results_path)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("错误", f"无法打开文件夹: {e}", parent=self)

    def browse_file(self):
        filepath = filedialog.askopenfilename(
            title="选择域名文件",
            filetypes=(("Text files", "*.txt"), ("All files", "*.*")),
            parent=self
        )
        if filepath:
            self.on_target_focus_in(None)
            self.target_var.set(f"file://{filepath}")

    def setup_logging(self):
        self.log_queue = queue.Queue()
        self.queue_handler = QueueHandler(self.log_queue)
        formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s', datefmt='%H:%M:%S')
        self.queue_handler.setFormatter(formatter)
        logger.addHandler(self.queue_handler)
        logger.setLevel(logging.DEBUG)
        self.after(100, self.poll_log_queue)

    def poll_log_queue(self):
        try:
            while True:
                record = self.log_queue.get(block=False)
                self.display_log(record)
        except queue.Empty:
            pass
        finally:
            self.after(100, self.poll_log_queue)

    def display_log(self, record):
        self.log_text.configure(state='normal')
        level_tag = 'INFO'
        if 'WARNING' in record or '🚨' in record or '🎯' in record or '🔄️' in record:
            level_tag = 'WARNING'
        elif 'ERROR' in record:
            level_tag = 'ERROR'
        elif 'CRITICAL' in record:
            level_tag = 'CRITICAL'
        elif 'DEBUG' in record:
            level_tag = 'DEBUG'
        self.log_text.insert(tk.END, record + '\n', level_tag)
        self.log_text.configure(state='disabled')
        self.log_text.yview(tk.END)

    def _read_domain_file(self, filepath: str):
        """编码容错：UTF-8 → UTF-8-BOM → GBK（Windows 记事本默认）。"""
        for enc in ("utf-8", "utf-8-sig", "gbk", "gb18030"):
            try:
                text = Path(filepath).read_text(encoding=enc)
                return [line.strip() for line in text.splitlines()
                        if line.strip() and not line.strip().startswith('#')]
            except UnicodeDecodeError:
                continue
            except FileNotFoundError:
                raise
        raise UnicodeDecodeError("unknown", b"", 0, 1, "无法识别文件编码")

    def _expand_to_root(self, host: str) -> str:
        """子域名 → 主域名。比如 my.sias.edu.cn → sias.edu.cn。

        搜索引擎返回的结果往往在兄弟子域（www.sias.edu.cn 等）上，
        只按 my.sias.edu.cn 过滤会把结果全丢掉。
        """
        if not getattr(self, "expand_root_var", None) or not self.expand_root_var.get():
            return host
        root = registrable_domain(host)
        if root and root != host:
            logger.info(f"ℹ️ 子域名已扩大到主域: {host} → {root}（含所有子域）")
            return root
        return host

    def get_targets(self):
        target_str = self.target_var.get().strip()
        if not target_str or target_str == self.placeholder_text:
            return None
        if target_str.startswith("file://"):
            filepath = target_str[7:]
            try:
                domains = self._read_domain_file(filepath)
            except FileNotFoundError:
                messagebox.showerror("错误", f"域名文件未找到: {filepath}", parent=self)
                return None
            except Exception as e:  # noqa: BLE001
                messagebox.showerror("错误", f"无法读取域名文件: {e}", parent=self)
                return None
            if not domains:
                messagebox.showwarning("提示", "目标文件中没有有效域名。", parent=self)
                return None
            cleaned = []
            for d in domains:
                nd = normalize_domain(d)
                if nd:
                    nd = self._expand_to_root(nd)
                if nd and nd not in cleaned:
                    cleaned.append(nd)
            if not cleaned:
                messagebox.showwarning("提示", "目标文件中没有有效域名。", parent=self)
                return None
            return cleaned

        # 单个目标：允许粘贴完整 URL，自动提取裸域名
        nd = normalize_domain(target_str)
        if not nd:
            messagebox.showwarning("输入错误", "无法从输入中解析出域名。", parent=self)
            return None
        if nd != target_str.strip().lower():
            logger.info(f"ℹ️ 目标已规范化: {target_str} → {nd}")
        nd = self._expand_to_root(nd)
        return [nd]

    def _selected_browser_pref(self):
        label = self.browser_var.get()
        for name, value in BROWSER_CHOICES:
            if name == label:
                return value
        return "auto"

    def _selected_engine(self):
        label = self.engine_var.get()
        for name, value in ENGINE_CHOICES:
            if name == label:
                return value
        return "all"

    def _selected_file_types(self):
        picked = [ft for ft, var in self.ft_vars.items() if var.get()]
        return picked or list(DEFAULT_FILE_TYPES)

    def start_scan(self):
        target_domains = self.get_targets()
        if not target_domains:
            messagebox.showwarning("输入错误", "请输入一个域名或选择一个目标文件。", parent=self)
            return

        if self.verbose_var.get():
            self.queue_handler.setLevel(logging.DEBUG)
        else:
            self.queue_handler.setLevel(logging.INFO)

        self.start_button.config(text="取消扫描", command=self.cancel_scan, bootstyle="danger")

        self.log_text.config(state="normal")
        self.log_text.delete(1.0, tk.END)
        self.log_text.config(state="disabled")
        global domain_reports, ssl_failed_domains, _manual_verify_enabled
        domain_reports = {}
        ssl_failed_domains = set()
        _manual_verify_enabled = self.manual_verify_var.get()

        self.scan_thread = threading.Thread(
            target=self.run_async_scan,
            args=(
                target_domains,
                self.pages_var.get(),
                self.show_browser_var.get(),
                self.proxy_var.get().strip(),
                self.collect_contacts_var.get(),
                self._selected_browser_pref(),
                self._selected_engine(),
                self.scrapling_var.get(),
                self._selected_file_types(),
            ),
            daemon=True
        )
        self.scan_thread.start()

    def cancel_scan(self):
        self.start_button.config(text="正在取消...", state="disabled")
        logger.info("用户请求取消扫描...")
        if self.scan_loop and self.scan_loop.is_running():
            self.scan_loop.call_soon_threadsafe(self.shutdown_async_tasks)

    def shutdown_async_tasks(self):
        if not self.scan_loop or not self.scan_loop.is_running():
            return
        for task in asyncio.all_tasks(loop=self.scan_loop):
            task.cancel()

    def run_async_scan(self, domains, pages, show_browser, proxy, collect_contacts,
                       browser_pref, engine, use_scrapling, file_types=None):
        was_cancelled = False
        self.scan_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.scan_loop)
        try:
            self.scan_loop.run_until_complete(
                async_main_logic(domains, pages, show_browser, proxy, collect_contacts,
                                 browser_pref, engine, use_scrapling, file_types)
            )
        except asyncio.CancelledError:
            was_cancelled = True
            logger.info("扫描任务已被成功取消。")
        except Exception as e:  # noqa: BLE001
            logger.critical(f"扫描线程中发生严重错误: {e}")
        finally:
            try:
                self.scan_loop.close()
            except Exception:  # noqa: BLE001
                pass
            self.scan_loop = None
            self.after(0, self.on_scan_complete, was_cancelled)

    def on_scan_complete(self, was_cancelled):
        self.start_button.config(text="开始扫描", command=self.start_scan, state="normal", bootstyle="success")
        logger.info("=" * 20 + " 扫描任务已结束 " + "=" * 20)
        if was_cancelled:
            messagebox.showinfo("已取消", "扫描任务已被用户取消。", parent=self)
        else:
            messagebox.showinfo("完成", "所有扫描任务已完成！请查看日志和结果文件夹。", parent=self)

    def show_playwright_install_prompt(self):
        response = messagebox.askyesno(
            "浏览器内核缺失",
            "未检测到可用的浏览器内核（Chrome / Edge / Chromium）。\n\n"
            "是否现在安装 Playwright 内置 Chromium？\n（约 150MB，需要几分钟）",
            parent=self
        )
        if response:
            self.start_button.config(text="正在安装...", state="disabled")
            self.update()
            threading.Thread(target=self.run_playwright_install, daemon=True).start()

    def run_playwright_install(self):
        try:
            logger.info("执行: playwright install chromium")
            # macOS 不需要 install-deps；仅 Windows/Linux 需要
            subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                           check=True, capture_output=True, text=True, encoding='utf-8', errors='replace')
            if not IS_MAC:
                logger.info("执行: playwright install-deps chromium")
                subprocess.run([sys.executable, "-m", "playwright", "install-deps", "chromium"],
                               check=True, capture_output=True, text=True, encoding='utf-8', errors='replace')
            logger.info("依赖安装成功！请重新启动程序并开始扫描。")
            self.after(0, lambda: messagebox.showinfo("成功", "浏览器内核安装成功！\n请重新启动程序。"))
        except subprocess.CalledProcessError as e:
            logger.error(f"自动安装失败: {e}\nOutput: {e.stdout}\nError: {e.stderr}")
            self.after(0, lambda: messagebox.showerror("安装失败", "自动安装失败，请查看日志或手动执行:\nplaywright install chromium"))
        except Exception as install_e:  # noqa: BLE001
            logger.error(f"自动安装时发生未知错误: {install_e}")
            self.after(0, lambda: messagebox.showerror("安装失败", f"发生未知错误: {install_e}"))
        finally:
            self.after(0, lambda: self.start_button.config(text="开始扫描", state="normal"))


def run_selftest() -> int:
    """自检：验证打包后 Scrapling / browserforge 的数据文件是否完整。

    用法（针对 .app）：
        ./FirScan.app/Contents/MacOS/FirScan --selftest

    打包时容易漏掉 browserforge 的 JSON 数据文件，导致运行期报
    "No headers based on this input can be generated"。这个自检专门盯这个问题。
    """
    fix_frozen_browser_path()
    ok = True
    print("=== FirScan 自检 ===")
    print(f"  [..]   frozen={getattr(sys, 'frozen', False)}  "
          f"PLAYWRIGHT_BROWSERS_PATH={os.environ.get('PLAYWRIGHT_BROWSERS_PATH', '(未设置)')}")

    # 1. 依赖能否导入
    for mod in ("browserforge", "scrapling", "playwright", "pandas", "pdfplumber", "bs4", "lxml"):
        try:
            __import__(mod)
            print(f"  [OK]   {mod}")
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"  [FAIL] {mod}: {type(e).__name__} {e}")

    # 2. browserforge 数据文件是否可用（打包最容易漏的）
    try:
        from browserforge.headers import HeaderGenerator
        headers = HeaderGenerator().generate()
        print(f"  [OK]   HeaderGenerator 生成 {len(headers)} 个请求头")
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"  [FAIL] HeaderGenerator: {type(e).__name__} {e}")
        print("         → 打包时漏了 browserforge/data/*.json，请加 --collect-all browserforge")

    # 3. 用 Scrapling 真的抓一个页面
    try:
        from scrapling.fetchers import StealthyFetcher
        resp = StealthyFetcher.fetch("https://www.sogou.com/web?query=test",
                                     headless=True, network_idle=True, timeout=45000,
                                     retries=1, wait=1000)
        print(f"  [OK]   Scrapling 抓取成功 (status={resp.status}, {len(resp.get_all_text())} 字符)")
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"  [FAIL] Scrapling: {type(e).__name__} {str(e)[:160]}")

    print("=== 结果:", "全部通过" if ok else "有失败项", "===")
    return 0 if ok else 1


def main():
    fix_frozen_browser_path()
    if "--selftest" in sys.argv:
        sys.exit(run_selftest())
    load_settings()
    logging.basicConfig(level=logging.DEBUG)
    app = App()
    globals()['app_instance'] = app
    try:
        app.mainloop()
    except KeyboardInterrupt:
        logger.info("\n用户手动退出程序。")


if __name__ == "__main__":
    main()
