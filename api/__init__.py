# -*- coding: utf-8 -*-
import os as _os
import sys as _sys

# --- [本地补丁] 全局代理：import api 时加载 proxy.ini，让所有 HTTP 请求走代理 ---
# 只要用到 api 包（main.py / do_homework.py / org_login.py / multi_run 派生的子进程），
# 这一步就会先执行，之后创建的每个 requests.Session 都会自动带上代理。
try:
    _ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    if _ROOT not in _sys.path:
        _sys.path.insert(0, _ROOT)
    import proxy_config as _proxy_config
    _proxy_config.install()
except Exception as _exc:  # noqa: BLE001  代理装不上也不能影响主流程
    print(f"[proxy] 初始化失败，按直连运行：{_exc}", file=_sys.stderr)


def formatted_output(_status, _text, _data):
    return {"status": _status, "msg": _text, "data": _data}
