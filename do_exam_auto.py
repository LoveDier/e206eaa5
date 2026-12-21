# -*- coding: utf-8 -*-
"""
do_exam_auto.py —— 考试自动作答（CLI）
流程：requests 登录 -> 找考试 -> selenium 过一次滑块验证码进入试卷
      -> requests 逐题作答（AI/题库）-> 交卷
无法识别的题型/答不出的题：记账并跳过，继续下一题。

分级处理规则（--all 串行刷全课时）：
  · 进卷时碰到程序判断不了的情况（人脸识别/活体检测、要求手机 APP、停在须知页、
    页面根本没有题目……）-> 整场跳过，不交空卷，直接去做下一场
  · 某道题题型不认识或题库给不出答案 -> 跳过该题继续答后面的，但**本场不交卷**，
    已答的题都已逐题暂存，直接转下一场（下次回来可以接着答）
  · 全部题目都识别得出来且都有答案 -> 正常交卷，然后进下一场
  想让「有漏题也照交」加 --submit-partial。

用法：
    python do_exam_auto.py -u 账号 -p 密码 -c 265939074 -e 11243610 --dry
    python do_exam_auto.py -u 账号 -p 密码 -c 265939074 -e 11243610
    python do_exam_auto.py ... --no-submit      # 答完不交卷
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from html import unescape

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from api.base import Chaoxing, Account, SessionManager  # noqa: E402
from api.logger import configure_console_logger  # noqa: E402

HOST = "https://mooc1.chaoxing.com"
TYPE_MAP = {
    "单选题": "single", "多选题": "multiple", "判断题": "judgement", "填空题": "completion",
    "简答题": "short", "论述题": "short", "名词解释": "short", "计算题": "short",
    "问答题": "short", "分析题": "short", "材料题": "short", "其他题": "short",
}


def txt(s: str) -> str:
    s = re.sub(r"<br\s*/?>", "\n", s or "")
    s = re.sub(r"<[^>]+>", "", s)
    return unescape(s).replace("\xa0", " ").strip()


def parse_paper(html: str) -> dict | None:
    """解析当前题页：题目 id / 题型 / 题干 / 选项 / 提交表单"""
    m = re.search(r'<form id="submitTest" action="([^"]+)"', html)
    if not m:
        return None
    action = unescape(m.group(1))
    if action.startswith("/"):
        action = "https://mooc1.chaoxing.com" + action
    form_html = html[m.start():]
    end = form_html.find("</form>")
    if end > 0:
        form_html = form_html[:end]
    fields: dict[str, str] = {}
    for im in re.finditer(r"<input[^>]*>", form_html):
        s = im.group(0)
        nm = re.search(r'name="([^"]*)"', s)
        vl = re.search(r'value="([^"]*)"', s)
        if nm:
            fields[nm.group(1)] = unescape(vl.group(1)) if vl else ""
    qid = fields.get("questionId") or ""
    if not qid:
        return None
    tname = fields.get(f"typeName{qid}") or ""
    # 题干
    stem = ""
    sm = re.search(r'class="mark_name colorDeep"[^>]*>(.*?)</h3>', html, re.S)
    if sm:
        block = sm.group(1)
        dm = re.search(r'<div style="overflow:\s*hidden;">(.*?)</div>', block, re.S)
        if dm:
            block = dm.group(1)
        else:
            block = re.sub(r'<span class="colorShallow".*?</span>', "", block, flags=re.S)
        stem = re.sub(r"\s+", " ", txt(block)).strip()
    # 选项：data 是真实键，num_option 是打乱后显示的字母
    # 注意：单选题 class=addChoice / num_option，多选题 class=addMultipleChoice / num_option_dx
    options: list[dict] = []
    for om in re.finditer(
            r'<span data="([^"]*)" qid="[^"]*" class="add(?:Multiple)?Choice[^"]*"[^>]*>\s*([^<]*)</span>\s*'
            r'<div class="fl answer_p">(.*?)</div>', html, re.S):
        options.append({"data": om.group(1).strip(), "show": txt(om.group(2)),
                        "text": txt(om.group(3))})
    if not options:                       # 判断题等结构可能不同
        for om in re.finditer(r'<div class="clearfix answerBg[^"]*"[^>]*onclick="add(?:Multiple)?Choice\(this\);?"[^>]*>'
                              r'(.*?)</div>\s*</div>', html, re.S):
            seg = om.group(1)
            dm = re.search(r'data="([^"]*)"', seg)
            nm2 = re.search(r'num_option[^>]*>\s*([^<]*)<', seg)
            tm = re.search(r'class="fl answer_p">(.*?)<', seg, re.S)
            options.append({"data": dm.group(1) if dm else "",
                            "show": txt(nm2.group(1)) if nm2 else "",
                            "text": txt(tm.group(1)) if tm else txt(seg)})
    # 答案隐藏域的真实 name：单选/判断是 answer{qid}，多选题是 answers{qid}（带 s）
    answer_field = ""
    am = re.search(r'<input[^>]*id="answer%s"[^>]*>' % re.escape(qid), html)
    if am:
        nm = re.search(r'name="([^"]*)"', am.group(0))
        answer_field = nm.group(1) if nm else ""
    if not answer_field:
        answer_field = f"answer{qid}"
    return {"action": action, "fields": fields, "qid": qid, "type_name": tname,
            "stem": stem, "options": options, "answer_field": answer_field,
            "score": fields.get(f"score{qid}", ""), "html": html}


def q_info_of(p: dict) -> dict | None:
    t = TYPE_MAP.get(p["type_name"].strip())
    if not t:
        return None
    if t in ("single", "multiple"):
        opts = "\n".join(f'{o["show"]}. {o["text"]}' for o in p["options"])
        return {"type": t, "title": p["stem"], "options": opts}
    return {"type": t, "title": p["stem"], "options": ""}


class ExamRunner:
    def __init__(self, user: str, pwd: str):
        self.cx = Chaoxing(account=Account(user, pwd))
        r = self.cx.login()
        if not r.get("status"):
            raise SystemExit(f"登录失败 {r}")
        self.sess = SessionManager.get_session()
        self.tiku = None

    def _tikus(self) -> list:
        """按 --provider 顺序构造多个题库源，前者无答案时自动降级"""
        if self.tiku is not None:
            return self.tiku
        import api.answer as A
        names = [x.strip() for x in str(getattr(self, "provider", "TikuGo")).split(",") if x.strip()]
        self.tiku = []
        for name in names:
            cls = getattr(A, name, None)
            if cls is None:
                print(f"[题库] 跳过未知源 {name}")
                continue
            try:
                t = cls()
                t.init_tiku()
                self.tiku.append(t)
                print(f"[题库] 启用 {type(t).__name__}")
            except Exception as e:
                print(f"[题库] {name} 初始化失败: {type(e).__name__} {e}")
        if not self.tiku:
            print("[题库] 无可用源，全部题目将跳过")
        return self.tiku

    def answer_of(self, p: dict) -> tuple[str, str]:
        """返回 (要写入 answer{qid} 的值, 说明)"""
        info = q_info_of(p)
        if info is None:
            return "", f"未识别题型[{p['type_name']}]"
        reasons = []
        for t in self._tikus():
            raw = None
            for _ in range(2):
                try:
                    raw = t.query(info)
                except Exception as e:
                    reasons.append(f"{type(t).__name__}异常{type(e).__name__}")
                    raw = None
                if raw:
                    break
                time.sleep(1.0)
            if not raw:
                reasons.append(f"{type(t).__name__}无答案")
                continue
            raw = str(raw).strip()
            if info["type"] in ("single", "multiple", "judgement"):
                picked = self.match_options(raw, p)
                if picked:
                    return picked, f"{type(t).__name__}: {raw} -> {picked}"
                reasons.append(f"{type(t).__name__}对不上({raw})")
                continue
            if info["type"] == "completion":
                return blank_json(raw), f"{type(t).__name__}: {raw} -> 填空JSON"
            return raw, f"{type(t).__name__}: {raw}"
        return "", "；".join(reasons[:3]) or "无答案"

    @staticmethod
    def match_options(raw: str, p: dict) -> str:
        opts = p["options"]
        # 1) 按显示字母匹配（A/B/C/D 或 多个）
        letters = re.findall(r"[A-H]", raw.upper())
        hit = []
        for L in letters:
            for o in opts:
                if o["show"].upper() == L and o["data"] not in hit:
                    hit.append(o["data"])
        if hit and len(hit) == len(set(letters)):
            return "".join(sorted(hit))   # 多选按字母序，符合超星存储习惯
        # 2) 按选项文本匹配
        hit = []
        for o in opts:
            t = o["text"].strip()
            if t and t in raw and o["data"] not in hit:
                hit.append(o["data"])
        if hit:
            return "".join(sorted(hit))
        # 3) 判断题：正确/错误
        if raw in ("正确", "对", "√", "是", "T", "True", "true"):
            for o in opts:
                if any(k in o["text"] for k in ("正确", "对", "√", "是")):
                    return o["data"]
        if raw in ("错误", "错", "×", "否", "F", "False", "false"):
            for o in opts:
                if any(k in o["text"] for k in ("错误", "错", "×", "否")):
                    return o["data"]
        return ""


_TIME_MARKS = {
    "submit_limit": r'id="submitLimitTime"[^>]*value="(\d+(?:\.\d+)?)"',
    "limit_time": r'id="limitTime"[^>]*value="(\d+(?:\.\d+)?)"',
    "receive": r'id="receiveTime"[^>]*value="(\d{10,})"',
    "rentry": r'id="rentryExamTime"[^>]*value="(\d{10,})"',
    "upload": r'id="uploadTimeStamp"[^>]*value="(\d{10,})"',
}


def parse_time_marks(html):
    """从试卷页抓交卷时间锁相关标记。

    这些是 id 而不是 name，parse_paper 的 fields 收不到，必须单独正则抓：
      submitLimitTime  交卷前至少要考多少分钟（通常是 10）
      limitTime        本场考试总时长（分钟，常见 60）
      receiveTime      服务器发卷时刻（毫秒时间戳）≈ 开考时间
      uploadTimeStamp  页面渲染时的服务器当前时间（毫秒），用来对齐服务器时钟
    """
    marks = {"submit_limit": 10.0, "limit_time": 0.0, "receive_ms": 0, "upload_ms": 0}
    for key, pat in _TIME_MARKS.items():
        m = re.search(pat, html or "")
        if not m:
            continue
        try:
            if key == "submit_limit":
                marks["submit_limit"] = float(m.group(1))
            elif key == "limit_time":
                marks["limit_time"] = float(m.group(1))
            elif key in ("receive", "rentry"):
                marks["receive_ms"] = marks["receive_ms"] or int(m.group(1))
            elif key == "upload":
                marks["upload_ms"] = int(m.group(1))
        except Exception:
            continue
    return marks


def plan_submit_wait(msg, marks, page_at, pad=(90, 240)):
    """算出「还得等多久才能交卷」，并叠加随机富余量。

    返回 (need_seconds, wait_seconds, note)。need 是纯粹的时间缺口（可能 <= 0）；
    wait 在 need 之上再加 90~240 秒随机量，让每次尝试的节奏都不一样，避免被判定为脚本轮询。

    时间基准优先用服务器时钟：receiveTime(开考) 与 uploadTimeStamp(页面渲染时的服务器现在)。
    """
    import random as _random

    limit_min = float(marks.get("submit_limit") or 10)
    m = re.search(r"(\d+(?:\.\d+)?)\s*分钟", str(msg or ""))
    if m:  # 以服务器这次返回的说法为准
        try:
            limit_min = float(m.group(1))
        except Exception:
            pass

    elapsed = None
    if marks.get("receive_ms") and marks.get("upload_ms") and page_at:
        server_now_ms = marks["upload_ms"] + (time.time() - page_at) * 1000.0
        elapsed = max((server_now_ms - marks["receive_ms"]) / 1000.0, 0.0)
    elif page_at:
        elapsed = max(time.time() - page_at, 0.0)  # 兜底：只算本次进卷以来（偏小=更保守）

    need = limit_min * 60.0 - (elapsed or 0.0)
    extra = _random.randint(*pad)
    if need > 0:
        wait = need + extra                      # 缺口 + 1.5~4 分钟随机富余
    else:
        wait = float(_random.randint(30, 90))    # 已经够时长了：小等一下再交，别贴脸连发

    total_min = float(marks.get("limit_time") or 0)
    rushed = False
    if total_min > 0 and elapsed is not None:
        left = total_min * 60.0 - elapsed
        if left < 90:                            # 快到本场截止时间了，直接交，不能再等
            wait = 0.0
            rushed = True
        else:
            wait = min(wait, left - 60.0)        # 留 60 秒余量

    parts = [f"服务器要求开考满 {limit_min:.0f} 分钟才能交卷"]
    if elapsed is not None:
        parts.append(f"已考 {elapsed / 60:.1f} 分钟")
        parts.append(f"还差 {max(need, 0) / 60:.1f} 分钟")
    if rushed:
        parts.append("本场剩余时间已不足 90 秒，立即提交")
    else:
        parts.append(f"随机富余 {max(wait - max(need, 0.0), 0.0) / 60:.1f} 分钟")
        parts.append(f"合计等 {wait / 60:.1f} 分钟后提交")
    return need, wait, "；".join(parts)


_BLOCKER_HINTS = (
    ("人脸识别", "人脸识别核验"),
    ("活体检测", "活体检测"),
    ("拍照验证", "拍照验证"),
    ("屏幕共享", "屏幕共享监考"),
    ("下载考试客户端", "要求安装考试客户端"),
    ("请使用学习通APP", "要求用手机APP作答"),
    ("请在手机端", "要求用手机作答"),
    ("客户端版本过低", "客户端版本过低"),
    ("考试已结束", "考试已结束"),
    ("您已交卷", "本场已交卷"),
    ("已提交过", "本场已提交过"),
)


def detect_blocker(page_html) -> str:
    """识别程序没法自动处理的拦路页/状态，返回中文原因；'' 表示没发现。

    这类情况一律「跳过本场、去做下一场」，不要硬着头皮交一份空卷。
    """
    t = txt(page_html or "")
    for kw, name in _BLOCKER_HINTS:
        if kw in t:
            return name
    return ""


def _click_any(dr, selectors, pause=1.0) -> bool:
    """按顺序尝试点击，点到第一个可见元素就返回 True（页面版式在不同状态/固件下不一样）"""
    for sel in selectors:
        try:
            els = dr.find_elements("css selector", sel)
        except Exception:
            continue
        for el in els:
            try:
                if el.is_displayed():
                    dr.execute_script("arguments[0].click();", el)
                    time.sleep(pause)
                    return True
            except Exception:
                continue
    return False


def enter_exam_browser(user, pwd, course_id, exam_id, dr=None) -> tuple:
    """用 selenium 过滑块验证，返回 (试卷页 URL, cookies)。
    dr 传入已有 driver 则复用（--all 串行跑多场时省启动、少风控），不负责 quit。

    页面有两种形态，必须都能进：
      · 首次进考：有《考试承诺书》勾选 .face_agreement -> 开始考试 #startBtn
      · 已开考过（上次答完没交卷，回来补交）：没有承诺书，直接是「继续考试」入口
    """
    import exam_slider as S
    cx = Chaoxing(account=Account(user, pwd))
    assert cx.login().get("status")
    jar = list(SessionManager.get_session().cookies)
    courses = {str(c["courseId"]): c for c in cx.get_course_list()}
    c = courses[str(course_id)]
    own = dr is None
    if own:
        dr = S.make_driver()
    S.inject_cookies(dr, jar)
    dr.get(f"{HOST}/exam-ans/exam/test/examcode/examnotes?courseId={course_id}"
           f"&classId={c['clazzId']}&examId={exam_id}&cpi={c['cpi']}")
    time.sleep(2.5)

    if "reVersionTestStartNew" in (dr.current_url or ""):
        print("[进卷] 已直接落在试卷页")
    else:
        # 承诺书勾选：已开考的场次没有这个元素，点不到就跳过
        if _click_any(dr, [".face_agreement", "#face_agree", ".agreement-check"], 0.6):
            print("[进卷] 已勾选考试承诺书")
        # 开始/继续考试按钮
        if _click_any(dr, ["#startBtn", "#startExamBtn", ".startBtn", ".cx_study_btn",
                           "a[href*='reVersionTestStartNew']"], 2.5):
            print("[进卷] 已点击开始/继续考试")
        else:
            print("[进卷] 没找到开始按钮，尝试直接读当前页 URL")
        # 「上次作答未交卷，是否继续」之类的确认弹窗
        if _click_any(dr, ["#confirmEnterWin .confirm", ".confirmEnterWin .confirm",
                           ".maskDiv .confirm", "#popup .confirm"], 3.0):
            print("[进卷] 已确认继续上次作答")
        else:
            time.sleep(2)

    if S.wait_captcha(dr, 10):
        print("[验证码] 开始滑块求解 ...")
        ok = S.solve_slider(dr)
        print("[验证码]", "通过" if ok else "失败")
        time.sleep(2.5)
    url = dr.current_url
    cookies = dr.get_cookies()
    if own:
        dr.quit()
    return url, cookies


def blank_json(raw: str) -> str:
    """填空答案 -> 超星要求的 JSON 数组字符串 [{"name":1,"content":".."},..]
    题库常把多个空的答案用 ；/;/换行 连接，这里按空号拆开；只有一个空就原样"""
    parts = [x.strip() for x in re.split(r"[;；\n]+", str(raw)) if x.strip()]
    if not parts:
        return ""
    return json.dumps([{"name": i + 1, "content": p} for i, p in enumerate(parts)],
                      ensure_ascii=False)



def _driver(a):
    """全程复用一个浏览器实例（少启动、少风控）；挂到 a 上便于跨场次续用。"""
    dr = getattr(a, "_dr", None)
    if dr is None:
        import exam_slider as S
        dr = S.make_driver()
        a._dr = dr
    return dr


def _drop_driver(a):
    dr = getattr(a, "_dr", None)
    a._dr = None
    if dr is not None:
        try:
            dr.quit()
        except Exception:
            pass


def run_exam(a, exam_id, url0=None, work=None) -> dict:
    """执行一场考试：进卷(过滑块) -> 逐题作答并保存 -> 交卷。
    返回 {'exam_id','total','ok','submitted','error','workdir'}；异常向外抛。"""
    res = {"exam_id": str(exam_id), "total": 0, "ok": 0, "submitted": False,
           "skipped": "", "bad": 0, "error": "", "workdir": ""}
    work = work or os.path.join("_probe", "paper", f"exam_{exam_id}")
    os.makedirs(work, exist_ok=True)
    res["workdir"] = work

    runner = ExamRunner(a.username, a.password)
    runner.provider = a.provider

    url = url0
    if not url:
        url, cookies = enter_exam_browser(a.username, a.password, a.course, exam_id,
                                          dr=_driver(a))
        for ck in cookies:
            try:
                runner.sess.cookies.set(ck["name"], ck["value"],
                                        domain=ck.get("domain") or ".chaoxing.com",
                                        path=ck.get("path") or "/")
            except Exception:
                pass
    print("[试卷]", url[:150])
    r = runner.sess.get(url, timeout=40)
    r.encoding = "utf-8"
    html = r.text
    page_at = time.time()
    marks = parse_time_marks(html)

    # —— 进卷关卡：碰到程序判断不了/处理不了的页面，直接放弃本场转下一场 ——
    blk = detect_blocker(html)
    if blk:
        print(f"[跳过] 本场遇到无法自动处理的情况：{blk} —— 不交卷，去做下一场")
        open(os.path.join(work, "blocked_page.html"), "w", encoding="utf8").write(html)
        res["skipped"] = blk
        return res
    if not parse_paper(html):
        print("[跳过] 进卷后页面上没有可作答的题目（停在考试须知/验证码/异常页）—— 不做本场")
        open(os.path.join(work, "enter_page.html"), "w", encoding="utf8").write(html)
        res["skipped"] = "进卷异常：页面无题目"
        return res
    if "reVersionTestStartNew" not in (url or ""):
        print("[警告] URL 不像标准试卷页，但已解析到题目，继续尝试")

    log = []
    bad = []          # [(题号, 原因)] 无法完成的题；非空则整场不交卷
    reached_end = False
    cur_url = url
    start = 0
    base_fields = None
    for n in range(1, a.max + 1):
        p = parse_paper(html)
        if not p:
            print(f"[{n}] 解析不到题目（已到交卷页/末尾）")
            open(os.path.join(work, "last_page.html"), "w", encoding="utf8").write(html)
            reached_end = True
            break
        base_fields = base_fields or dict(p["fields"])
        open(os.path.join(work, f"q{n}.html"), "w", encoding="utf8").write(html)
        print(f"[{n}] {p['type_name']} ({p['score']}分) {p['stem'][:46]}")
        for o in p["options"][:8]:
            print(f"      {o['show']}. {o['text'][:40]}   [data={o['data']}]")
        val, note = runner.answer_of(p)
        log.append({"n": n, "qid": p["qid"], "type": p["type_name"], "stem": p["stem"],
                    "answer": val, "note": note})
        if val:
            print(f"      -> {note}")
        else:
            # 题型不认识 / 题库没答案：跳过这题继续往下答，但本场最后不交卷
            bad.append((n, f"{p['type_name'] or '未知题型'}：{note}"))
            print(f"      -> 没答案，跳过本题（本场将不交卷）：{note}")
        json.dump(log, open(os.path.join(work, "answers.json"), "w", encoding="utf8"),
                  ensure_ascii=False, indent=1)
        if a.dry:
            print("      --dry: 不提交、不翻页")
            break
        # 1) 暂存本题答案（字段名用页面真实 name：单选 answer{qid}、多选 answers{qid}）
        fields = dict(p["fields"])
        fields[p["answer_field"]] = val
        if p["answer_field"] != f"answer{p['qid']}":
            fields.pop(f"answer{p['qid']}", None)
        fields["questionId"] = p["qid"]
        fields["tempSave"] = "true"
        rr = runner.sess.post(p["action"], data=fields, timeout=40,
                              headers={"Referer": cur_url, "X-Requested-With": "XMLHttpRequest"})
        rr.encoding = "utf-8"
        try:
            js = rr.json()
        except Exception:
            print("      [保存失败]", txt(rr.text)[:150])
            bad.append((n, "暂存失败：返回不是 JSON"))
            break
        if js.get("status") != "success":
            print("      [保存失败]", str(js)[:160])
            bad.append((n, f"暂存被拒：{str(js)[:60]}"))
            break
        try:
            last_update, remain, new_enc = str(js["data"]).split("|")
        except Exception:
            print("      [data 异常]", js.get("data"))
            bad.append((n, "暂存返回 data 格式异常"))
            break
        # 2) 翻到下一题
        start += 1
        cur_url = (f"{HOST}/exam-ans/exam/test/reVersionTestStartNew?keyboardDisplayRequiresUserAction=1"
                   f"&getTheNextQuestion=1&courseId={p['fields'].get('courseId')}"
                   f"&classId={p['fields'].get('classId')}&tId={p['fields'].get('testPaperId')}"
                   f"&id={p['fields'].get('testUserRelationId')}&p=1&start={start}"
                   f"&remainTimeParam={remain}&relationAnswerLastUpdateTime={last_update}"
                   f"&enc={new_enc}&monitorStatus=0&monitorOp=-1&examsystem=0&qbanksystem=0"
                   f"&qbankbackurl=&cpi={p['fields'].get('cpi')}&openc={p['fields'].get('openc')}"
                   f"&newMooc=true&webSnapshotMonitor=0")
        rr2 = runner.sess.get(cur_url, timeout=40)
        rr2.encoding = "utf-8"
        html = rr2.text
        open(os.path.join(work, f"next_{n}.html"), "w", encoding="utf8").write(html)
        blk2 = detect_blocker(html) if len(html) < 6000 else ""
        if blk2:
            print(f"      [中途被拦] {blk2} —— 停止本场，不交卷")
            bad.append((n, f"中途被拦：{blk2}"))
            break
        if "reVersionSubmitTestNew" not in html and len(html) < 3000:
            if "submitTest" in html or "_HOST_" in html or "交卷" in html:
                print("      [本题已是最后一题，准备交卷]")
                reached_end = True
            else:
                print("      [翻页异常]", txt(html)[:120])
                bad.append((n, "翻页异常，没拿到下一题"))
            break
        time.sleep(0.8)
    else:
        # 循环正常跑满 --max 还没结束
        print(f"[到达 --max={a.max}] 题目可能没做完")

    res["total"] = len(log)
    res["ok"] = sum(1 for x in log if x["answer"])
    print("\n=== 作答记录 ===")
    for x in log:
        print(f"  {x['n']:>2} {x['type'][:4]:<5} {'✓' if x['answer'] else '✗'} "
              f"{x['stem'][:34]:<36} {x['answer'][:20]}")
    print(f"共 {len(log)} 题，答出 {res['ok']} 题")

    if a.dry or a.no_submit:
        res["bad"] = len(bad)
        return res
    if not reached_end and not bad:
        bad.append((0, f"没翻到最后一题（只处理了 {len(log)} 题，可能受 --max 限制）"))
    res["bad"] = len(bad)
    # 有题目无法完成 -> 整场不提交，直接去做下一场（已答的都已逐题暂存，下次可接着答）
    if bad and not getattr(a, "submit_partial", False):
        print("\n=== 本场不交卷 ===")
        for n, why in bad:
            print(f"  第{n}题 {why}" if n else f"  {why}")
        print("  规则：只要有一处无法完成，就不提交本场 —— 直接转下一场考试")
        res["skipped"] = f"{len(bad)} 处未完成，按规则不交卷"
        return res
    if not log or not base_fields:
        return res
    # 3) 交卷
    p = parse_paper(html)
    if p:
        fields = dict(p["fields"])
        fields[p["answer_field"]] = ""
        fields["questionId"] = p["qid"]
        fields["tempSave"] = "true"
        runner.sess.post(p["action"], data=fields, timeout=40)
        fields["tempSave"] = "false"
        fields["timeOver"] = "false"
        fields["subCount"] = fields.get("subCount", "") or ""
    else:
        fields = dict(base_fields)
        fields["tempSave"] = "false"
    fields["tempSave"] = "false"
    submit_url = (f"{HOST}/exam-ans/exam/test/reVersionSubmitTestNew"
                  f"?keyboardDisplayRequiresUserAction=1&classId={fields.get('classId')}"
                  f"&courseId={fields.get('courseId')}&testPaperId={fields.get('testPaperId')}"
                  f"&testUserRelationId={fields.get('testUserRelationId')}")
    # 交卷门禁：先用服务器时间戳算准「还差多久」，一次性等够（外加随机富余）再提交。
    # 不按固定 60s 轮询——固定节奏的连续请求最容易被判成脚本。
    need, wait, note = plan_submit_wait("", marks, page_at)
    if need > 0:
        print(f"\n[交卷门禁] {note}")
        print("      先等够再提交，不空转请求 ...")
        time.sleep(wait)

    for attempt in range(1, 4):
        try:
            rr = runner.sess.post(submit_url, data=fields, timeout=40,
                                  headers={"Referer": cur_url, "X-Requested-With": "XMLHttpRequest"})
            rr.encoding = "utf-8"
            body = txt(rr.text)[:300]
        except Exception as e:
            # 服务器偶发断连（RemoteDisconnected）不能算失败，答案已暂存，等一会儿继续试
            print(f"\n[交卷 第{attempt}次] 网络异常 {type(e).__name__} —— 等 30s 重试")
            time.sleep(30)
            continue
        print(f"\n[交卷 第{attempt}次] {body}")
        if "限时提交" in body or "分钟内" in body or "不允许提交" in body:
            need2, wait2, note2 = plan_submit_wait(body, marks, page_at)
            print(f"      还没到点：{note2}")
            print(f"      再等 {wait2 / 60:.1f} 分钟后重试（第 {attempt}/3 次）...")
            time.sleep(wait2)
            fields["tempSave"] = "false"
            continue
        if "成功" in body or "success" in body.lower():
            res["submitted"] = True
        break
    else:
        print("\n[交卷] 重试次数用尽，本场未交卷（答案已暂存，方便下次补交）")
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-u", "--username", required=True)
    ap.add_argument("-p", "--password", required=True)
    ap.add_argument("-c", "--course", required=True)
    ap.add_argument("-e", "--exam", help="examId（考试列表里的 examId）；配合 --auto/--all 可省略")
    ap.add_argument("--auto", action="store_true",
                    help="自动扫描该课程考试列表，取第一场「待做」考试直接开考")
    ap.add_argument("--all", action="store_true",
                    help="刷该课程全部「待做」考试：严格串行、一场交完再下一场（不并发）")
    ap.add_argument("--gap", type=int, default=25,
                    help="--all 模式下两场之间的基础间隔秒数（另加 0~10s 随机抖动）")
    ap.add_argument("--limit", type=int, default=0,
                    help="--all 模式最多做几场（0=全部待做；想先试 1 场就传 --limit 1）")
    ap.add_argument("--list", action="store_true", help="只打印该课程的考试列表")
    ap.add_argument("--url", help="已有试卷页 URL（跳过浏览器进入）")
    ap.add_argument("--dry", action="store_true", help="只解析+取答案，不提交")
    ap.add_argument("--no-submit", action="store_true", help="答完不交卷")
    ap.add_argument("--submit-partial", action="store_true",
                    help="即使有题目没答出/题型不认识也照常交卷（默认不交，转下一场）")
    ap.add_argument("--max", type=int, default=120, help="最多作答几题")
    ap.add_argument("--provider", default="AI,TikuGo",
                    help="题库提供方，逗号分隔即按顺序降级，如 AI,TikuGo（api/answer.py 里的类名）")
    ap.add_argument("--headless", action="store_true",
                    help="浏览器无头运行（CI/容器用；Linux 无 DISPLAY 时建议配 xvfb-run）")
    a = ap.parse_args()
    if a.headless:
        os.environ["HEADLESS"] = "1"
    configure_console_logger("WARNING")
    if a.all:
        a.auto = False

    todo = []
    course_title = ""
    if a.list or a.auto or a.all:
        import do_exam as DE
        cli = DE.ExamClient(a.username, a.password)
        cli.login()
        c = cli.find_course(a.course)
        course_title = c.get("title") or ""
        _, exams = cli.exams_of(c)
        print(f"课程《{course_title}》 courseId={a.course}")
        DE.print_table(exams)
        if a.list:
            return
        todo = [x for x in exams if x.todo]
        if not todo:
            raise SystemExit(f"课程《{course_title}》没有待做考试")
        if not a.all:
            pick = todo[0]
            print(f"[自动选考] {pick.title}  examId={pick.exam_id} 关系={pick.relation_id} "
                  f"试卷={pick.paper_id} 截止={pick.end_time}")
            a.exam = pick.exam_id

    try:
        if a.all:
            _run_all(a, todo, course_title)
            return
        if not a.exam:
            raise SystemExit("需要 -e examId，或加 --auto 自动挑一场待做考试")
        r = run_exam(a, a.exam, url0=a.url)
        state = ("已交卷" if r.get("submitted")
                 else ("跳过：" + r["skipped"] if r.get("skipped") else "未交卷"))
        print(f"\n[结果] examId={r['exam_id']} 答出 {r['ok']}/{r['total']} 题  {state}")
    finally:
        _drop_driver(a)


def _run_all(a, todo, course_title):
    if a.limit and a.limit > 0:
        print(f"[限制] 只做前 {a.limit} 场（--limit）")
        todo = todo[:a.limit]
    total = len(todo)
    print(f"\n[串行模式] 课程《{course_title}》待做 {total} 场，"
          f"逐场执行（同一时刻只跑一场），场间隔 {a.gap}s + 0~10s 抖动")
    results = []
    import random
    for i, x in enumerate(todo, 1):
        print(f"\n{'=' * 64}")
        print(f"== [{i}/{total}] {x.title}  examId={x.exam_id} 截止={x.end_time}")
        print(f"{'=' * 64}")
        t0 = time.time()
        try:
            r = run_exam(a, x.exam_id)
        except Exception as e:
            print(f"[本场异常] {e!r} —— 丢弃浏览器，跳过该场继续下一场")
            _drop_driver(a)
            r = {"exam_id": str(x.exam_id), "total": 0, "ok": 0, "submitted": False,
                 "skipped": "程序异常，跳过", "bad": 0, "error": repr(e), "workdir": ""}
        r["title"] = x.title
        r["cost"] = int(time.time() - t0)
        results.append(r)
        if i < total and a.gap > 0:
            wait = a.gap + random.randint(0, 10)
            print(f"\n[等待] {wait}s 后进入下一场 ...")
            time.sleep(wait)

    done = sum(1 for r in results if r.get("submitted"))
    skipped = [r for r in results if not r.get("submitted") and (r.get("skipped") or r.get("error"))]
    print(f"\n\n{'=' * 64}")
    print("== 汇总 ==")
    for r in results:
        if r.get("submitted"):
            flag = "已交卷"
        elif r.get("skipped"):
            flag = "跳过(" + str(r["skipped"])[:20] + ")"
        elif r.get("error"):
            flag = "异常"
        else:
            flag = "未交卷"
        print(f"  {r['title'][:24]:<26} 答出 {r['ok']}/{r['total']}  {flag}  "
              f"耗时 {r.get('cost', 0)}s  {r.get('error', '')[:50]}")
    print(f"共 {total} 场，交卷成功 {done} 场，跳过/未交 {len(skipped)} 场")
    json.dump(results, open("_probe/paper/all_exams_summary.json", "w", encoding="utf8"),
              ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
