# -*- coding: utf-8 -*-
"""全局代理：让项目里所有 HTTP 请求（requests / httpx / openai SDK / 子进程）都走同一个代理。

配置文件：项目根目录的 proxy.ini（同目录下的 proxy.ini.example 是带注释的模板）
也可以不改文件，直接用环境变量覆盖：SUPERSTAR_PROXY=http://用户名:密码@IP:端口

生效方式：api/__init__.py 在被 import 时会自动调用 install()，
          所以 main.py / do_homework.py / org_login.py 以及 multi_run 派生的子进程都会走代理。

自检：
    python -c "import proxy_config; print(proxy_config.describe())"
    python -c "import api, requests; print(requests.Session().proxies)"
"""
import configparser
import os
import re
import sys
import threading

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "proxy.ini")

ENABLED = False
PROXIES = {}
TIMEOUT = 5.0
RAW_URL = ""
NO_PROXY = ""

_installed = False
_lock = threading.Lock()


def _mask(url):
    """日志里别把代理密码打出来"""
    if not url:
        return ""
    return re.sub(r"//[^/@]+@", "//***@", url)


def _normalize(url):
    url = (url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        # 服务商常常只给 IP:端口，补上 HTTP 代理头
        url = "http://" + url
    return url


def load():
    """读取 proxy.ini / 环境变量，算出 PROXIES、TIMEOUT。可重复调用。"""
    global ENABLED, PROXIES, TIMEOUT, RAW_URL, NO_PROXY

    cfg = {}
    if os.path.exists(CONFIG_PATH):
        cp = configparser.ConfigParser()
        try:
            cp.read(CONFIG_PATH, encoding="utf8")
        except Exception as exc:  # noqa: BLE001
            print(f"[proxy] proxy.ini 读取失败，按直连运行：{exc}", file=sys.stderr)
        else:
            if cp.has_section("proxy"):
                cfg = {k: (v or "").strip() for k, v in cp.items("proxy")}

    # 环境变量优先级最高，方便临时切换
    env_url = (os.environ.get("SUPERSTAR_PROXY") or "").strip()
    url = env_url or cfg.get("url", "")

    http_url = _normalize(cfg.get("http_url", "") or url)
    https_url = _normalize(cfg.get("https_url", "") or url)

    state = (cfg.get("enabled") or "auto").strip().lower()
    flag_off = state in ("false", "0", "no", "off", "disable", "disabled")

    # 既没有 url 也没有 http_url 时，退回系统已有的 HTTP_PROXY/HTTPS_PROXY（保持旧行为）
    if not http_url:
        http_url = _normalize(os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or "")
        https_url = _normalize(os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "") or http_url

    if flag_off or not http_url:
        ENABLED = False
        PROXIES = {}
        RAW_URL = ""
    else:
        ENABLED = True
        PROXIES = {"http": http_url, "https": https_url or http_url}
        RAW_URL = https_url or http_url

    NO_PROXY = (cfg.get("no_proxy") or "localhost,127.0.0.1").strip()

    # 挂代理后 5 秒超时基本不够，默认放宽到 20 秒
    raw_timeout = (cfg.get("timeout") or "").strip()
    try:
        TIMEOUT = float(raw_timeout) if raw_timeout else (20.0 if ENABLED else 5.0)
    except ValueError:
        TIMEOUT = 20.0 if ENABLED else 5.0

    return ENABLED


def _apply_env():
    """导出环境变量：httpx / openai SDK / 子进程都会读它"""
    os.environ["HTTP_PROXY"] = os.environ["http_proxy"] = PROXIES["http"]
    os.environ["HTTPS_PROXY"] = os.environ["https_proxy"] = PROXIES["https"]
    os.environ["ALL_PROXY"] = os.environ["all_proxy"] = PROXIES["https"]
    if NO_PROXY:
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = NO_PROXY


def _patch_requests():
    """把所有 requests.Session 的 proxies 默认值改掉（requests.get/post 也走这条链路）"""
    if getattr(requests.Session.__init__, "_superstar_proxy", False):
        return

    original_init = requests.Session.__init__

    def patched_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        try:
            self.proxies.update(PROXIES)
        except Exception:  # noqa: BLE001
            pass

    patched_init._superstar_proxy = True
    requests.Session.__init__ = patched_init


def _log_once():
    msg = f"[proxy] 已启用全局代理 {_mask(RAW_URL)}  timeout={TIMEOUT:g}s  no_proxy={NO_PROXY or '-'}"
    try:
        from loguru import logger
        logger.info(msg)
    except Exception:  # noqa: BLE001
        print(msg, file=sys.stderr)


def install():
    """安装全局代理（幂等）。返回是否启用。"""
    global _installed
    with _lock:
        load()
        if _installed:
            return ENABLED
        _installed = True
        if ENABLED:
            _apply_env()
            _patch_requests()
            _log_once()
    return ENABLED


def describe():
    load()
    if ENABLED:
        return f"enabled=True  url={_mask(RAW_URL)}  timeout={TIMEOUT:g}s  no_proxy={NO_PROXY or '-'}"
    return "enabled=False（直连；proxy.ini 的 url 为空或 enabled=false）"


if __name__ == "__main__":
    print(describe())
    if ENABLED:
        install()
        print("requests.Session().proxies =", requests.Session().proxies)
