# -*- coding: utf-8 -*-
"""学习通『作业』板块：按链接做，或批量做未交作业。

用法：
    # 1) 按链接（把链接写进 作业列表.txt）
    python do_homework.py -u 手机号 -p 密码
    python do_homework.py -u 手机号 -p 密码 --submit

    # 2) 批量：自动拉取课程「作业」列表，处理未交的
    python do_homework.py -u 手机号 -p 密码 --all --course 266408986 --submit
    python do_homework.py -u 手机号 -p 密码 --all --course 266408986 --limit 1 --submit

说明：--all 不再需要手动传 --enc。脚本会自动走
「stucoursemiddle 302 跳转 → 课程页 #workEnc」两步拿到作业列表 enc，
并**实测能拉出列表后**才缓存到 .homework_enc.json。--enc 仅作手动覆盖。

提交门禁：带 --submit 时，**所有题目都作答成功才提交**。只要有一题没答上
（题库未命中 / 答案为空 / 含附件或上传组件的复杂题被跳过 / 未识别题型被跳过 /
复合题有小问为空），整份作业都不提交，并列出具体是哪几题、为什么。
跳过即「这份不交」，脚本会自动去做下一份。确需强制提交加 --force。

填空题：按页面上真实存在的作答控件逐个填。
  · 2 个空 ↔ 2 个 input：分别写进各自的输入框；
  · N 个空 ↔ N 个 input：按空号（或 DOM 顺序）一一对应；
  · N 个空 ↔ 只有 1 个 input：所有答案用英文分号 `;` 连接后写进这一个框。
"""
import argparse
import html as H
import json
import os
import re
import sys
import time
from urllib.parse import urlparse, parse_qs, unquote

import requests
from bs4 import BeautifulSoup, NavigableString

from api.base import Chaoxing, Account, SessionManager
from api.answer import Tiku
from api.logger import configure_console_logger, logger as log
from api import mathfmt

TYPE_MAP = {
    "单选题": "single", "多选题": "multiple", "判断题": "judgement",
    "填空题": "completion", "简答题": "shortanswer", "计算题": "shortanswer",
    "论述题": "shortanswer", "名词解释": "shortanswer", "其他": "shortanswer",
    # 常见别名，统一按简答（自由文本）处理
    "其他题": "shortanswer", "问答题": "shortanswer", "简述题": "shortanswer",
    "分析题": "shortanswer", "翻译题": "shortanswer", "写作题": "shortanswer",
}
GROUP_TYPENAMES = ("听力题", "阅读题", "视频题", "阅读理解", "完形填空", "完型填空")
ENC_CACHE = ".homework_enc.json"
FORCE_SUBMIT = False   # --force：有未作答题时仍提交（默认 False = 全答上才提交）
HOST = "https://mooc1.chaoxing.com"


def http_get(sess, url, tries=4, **kw):
    """带重试的 GET：学习通经常 ReadTimeout / RemoteDisconnected，退避重试能过。"""
    kw.setdefault("timeout", 30)
    last = None
    for i in range(tries):
        try:
            return sess.get(url, **kw)
        except requests.RequestException as e:
            last = e
            if i < tries - 1:
                wait = 2 * (i + 1)
                log.warning(f"请求失败({i + 1}/{tries})，{wait}s 后重试：{type(e).__name__}")
                time.sleep(wait)
    raise last


def fetch_work_list_enc(sess, course_id, class_id, cpi, host=HOST):
    """完整复刻 chaoxing_hw.py 的两步流程，拿到 work_list_enc（第 2 层 enc）。

    学习通有三层不同的 enc：
      1. course_enc（stuenc）—— stucoursemiddle 302 跳转来的
      2. work_list_enc        —— 课程页 HTML 里 <input id="workEnc"> 隐藏域 ★ 本函数返回这个
      3. 单作业 enc            —— 每条作业 data 属性里的

    do_homework.py 的 list_works 接口（/mooc-ans/mooc2/work/list）需要的是第 2 层。
    """
    # 第 1 步：拿 course_enc（stuenc）和课程页 URL
    mid = (f"{host}/visit/stucoursemiddle"
           f"?courseid={course_id}&clazzid={class_id}"
           f"&cpi={cpi}&ismooc2=1&v=2")
    try:
        r = http_get(sess, mid, allow_redirects=True)
        r.encoding = "utf-8"
        q = parse_qs(urlparse(r.url).query)
        course_enc = (q.get("enc") or [""])[0]
        if not course_enc:
            log.warning(f"[step1] 未能从跳转 URL 拿到 course_enc：{r.url[:200]}")
            return None
        stu_url = r.url
    except Exception as e:
        log.warning(f"[step1] 自动获取 course_enc 网络异常：{e}")
        return None

    # 第 2 步：进入课程页的「作业」标签，从 HTML 隐藏域里拿 work_list_enc
    try:
        # 确保 URL 不带旧的 pageHeader 参数，再加 pageHeader=8（作业标签）
        stu_url_clean = re.sub(r"[?&]pageHeader=[^&]*", "", stu_url)
        stu_url_clean += ("&" if "?" in stu_url_clean else "?") + "pageHeader=8"
        r2 = http_get(sess, stu_url_clean)
        r2.encoding = "utf-8"
        m = re.search(r'id="workEnc"[^>]*value="([0-9a-fA-F]{32})"', r2.text)
        if m:
            return m.group(1)
        log.warning("[step2] 课程页未找到 #workEnc 隐藏域：可能无权访问或页面结构变更")
    except Exception as e:
        log.warning(f"[step2] 获取 work_list_enc 网络异常：{e}")
    return None


def host_of(url):
    """从 URL 取 origin，取不到就用默认域名"""
    m = re.match(r"(https?://[^/]+)", url or "")
    return m.group(1) if m else HOST


def parse_args():
    p = argparse.ArgumentParser(description="学习通作业助手")
    p.add_argument("-u", "--username")
    p.add_argument("-p", "--password")
    p.add_argument("--use-cookies", action="store_true", help="用 cookies.txt 登录（机构账号验证码的替代方案）")
    p.add_argument("-f", "--file", default="作业列表.txt", help="按链接模式使用的文件")
    p.add_argument("--submit", action="store_true", help="真正提交")
    p.add_argument("--all", action="store_true", help="批量模式：拉取作业列表")
    p.add_argument("--course", help="课程 ID（--all 必填）")
    p.add_argument("--enc", help="手动指定作业列表 enc（可选，默认自动获取）")
    p.add_argument("--limit", type=int, default=0, help="最多处理几份作业，0=不限")
    p.add_argument("--list-only", action="store_true", help="只列作业，不做题")
    p.add_argument("--seed", help="种子作业链接：没有 enc 时先用它做一份，从提交返回里拿到课程 enc")
    p.add_argument("--host", help="作业模块域名，默认从种子链接推断，例如 https://mooc1.xuexitong.com")
    p.add_argument("--title", help="只做标题包含这些关键字的作业，多个用逗号分隔，例如：第三次作业")
    p.add_argument("--no-cache", action="store_true", help="关闭答题缓存")
    p.add_argument("--force", action="store_true",
                   help="即使有未作答/含附件跳过的题也提交（默认：全答上才提交）")
    return p.parse_args()


def load_links(path):
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf8") as f:
        for line in f:
            s = line.strip()
            if s and not s.startswith("#"):
                out.append(s)
    return out


def text_with_images(el):
    if el is None:
        return ""
    parts = []
    for item in el.descendants:
        if isinstance(item, NavigableString):
            parts.append(str(item))
        elif getattr(item, "name", None) == "img":
            parts.append(f'<img src="{item.get("src", "")}">')
    return re.sub(r"[\r\t\n]", "", "".join(parts)).strip()


def question_stem_text(div):
    frag = BeautifulSoup(str(div), "lxml")
    for node in frag.find_all("div", class_="stem_answer"):
        node.decompose()
    for node in frag.find_all("input"):
        node.decompose()
    return text_with_images(frag.find("div"))


SUBTYPE_MAP = {0: "single", 1: "multiple", 2: "completion", 3: "judgement", 4: "shortanswer"}


def decode_sub_questions(group_div):
    """解析复合题（听力/阅读）里的小题"""
    subs = []
    for item in group_div.select("div.readComprehensionQues div.reading_answer"):
        item_id = item.get("itemid") or item.get("itemId") or ""
        try:
            qtype_num = int(item.get("qtype") or 0)
        except Exception:
            qtype_num = 0
        title = text_with_images(item.find("div", class_="reader_answer_tit"))
        title = re.sub(r"^\s*\(\d+\)\s*", "", title)
        title = re.sub(r"^\s*[（(][单多判填简][选答]题[)）]\s*", "", title).strip()
        options = []
        for opt in item.select("div.stem_answer div.hoverDiv, div.stem_answer div.answerBg"):
            span = opt.find("span", class_="num_option") or opt.find("span")
            letter = span.get("data") if span else ""
            body = opt.find("div", class_="answer_p")
            options.append(f"{letter}. {text_with_images(body)}")
        subs.append({
            "id": item_id,
            "type": SUBTYPE_MAP.get(qtype_num, "single"),
            "qtype": qtype_num,
            "title": title,
            "options": "\n".join(options),
        })
    return subs


def group_media_ids(group_div):
    ids = []
    for f in group_div.find_all("iframe"):
        for attr in ("data", "objectid"):
            v = f.get(attr)
            if v and re.fullmatch(r"[0-9a-f]{32}", v) and v not in ids:
                ids.append(v)
    return ids


_WHISPER = None


def load_math_format():
    import configparser
    cfg = configparser.ConfigParser()
    try:
        cfg.read("config.ini", encoding="utf8")
        return cfg.getboolean("answer", "math_format", fallback=True)
    except Exception:
        return True


MATH_FORMAT = load_math_format()


def load_asr_config():
    """读取 [asr] 配置；默认本地 faster-whisper，engine=off 可关闭

    [asr]
    engine=local      # local=本地 faster-whisper；remote=远程接口；off=关闭
    model=base        # base 多语言（中英都能转）；只做英语听力可用 base.en 更快更准
    language=auto     # auto=自动检测；en / zh / ja ...
    device=cpu        # cpu / cuda
    compute_type=int8 # int8 最省内存，CI 必选；有显卡可 float16
    ffmpeg=           # 留空则用 PATH 里的 ffmpeg
    """
    import configparser
    cfg = configparser.ConfigParser()
    try:
        cfg.read("config.ini", encoding="utf8")
    except Exception:
        cfg = None
    sec = cfg["asr"] if (cfg and cfg.has_section("asr")) else {}
    engine = (sec.get("engine", "local") or "local").strip().lower()
    if engine in ("off", "none", "false"):
        return None
    asr = {
        "engine": engine,
        "model": (sec.get("model", "base") or "base").strip(),
        "language": (sec.get("language", "auto") or "auto").strip().lower(),
        "device": (sec.get("device", "cpu") or "cpu").strip(),
        "compute_type": (sec.get("compute_type", "int8") or "int8").strip(),
        "ffmpeg": (sec.get("ffmpeg", "") or "").strip(),
        "endpoint": (sec.get("endpoint", "") or "").strip(),
        "key": (sec.get("key", "") or "").strip(),
        "remote_model": (sec.get("remote_model", "whisper-1") or "whisper-1").strip(),
    }
    if engine == "remote" and (not asr["endpoint"] or not asr["key"]):
        print("    [asr] engine=remote 但没配 endpoint/key，跳过转写")
        return None
    if engine == "local":
        try:
            import faster_whisper  # noqa: F401
        except Exception:
            print("    未安装 faster-whisper，无法本地转写（pip install faster-whisper）")
            return None
    return asr


def _local_model(asr):
    global _WHISPER
    if _WHISPER is not None:
        return _WHISPER
    cache_dir = os.path.abspath("_hf")
    os.makedirs(cache_dir, exist_ok=True)
    os.environ.setdefault("HF_HOME", cache_dir)
    from faster_whisper import WhisperModel
    print(f"    加载本地语音模型 {asr['model']}（首次会下载到 _hf/，之后走缓存）...")
    _WHISPER = WhisperModel(
        asr["model"], device=asr["device"], compute_type=asr["compute_type"],
        download_root=os.path.join(cache_dir, "models"),
    )
    return _WHISPER


def transcribe_media(sess, cx, host, objectid, asr):
    """下载音频/视频 -> ffmpeg 转 16k wav -> 本地 Whisper 或远程 ASR"""
    if not asr or not objectid:
        return None
    import tempfile
    import shutil
    import subprocess
    import requests

    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")
    headers = {"User-Agent": ua, "Referer": host + "/"}
    try:
        st = sess.get(f"{host}/ananas/status/{objectid}",
                      params={"k": cx.get_fid(), "flag": "normal"}, headers=headers, timeout=20).json()
    except Exception as e:
        print("    媒体状态获取失败:", str(e)[:80])
        return None
    url = st.get("download")
    if not url:
        print("    媒体没有 download 地址")
        return None
    try:
        raw = sess.get(url, headers=headers, timeout=300).content
    except Exception as e:
        print("    媒体下载失败:", str(e)[:80])
        return None
    suffix = ".mp4" if ".mp4" in url.lower() else ".mp3"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.write(raw)
    tmp.close()
    media_path = tmp.name
    wav_path = media_path + ".wav"
    ffmpeg = asr.get("ffmpeg") or shutil.which("ffmpeg")
    if not ffmpeg:
        print("    没有找到 ffmpeg，无法转码")
        os.unlink(media_path)
        return None
    try:
        subprocess.run([ffmpeg, "-y", "-i", media_path, "-vn", "-ar", "16000", "-ac", "1", wav_path],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900, check=True)
    except Exception as e:
        print("    ffmpeg 转码失败:", str(e)[:80])
        return None
    finally:
        try:
            os.unlink(media_path)
        except Exception:
            pass

    try:
        if asr["engine"] == "remote":
            with open(wav_path, "rb") as f:
                r = requests.post(asr["endpoint"].rstrip("/") + "/audio/transcriptions",
                                  headers={"Authorization": f"Bearer {asr['key']}"},
                                  data={"model": asr["remote_model"]},
                                  files={"file": ("audio.wav", f, "audio/wav")}, timeout=900)
            if r.status_code == 200:
                try:
                    return (r.json() or {}).get("text")
                except Exception:
                    return r.text
            print("    远程转写失败:", r.status_code, r.text[:120])
            return None

        import wave
        import numpy as np
        model = _local_model(asr)
        with wave.open(wav_path, "rb") as w:
            audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
        lang = (asr.get("language") or "auto").strip().lower()
        extra = {} if lang in ("auto", "", "none") else {"language": lang}
        segments, info = model.transcribe(audio, beam_size=5, vad_filter=True, **extra)
        text = " ".join(s.text.strip() for s in segments).strip()
        print(f"    转写完成：{info.duration:.0f}s 音频 -> {len(text)} 字符"
              f"（语言 {getattr(info, 'language', lang)}）")
        return text
    except Exception as e:
        print("    转写异常:", str(e)[:120])
        return None
    finally:
        try:
            os.unlink(wav_path)
        except Exception:
            pass


# 题目里出现这些标记，就认为"含附件/太复杂"，直接不作答（宁可整份不交）
_COMPLEX_ATTR_RE = re.compile(
    r'(?:class|id|name)\s*=\s*["\'][^"\']*(?:attach|upload|file-?input|fujian)[^"\']*["\']', re.I)
_COMPLEX_TEXT = ("上传附件", "附件上传", "插入附件", "点击上传", "拖拽上传", "选择文件", "上传文件")


def split_blank_answer(ans, n):
    """把题库返回的答案切成 n 个空。优先按行，其次按分号/顿号。"""
    text = str(ans or "")
    parts = [p.strip() for p in re.split(r"\r?\n", text) if p.strip()]
    if not parts:
        return [""] * max(n, 1)
    if len(parts) == n:
        return parts
    if len(parts) == 1 and n > 1:
        cand = [p.strip() for p in re.split(r"[；;、]", parts[0]) if p.strip()]
        if len(cand) == n:
            return cand
    if len(parts) > n:
        parts = parts[:n]
    while len(parts) < n:
        parts.append("")
    return parts


def clean_formula(s):
    """填空题按纯文本提交更稳：把 \\ce{}、$...$、\\(...\\) 等公式壳去掉。"""
    s = str(s or "")
    s = re.sub(r"\\ce\{([^{}]*)\}", r"\1", s)
    s = re.sub(r"\$\$?([^$]*)\$\$?", r"\1", s)
    s = re.sub(r"\\\((.+?)\\\)", r"\1", s)
    return s.strip()


# 填空题作答字段的各种已知命名形式（按空号抓，兼容不同版式/固件）
_BLANK_FIELD_PATTERNS = (
    r'answerEditor{qid}(\d+)',        # 新版 UEditor 多空 textarea
    r'name="answer{qid}(\d+)"',       # 纯 input 多空
    r'name="answer{qid}_(\d+)"',      # 下划线变体
    r'name="blank{qid}(\d+)"',        # blank 前缀
    r'name="tiankong{qid}(\d+)"',     # tiankong 前缀
)


def discover_blank_fields(div, qid):
    """扫描题目 DOM，返回 [(空号, 字段名), ...]，按空号升序。

    不同页面/固件对填空题的字段命名不一样，这里把已知形式全扫一遍；
    同一空号若有多个别名（如 blank9991 与 answerEditor9991）会全部保留，
    提交时每个别名都写一遍，避免押错字段。
    """
    html = str(div)
    found = {}
    for pat in _BLANK_FIELD_PATTERNS:
        for m in re.finditer(pat.replace("{qid}", str(qid)), html):
            idx = int(m.group(1))
            raw = m.group(0)
            name = f"answerEditor{qid}{idx}" if raw.startswith("answerEditor") else raw[6:-1]
            bucket = found.setdefault(idx, [])
            if name not in bucket:
                bucket.append(name)
    pairs = []
    for idx in sorted(found):
        for name in found[idx]:
            pairs.append((idx, name))
    return pairs


_CTRL_PREFIXES = ("answerEditor", "answer", "blank", "tiankong", "kong")


def discover_blank_controls(div, qid):
    """按 DOM 顺序找出这道填空题**真实存在**的作答控件（input / textarea）。

    返回 [{"name": 字段名, "index": 空号或 None, "tag": "input"/"textarea"}]：
      · 名字带空号（answerEditor12341 / answer1234_1 / blank1234_2 …）→ index = 空号
      · 只有 answer1234 这种不带空号的 → index = None，表示「所有空共用一个输入框」

    这一步是「两个空写进两个框」的关键：只依据页面里真正有的控件，不猜。
    """
    qid = str(qid)
    out, seen = [], set()
    for el in div.find_all(["input", "textarea"]):
        name = (el.get("name") or el.get("id") or "").strip()
        if not name or name in seen:
            continue
        if name.startswith(("answertype", "tiankongsize")):
            continue
        rest = None
        for pre in _CTRL_PREFIXES:
            if name.startswith(pre):
                rest = name[len(pre):]
                break
        if rest is None or not rest.startswith(qid):
            continue
        tail = rest[len(qid):]
        idx = None
        if tail:
            m = re.fullmatch(r"[_\-]?(\d+)", tail)
            if not m:
                continue          # qid 后面还跟着别的字符，说明不是本题的作答字段
            idx = int(m.group(1))
        seen.add(name)
        out.append({"name": name, "index": idx, "tag": el.name})
    return out


def join_parts(parts):
    """多空答案合成一个字段时的连接规则：英文分号，丢弃空段。"""
    return ";".join(p.strip() for p in parts if str(p or "").strip())


def dirty_or_blank(v, limit=30):
    """预览显示用：空值显示 [空]，公式 SVG 之类的 HTML 只留纯文本。"""
    txt = re.sub(r"<[^>]+>", "", str(v or "")).strip()
    return (txt[:limit] if txt else "[空]")


def count_blank_markers(stem):
    """数题干里的空：____ / ＿＿＿＿，退一步数空的括号（ ）。"""
    n = len(re.findall(r"_{3,}|＿{3,}", stem or ""))
    if not n:
        n = len(re.findall(r"（[ \u3000\t]*）|\([ \u3000\t]*\)", stem or ""))
    return n


def plan_completion_payload(qid, texts, controls, legacy_fields=()):
    """把每个空的答案绑定到真实字段名上，返回 [(字段名, 值), ...]。

    规则（按优先级）：
      1. 识别到多个输入框 → 一个空对一个框，按空号 / DOM 顺序分别写入；
      2. 只识别到一个输入框（无空号）→ 所有答案用 `;` 连接后写进这一个框；
      3. 一个控件都没识别到 → 退回标准命名 answerEditor{qid}{i}（再并上 html 里的别名）。
    """
    n = len(texts)
    if not controls:
        pairs = [(f"answerEditor{qid}{i}", v) for i, v in enumerate(texts, 1)]
        names = {name for name, _ in pairs}
        for idx, name in legacy_fields or []:
            if 1 <= idx <= n and name not in names:
                pairs.append((name, texts[idx - 1]))
                names.add(name)
        return pairs

    idxs = [c["index"] for c in controls]
    if all(i is not None for i in idxs):
        # 全部带空号：按空号排序；缺失的空号补一个标准命名字段
        have = set(idxs)
        for i in range(1, n + 1):
            if i not in have:
                controls.append({"name": f"answerEditor{qid}{i}", "index": i, "tag": "input"})
        controls = sorted(controls, key=lambda c: c["index"])

    if len(controls) == 1:
        # 多问只有 1 个输入框：答案之间用 ; 连接
        v = join_parts(texts) if n > 1 else (texts[0] if texts else "")
        return [(controls[0]["name"], v)]

    pairs = []
    for i, c in enumerate(controls):
        rest = texts[i:]
        if i < len(controls) - 1:
            pairs.append((c["name"], rest[0] if rest else ""))
        else:
            # 框比答案少时，剩下的答案并入最后一个框，仍用 ; 连接
            pairs.append((c["name"], join_parts(rest) if len(rest) > 1 else (rest[0] if rest else "")))
    return pairs


def detect_complex_reason(div):
    """返回非空字符串 = 这题太复杂（含附件/上传组件），应跳过作答。"""
    html = str(div)
    low = html.lower()
    if 'type="file"' in low or "type='file'" in low:
        return "含文件上传控件"
    if _COMPLEX_ATTR_RE.search(html):
        return "含附件/上传组件"
    for kw in _COMPLEX_TEXT:
        if kw in html:
            return f"含「{kw}」"
    return ""


def decode_homework(html_text):
    soup = BeautifulSoup(html_text, "lxml")
    form = soup.find("form")
    action = form.get("action") if form else ""
    fields = {}
    type_values = {}
    if form:
        for inp in form.find_all("input"):
            name = inp.get("name")
            if not name:
                continue
            m_at = re.fullmatch(r"answertype(\d+)", name)
            if m_at:
                type_values[m_at.group(1)] = inp.get("value", "")
                continue
            if re.fullmatch(r"answer\d+", name):
                continue
            fields[name] = inp.get("value", "")
    questions = []
    for div in soup.find_all("div", class_="singleQuesId"):
        qid = div.get("data") or ""
        # 注意：BeautifulSoup 会把属性名统一小写，typeName 实际要按 typename 读
        typename = (div.get("typeName") or div.get("typename") or "").strip()
        atype = type_values.get(qid, "")
        _stem_probe = question_stem_text(div)
        group_like = atype == "19" or typename in GROUP_TYPENAMES

        # ===== 题型判定：typeName > 题干里的「(填空题)」提示 > 隐藏域/题干特征推断 =====
        qtype = TYPE_MAP.get(typename)
        if not qtype:
            for _cn, _en in TYPE_MAP.items():
                if _cn in _stem_probe:
                    qtype = _en
                    break
        if not qtype and fields.get(f"tiankongsize{qid}"):
            qtype = "completion"                      # 有空数隐藏域 → 一定是填空
        if not qtype and re.search(r"_{3,}|＿{3,}|（\s+）|\(\s+\)", _stem_probe):
            qtype = "completion"                      # 题干里有空
        if not qtype and discover_blank_controls(div, qid):
            qtype = "completion"                      # 页面里有填空输入框
        if not qtype and not group_like and div.select("div.stem_answer > div.answerBg"):
            qtype = "single"                          # 有选项 → 按单选猜
        unknown_reason = "" if (qtype or group_like) else \
            f"未识别题型（typeName={typename or '空'}），代码不会作答"
        qtype = qtype or "unknown"

        title = re.sub(r"^\s*(\d+\.?)?\s*[（(]?[单多判填简]答题[)）]?\s*", "", _stem_probe).strip()
        options = []
        for opt in div.select("div.stem_answer > div.answerBg"):
            letter_el = opt.find("span")
            letter = letter_el.get("data") if letter_el else ""
            body = opt.find("div", class_="answer_p")
            options.append(f"{letter}. {text_with_images(body)}")
        complex_reason = detect_complex_reason(div)
        # 填空题：空数 = max(隐藏域 tiankongsize, 最大空号, 实际控件数)
        blanks = 1
        blank_fields = []
        blank_controls = []
        if qtype == "completion":
            blank_controls = discover_blank_controls(div, qid)      # 真实存在的 input/textarea
            blank_fields = discover_blank_fields(div, qid)          # html 里的字段别名（兜底）
            try:
                declared = int(fields.get(f"tiankongsize{qid}", "0") or 0)
            except (TypeError, ValueError):
                declared = 0
            max_idx = max([c["index"] for c in blank_controls if c["index"]] +
                          [i for i, _ in blank_fields] + [0])
            blanks = max(declared, max_idx, len(blank_controls), count_blank_markers(title), 1)
        if group_like:
            subs = decode_sub_questions(div)
            if subs:
                questions.append({
                    "id": qid, "group": True, "type": "group", "answertype": atype or "19",
                    "title": title or f"复合题 {qid}", "options": "",
                    "subs": subs, "media": group_media_ids(div), "answerField": {},
                    "complex": complex_reason, "complex_reason": complex_reason,
                })
                continue
            # 复合题但小题没解析出来：同样按「不会作答」处理，不硬塞一个单选题答案
            unknown_reason = f"复合题（{typename or '听力/阅读'}）小题未解析出来"
            qtype = "unknown"
        reasons = [r for r in (complex_reason, unknown_reason) if r]
        questions.append({"id": qid, "type": qtype, "title": title,
                          "options": "\n".join(options), "answerField": {},
                          "answertype": atype, "blanks": blanks,
                          "blank_fields": blank_fields,
                          "blank_controls": blank_controls,
                          "unknown": bool(unknown_reason),
                          "complex": "；".join(reasons), "complex_reason": "；".join(reasons)})
    return action, fields, questions


def to_submit_value(res, q):
    if not res:
        return ""
    if isinstance(res, list):
        # 填空题的答案是「每个空一条」，用换行拼，后面好按空切开
        res = ("\n" if q.get("type") == "completion" else "").join(str(x) for x in res)
    res = str(res).strip()
    if q["type"] in ("single", "multiple"):
        if re.fullmatch(r"[A-Ha-h]{1,8}", res):
            return "".join(sorted(set(res.upper())))
        for line in q["options"].split("\n"):
            if res and res in line:
                return line[:1]
    if q["type"] == "judgement":
        if res in ("正确", "对", "√", "是", "true", "True"):
            return "true"
        if res in ("错误", "错", "×", "否", "false", "False"):
            return "false"
    return res


def submit_homework(sess, cx, tiku, page_html, url, do_submit, host=HOST):
    action, fields, qs = decode_homework(page_html)
    print(f"  题目数: {len(qs)}")
    if not qs:
        print("  没有解析到题目（可能已提交或页面结构变了）")
        return None
    asr = load_asr_config()
    unanswered = []  # [(题号, 标题, 原因)] 只要非空，--submit 时就不提交
    for i, q in enumerate(qs, 1):
        # 1) 含附件/未识别题型：直接不作答，整份不交
        if q.get("complex"):
            print(f"   Q{i} 跳过（{q['complex_reason']}）：{q.get('title', '')[:40]}")
            q.setdefault("answerField", {})[f'answer{q["id"]}'] = ""
            unanswered.append((i, q.get("title", ""), q["complex_reason"]))
            continue

        if q.get("group"):
            transcript = None
            for oid in q.get("media") or []:
                transcript = transcribe_media(sess, cx, host, oid, asr)
                if transcript:
                    print(f"    已转写媒体 {oid[:8]}…：{transcript[:80]}…")
                    break
            if q.get("media") and not transcript:
                print("    （未配置/无法转写音频，听力小题只能按选项语义猜）")
            context = (f"（听力/视频原文：{transcript}）\n" if transcript else "")
            obj = {}
            blanks = 0
            for j, sub in enumerate(q["subs"], 1):
                sub_q = dict(sub)
                sub_q["title"] = context + sub["title"]
                ans = to_submit_value(tiku.query(sub_q), sub)
                sub["answer"] = ans
                val = ans
                if sub.get("qtype") == 3:
                    val = str(ans).strip().lower() in ("true", "正确", "对", "1")
                obj[sub["id"]] = {"type": sub.get("qtype", 0), "answer": val}
                if not str(ans).strip():
                    blanks += 1
                    print(f"   Q{i}.{j} ({sub['type']}) -> [空] 未作答")
                else:
                    print(f"   Q{i}.{j} ({sub['type']}) -> {ans}")
            q["answerField"][f'answer{q["id"]}'] = json.dumps([obj], ensure_ascii=False)
            if blanks:
                unanswered.append((i, q.get("title", ""), f"复合题有 {blanks} 个小题未作答"))
        elif q["type"] == "completion":
            # 填空题：答案按空切开，再逐个写进页面里真实存在的输入框
            ans = to_submit_value(tiku.query(dict(q)), q)
            controls = q.get("blank_controls") or []
            n = q.get("blanks") or 1
            if len(controls) > n:
                n = len(controls)          # 页面上的框比声明的空多，以页面为准
                q["blanks"] = n
            texts = [clean_formula(p) for p in split_blank_answer(ans, n)]
            if MATH_FORMAT:
                texts = [mathfmt.to_html(t) for t in texts]
            pairs = plan_completion_payload(q["id"], texts, controls, q.get("blank_fields") or [])
            q["blank_pairs"] = pairs          # 提交与终检都用这份「字段名 -> 值」
            missing = sum(1 for t in texts if not t.strip())
            shown = " | ".join(f"{name}={dirty_or_blank(v)}" for name, v in pairs)
            print(f"   Q{i} (填空 x{n}, {len(pairs)} 个字段) -> {shown}")
            if missing:
                unanswered.append((i, q.get("title", ""), f"填空题有 {missing}/{n} 个空未作答"))
        else:
            ans = to_submit_value(tiku.query(dict(q)), q)
            if q["type"] == "shortanswer" and MATH_FORMAT:
                ans = mathfmt.to_html(ans)
            q["answerField"][f'answer{q["id"]}'] = ans
            if not str(ans).strip():
                print(f"   Q{i} ({q['type']}) -> [空] 未作答")
                unanswered.append((i, q.get("title", ""), "题库未命中 / 答案为空"))
            else:
                print(f"   Q{i} ({q['type']}) -> {str(ans)[:120]}")

    if not do_submit:
        if unanswered:
            print(f"  预览：有 {len(unanswered)} 题不会作答（--submit 时整份都不会提交）")
        print("  预览结束")
        return None

    # 2) 带 --submit 时的硬性门禁：全答上才交
    if unanswered:
        print("=" * 60)
        print(f"  共 {len(unanswered)} 题未作答，按规则【不提交】本次作业：")
        for idx, title, reason in unanswered:
            print(f"    Q{idx} {str(title)[:36]} -> {reason}")
        if not FORCE_SUBMIT:
            print("  这解释了为什么不交：全部题目作答后才提交。确需强制提交请加 --force")
            return None
        print("  已指定 --force，仍继续提交（未作答题目会以空答案提交）")

    payload = dict(fields)
    payload["pyFlag"] = ""
    payload["answerwqbid"] = ",".join(q["id"] for q in qs) + ","
    for q in qs:
        if q.get("group"):
            payload[f'answer{q["id"]}'] = q["answerField"][f'answer{q["id"]}']
            payload[f'answertype{q["id"]}'] = q.get("answertype") or "19"
            for sub in q["subs"]:
                payload[f'answer{q["id"]}{sub["id"]}'] = sub.get("answer", "")
            continue
        tl = q.get("answertype") or {"single": "0", "multiple": "1", "completion": "2",
                                       "judgement": "3", "shortanswer": "4"}.get(q["type"], "0")
        payload[f'answertype{q["id"]}'] = tl
        if q["type"] == "completion":
            # 只写 plan_completion_payload 算好的真实字段：
            #   多框 → 一空一框；单框多空 → "a;b"；没识别到控件 → answerEditor{qid}{i}
            for name, v in (q.get("blank_pairs") or []):
                payload[name] = v
        else:
            payload[f'answer{q["id"]}'] = q["answerField"].get(f'answer{q["id"]}', "")

    # 3) 提交前终检：不看中间判断，只核对最终 payload 里每道题是否真有非空答案
    holes = []
    for q in qs:
        if q.get("complex"):
            continue  # 复杂题前面已经拦过
        qid = q["id"]
        if q.get("group"):
            keys = [f'answer{qid}{sub["id"]}' for sub in q["subs"]]
        elif q["type"] == "completion":
            # 终检只看「实际写进 payload 的那几个字段」
            keys = [name for name, _ in (q.get("blank_pairs") or [])]
            if not keys:
                keys = [f'answerEditor{qid}{i}' for i in range(1, (q.get("blanks") or 1) + 1)]
        else:
            keys = [f'answer{qid}']
        present = [k for k in keys if k in payload]
        if not present:
            holes.append((qid, "没有匹配到任何作答字段"))
        elif not any(str(payload[k]).strip() for k in present):
            holes.append((qid, "作答字段全部为空"))

    if holes:
        print("=" * 60)
        print(f"  提交前终检未通过：{len(holes)} 题没有有效答案，按规则【不提交】本次作业：")
        for qid, why in holes:
            print(f"    题目 {qid} -> {why}")
        if not FORCE_SUBMIT:
            print("  这份作业将被跳过。确需强制提交请加 --force")
            return None
        print("  已指定 --force，仍继续提交")

    try:
        sess.get(host + "/mooc-ans/work/validate",
                 params={"courseId": payload.get("courseId", ""),
                         "classId": payload.get("classId", ""),
                         "cpi": payload.get("cpi", "")})
    except Exception:
        pass

    full = action if action.startswith("http") else host + action
    if "ua=" not in full:
        full += ("&" if "?" in full else "?") + "ua=pc&formType=post&saveStatus=1&version=1"
    r = sess.post(full, data=payload, headers={
        "X-Requested-With": "XMLHttpRequest",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": host,
    })
    print("  提交:", r.status_code, r.text[:200])
    try:
        j = r.json()
    except Exception:
        return None
    # 注意：提交返回里的 enc 是「课程 enc」（第 1 层），而 list_works 需要的是
    # 「作业列表 enc」（第 2 层，课程页 #workEnc）。写进同一份缓存会让下次 --all
    # 直接命中一个无效 enc（表现为「无权限」），所以这里不再写缓存。
    for field in ("url", "backUrl"):
        m = re.search(r"[?&]enc=([0-9a-f]{32})", str(j.get(field, "")))
        if m:
            log.debug(f"提交返回的课程 enc（仅记录，不参与列表 enc 缓存）: {m.group(1)}")
    if j.get("status") and j.get("stuStatus") == 5:
        try:
            cx._record_failed_work("作业", "", url, qs)
        except Exception:
            pass
    return j


def cache_enc(course_id, enc, uid=""):
    try:
        data = {}
        if os.path.exists(ENC_CACHE):
            data = json.load(open(ENC_CACHE, encoding="utf8"))
        data[f"{uid}:{course_id}"] = enc
        json.dump(data, open(ENC_CACHE, "w", encoding="utf8"))
    except Exception:
        pass


def get_cached_enc(course_id, uid=""):
    try:
        data = json.load(open(ENC_CACHE, encoding="utf8"))
        return data.get(f"{uid}:{course_id}")
    except Exception:
        return None


def parse_work_page(html_text):
    items = []
    for li in re.findall(r'<li onclick="goTask\(this\);".*?</li>', html_text, re.S):
        data = re.search(r'data="([^"]+)"', li)
        title = re.search(r'overHidden2 fl">(.*?)</p>', li, re.S)
        status = re.search(r'status fl">(.*?)</p>', li, re.S)
        if data:
            items.append({
                "url": H.unescape(data.group(1)),
                "title": H.unescape(title.group(1)).strip() if title else "",
                "status": H.unescape(status.group(1)).strip() if status else "",
            })
    return items


def list_works(sess, course_id, class_id, user_id, enc, host=HOST):
    """翻页拉取全部作业（每页 12 条，页码参数 pageNum）"""
    items, seen, page = [], set(), 1
    while True:
        r = http_get(sess, host + "/mooc-ans/mooc2/work/list",
                     params={"courseId": course_id, "classId": class_id, "userId": user_id,
                             "enc": enc, "pageNum": page})
        if page == 1 and ("无权限" in r.text or "用户登录" in r.text or "passport2" in r.text):
            return None
        batch = parse_work_page(r.text)
        if not batch:
            break
        for it in batch:
            if it["url"] not in seen:
                seen.add(it["url"])
                items.append(it)
        m = re.search(r"pageNum\s*:\s*(\d+)", r.text)
        total_pages = int(m.group(1)) if m else 1
        if page >= total_pages:
            break
        page += 1
    return items


def uncache_enc(course_id, uid=""):
    try:
        if not os.path.exists(ENC_CACHE):
            return
        data = json.load(open(ENC_CACHE, encoding="utf8"))
        if data.pop(f"{uid}:{course_id}", None) is not None:
            json.dump(data, open(ENC_CACHE, "w"))
    except Exception:
        pass


def resolve_enc(sess, course, uid, host=HOST, explicit=None):
    """拿到一个「真的能拉出作业列表」的 enc。

    顺序：--enc 显式 > 自动获取（课程页 #workEnc）> 本地缓存兜底。
    自动获取放前面，是因为拿过期/错误的缓存 enc 去试探会被服务端重置连接
    （RemoteDisconnected），还会连累后面的请求；而自动获取只需两次 GET，稳定。
    每个候选都会实跑一次 list_works 验证，无效的立刻丢弃。
    """
    cid, clz, cpi = course["courseId"], course["clazzId"], course["cpi"]

    def try_one(enc, src):
        if not enc:
            return None, None
        try:
            items = list_works(sess, cid, clz, uid, enc, host)
        except requests.RequestException as e:
            print(f"验证 enc 时网络异常（来源: {src}）: {type(e).__name__}")
            return None, None
        if items is not None:
            print(f"列表 enc 可用（来源: {src}）: {enc}")
            cache_enc(cid, enc, uid)
            return enc, items
        print(f"列表 enc 无效，已跳过（来源: {src}）: {enc}")
        return None, None

    if explicit:
        enc, items = try_one(explicit, "--enc")
        if enc:
            return enc, items

    print("自动获取作业列表 enc（stucoursemiddle 跳转 → 课程页 #workEnc）…")
    auto = fetch_work_list_enc(sess, cid, clz, cpi, host)
    if auto and auto != explicit:
        enc, items = try_one(auto, "自动获取")
        if enc:
            return enc, items

    cached = get_cached_enc(cid, uid)
    if cached and cached not in (explicit, auto):
        print("自动获取失败，尝试本地缓存…")
        enc, items = try_one(cached, "缓存")
        if enc:
            return enc, items
        uncache_enc(cid, uid)

    return None, None


def main():
    args = parse_args()
    global FORCE_SUBMIT
    FORCE_SUBMIT = args.force
    configure_console_logger("INFO")
    tiku = Tiku()
    tiku.config_set({})
    tiku = tiku.get_tiku_from_config()
    tiku.init_tiku()
    if args.no_cache:
        tiku.USE_CACHE = False
        print("已关闭答题缓存（--no-cache）")
    if tiku.DISABLE:
        print("题库未启用，检查 config.ini")
        sys.exit(1)

    cx = Chaoxing(account=Account(args.username or "", args.password or ""), tiku=tiku)
    sess = SessionManager.get_session()
    if args.use_cookies:
        from api.cookies import use_cookies
        sess.cookies.update(use_cookies())
        print("已加载 cookies.txt（如失效请重新导出）")
    else:
        if not args.username or not args.password:
            print("需要 -u/-p，或用 --use-cookies")
            sys.exit(1)
        if not cx.login().get("status"):
            print("登录失败")
            sys.exit(1)
        print("登录成功")

    if args.all:
        if not args.course:
            print("--all 模式需要 --course 课程ID")
            sys.exit(1)
        course = next((c for c in cx.get_course_list() if c["courseId"] == str(args.course)), None)
        if not course:
            print("课程列表里找不到该课程")
            sys.exit(1)
        uid = cx.get_uid()
        seed = args.seed

        # 域名：--host > 种子链接推断 > 默认 chaoxing
        host = HOST
        if args.host:
            host = args.host.rstrip("/")
            if not host.startswith("http"):
                host = "https://" + host
        elif seed:
            host = host_of(seed)
        print(f"作业域名: {host} | 账号 uid: {uid}")

        # ===== enc 自动解析：--enc > 缓存 > 自动获取，逐个实测 =====
        enc, items = resolve_enc(sess, course, uid, host, args.enc)

        # ===== 种子模式（全部失败时的兜底）=====
        if enc is None:
            if not seed:
                links_in_file = load_links(args.file)
                if links_in_file:
                    seed = links_in_file[0]
                    host = host_of(seed)
                    print(f"自动获取 enc 失败，改用 {args.file} 里第一条作业作为种子")

            if seed:
                print("=" * 70)
                print("[seed] 先用种子作业换取课程 enc")
                print(f"       {seed[:110]}")
                r0 = sess.get(seed, allow_redirects=True)
                if r0.status_code == 200:
                    if not args.submit:
                        print("  注意：不带 --submit 时只预览，拿不到 enc；加 --submit 才会真正提交")
                    submit_homework(sess, cx, tiku, r0.text, seed, args.submit, host)
                enc, items = resolve_enc(sess, course, uid, host, None)

        if enc is None:
            print("无法获取可用的作业列表 enc。")
            print("  1) 确认 cookies/账号能正常打开这门课")
            print("  2) 手动指定：--enc <32位 enc>")
            print("  3) 种子模式：--seed <任意作业链接> --submit")
            sys.exit(1)
        todo = [x for x in items if x["status"] in ("未交", "待重做")]
        print(f"作业共 {len(items)} 条，未交/待重做 {len(todo)} 条")
        for it in items:
            print(f"  [{it['status']}] {it['title']}")
        if args.title:
            kws = [k.strip() for k in args.title.split(",") if k.strip()]
            todo = [x for x in todo if any(k in x["title"] for k in kws)]
            print(f"按标题 {args.title} 过滤后剩 {len(todo)} 条：")
            for it in todo:
                print(f"  -> [{it['status']}] {it['title']}")
            if not todo:
                print("没有匹配的未交作业（已完成的不在待做列表里）")
                return
        if args.list_only:
            return
        if args.limit:
            todo = todo[:args.limit]
        submitted = skipped = 0
        for idx, it in enumerate(todo, 1):
            print("=" * 70)
            print(f"[{idx}/{len(todo)}] {it['title']}")
            r = sess.get(it["url"], allow_redirects=True)
            res = submit_homework(sess, cx, tiku, r.text, it["url"], args.submit,
                                  host_of(it["url"]))
            if args.submit:
                if res is None:
                    skipped += 1
                    print("  → 这份跳过，继续下一份")
                else:
                    submitted += 1
        if args.submit:
            print("=" * 70)
            print(f"批量结束：已提交 {submitted} 份，跳过 {skipped} 份")
        return

    links = load_links(args.file)
    print(f"共 {len(links)} 条链接，模式：{'提交' if args.submit else '预览'}")
    for idx, url in enumerate(links, 1):
        print("=" * 70)
        print(f"[{idx}/{len(links)}] {url[:110]}")
        if "/mycourse/stu" in url:
            print("  这是课程页面，不是作业本身。请在学习通里点开具体作业，复制它的地址")
            print("  （应形如 .../mooc-ans/mooc2/work/dowork?...workId=...&enc=...）")
            continue
        r = sess.get(url, allow_redirects=True)
        if r.status_code != 200:
            print("  打开失败:", r.status_code)
            continue
        submit_homework(sess, cx, tiku, r.text, url, args.submit, host_of(url))


if __name__ == "__main__":
    main()