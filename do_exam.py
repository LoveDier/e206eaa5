# -*- coding: utf-8 -*-
"""
do_exam.py —— 超星/学习通「考试」CLI（与 do_homework.py 同一套 api，纯 requests）

用法：
    # 1) 列出某门课的全部考试（含全部必要参数）
    python do_exam.py -u 手机号 -p 密码 -c 265650680 --list

    # 2) 扫所有课程的考试，只看还没做的
    python do_exam.py -u 手机号 -p 密码 --all --todo

    # 3) 看某场考试的「考试须知」与进入考试所需的全部参数（不会进入、不消耗次数）
    python do_exam.py -u 手机号 -p 密码 -c 265650680 --detail 3

    # 4) 机器可读输出
    python do_exam.py -u 手机号 -p 密码 -c 265650680 --list --json out.json

说明：
  * --list / --detail 全部是只读请求，不会创建考试记录、不会消耗作答次数。
  * 进入考试需要过一次「安全验证」（超星 captcha），本脚本会把入口 URL 与
    examcheck 的返回原样打印出来；验证通过后的作答链路见 --help 末尾说明。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from typing import Optional

try:  # Windows 控制台中文
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.base import Chaoxing, Account, SessionManager  # noqa: E402
from api.logger import configure_console_logger  # noqa: E402

HOST = "https://mooc1.chaoxing.com"
EXAM_ANS = HOST + "/exam-ans"
DONE_STATES = ("已完成", "待批阅", "已批阅")

# goTest(courseId, examId, relationId, endTime, testPaperId, isRetest, enc, stopExam)
RE_GOTEST = re.compile(
    r"goTest\('(\d+)',\s*(\d+),\s*(\d+),\s*'([^']*)',\s*(\d+),\s*(\w+),\s*'([^']*)',\s*'?(\d*)'?")
RE_VIEW = re.compile(r"viewExamAnswer\('(\d+)',\s*'(\d+)'\)")


@dataclass
class Exam:
    course_id: str = ""
    course_title: str = ""
    title: str = ""
    status: str = ""
    left_time: str = ""
    exam_id: str = ""          # goTest 第 2 参：examnotes 的 examId
    relation_id: str = ""      # goTest 第 3 参：自己的作答关系 id（未做时可能为 0）
    paper_id: str = ""         # goTest 第 5 参：testPaperId
    end_time: str = ""
    is_retest: str = ""
    list_enc: str = ""         # 列表 onclick 里带的 enc（查看答卷用）
    openc: str = ""
    action: str = ""
    clazz_id: str = ""
    cpi: str = ""

    @property
    def done(self) -> bool:
        return self.status in DONE_STATES

    @property
    def todo(self) -> bool:
        return self.status == "待做"


@dataclass
class Ctx:
    """课程页隐藏域（考试列表/须知都要用）"""
    course_id: str = ""
    clazz_id: str = ""
    cpi: str = ""
    t: str = ""
    user_id: str = ""
    fid: str = ""
    enc2: str = ""
    stuenc: str = ""      # 课程 enc（每次登录会变）
    exam_enc: str = ""    # examEnc（跨会话稳定）
    openc: str = ""


def hidden(page: str, name: str) -> str:
    """取 <input id=name ... value=..>；顺带兼容 value 在前、id 在后的写法"""
    for pat in (r'id="%s"[^>]*?value="([^"]*)"' % name,
                r'value="([^"]*)"[^>]*?id="%s"' % name):
        m = re.search(pat, page)
        if m:
            return m.group(1)
    return ""


def strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


class ExamClient:
    def __init__(self, user: str, pwd: str):
        self.user, self.pwd = user, pwd
        self.cx: Optional[Chaoxing] = None
        self.sess = None
        self.courses: list[dict] = []

    # ---------- 登录 ----------
    def login(self) -> None:
        self.cx = Chaoxing(account=Account(self.user, self.pwd))
        r = self.cx.login()
        if not r.get("status"):
            raise SystemExit(f"登录失败：{r.get('msg') or r}")
        self.sess = SessionManager.get_session()
        self.courses = self.cx.get_course_list() or []
        print(f"[登录] 成功   uid={self.cx.get_uid()}  fid={self.cx.get_fid()}  课程 {len(self.courses)} 门")

    def find_course(self, course_id: str) -> dict:
        for c in self.courses:
            if str(c.get("courseId")) == str(course_id):
                return c
        raise SystemExit(f"课程 {course_id} 不在你的课程列表里。"
                         f"可用：{', '.join(str(c['courseId']) for c in self.courses[:10])} ...")

    # ---------- 课程上下文 ----------
    def course_ctx(self, c: dict) -> Ctx:
        cid, clz, cpi = str(c["courseId"]), str(c["clazzId"]), str(c["cpi"])
        stu = self.sess.get(f"{HOST}/visit/stucoursemiddle?courseid={cid}&clazzid={clz}"
                            f"&cpi={cpi}&ismooc2=1&v=2", timeout=30)
        stu.encoding = "utf-8"
        pg = self.sess.get(re.sub(r"[?&]pageHeader=[^&]*", "", stu.url) + "&pageHeader=6", timeout=30)
        pg.encoding = "utf-8"
        h = pg.text
        return Ctx(course_id=cid, clazz_id=clz, cpi=cpi,
                   t=hidden(h, "t"), user_id=hidden(h, "userId"), fid=hidden(h, "fid"),
                   enc2=hidden(h, "enc2"), stuenc=hidden(h, "enc"),
                   exam_enc=hidden(h, "examEnc"), openc=hidden(h, "openc"))

    # ---------- 考试列表 ----------
    def list_url(self, ctx: Ctx) -> str:
        return (f"{EXAM_ANS}/mooc2/exam/exam-list?courseid={ctx.course_id}&clazzid={ctx.clazz_id}"
                f"&cpi={ctx.cpi}&ut=s&t={ctx.t}&userId={ctx.user_id}&enc2={ctx.enc2}"
                f"&stuenc={ctx.stuenc}&enc={ctx.exam_enc}&openc={ctx.openc}")

    def exams_of(self, c: dict, save_dir: Optional[str] = None) -> tuple[Ctx, list[Exam]]:
        ctx = self.course_ctx(c)
        r = self.sess.get(self.list_url(ctx), timeout=30)
        r.encoding = "utf-8"
        if "参数传递不正确" in r.text:
            raise SystemExit(f"课程 {ctx.course_id} 的考试列表参数被拒（页面提示参数传递不正确）")
        if save_dir:
            os.makedirs(save_dir, exist_ok=True)
            open(os.path.join(save_dir, f"examlist_{ctx.course_id}.html"), "w",
                 encoding="utf8").write(r.text)
        body = r.text
        i = body.find('<div class="bottomList">')
        body = body[i:] if i >= 0 else body
        i = body.find("</ul>")
        if i > 0:
            body = body[:i]
        out: list[Exam] = []
        for li in re.findall(r"<li>(.*?)</li>", body, re.S):
            act = re.search(r'onclick="([^"]+)"', li)
            act = act.group(1) if act else ""
            e = Exam(course_id=ctx.course_id, course_title=c.get("title", ""),
                     clazz_id=ctx.clazz_id, cpi=ctx.cpi, openc=ctx.openc, action=act)
            t = re.search(r'class="overHidden2 fl">(.*?)</p>', li, re.S)
            e.title = strip_tags(t.group(1)) if t else "?"
            s = re.search(r'class="status fl">(.*?)</p>', li, re.S)
            e.status = strip_tags(s.group(1)) if s else "?"
            lt = re.search(r'class="time[^"]*">(.*?)</div>', li, re.S)
            e.left_time = strip_tags(lt.group(1)).replace("剩余", "剩余 ") if lt else ""
            m = RE_GOTEST.search(act)
            if m:
                (e.course_id, e.exam_id, e.relation_id, e.end_time,
                 e.paper_id, e.is_retest, e.list_enc, _stop) = m.groups()
            else:
                m2 = RE_VIEW.search(act)
                if m2:
                    e.exam_id, e.relation_id = m2.group(1), m2.group(2)
            out.append(e)
        # 剩余时间放在 li 之外，补一次
        times = [strip_tags(x) for x in re.findall(r'<div class="time[^"]*">(.*?)</div>', r.text, re.S)]
        for e, t in zip(out, times):
            if not e.left_time:
                e.left_time = t
        return ctx, out

    # ---------- 考试须知 + 进入考试参数 ----------
    def exam_notes(self, e: Exam) -> dict:
        """返回 examnotes 隐藏域 + startBtn 的 data（含 enc=?）"""
        u = (f"{EXAM_ANS}/exam/test/examcode/examnotes?courseId={e.course_id}"
             f"&classId={e.clazz_id}&examId={e.exam_id}&cpi={e.cpi}")
        r = self.sess.get(u, timeout=30)
        r.encoding = "utf-8"
        info = {"url": u, "size": len(r.text), "html": r.text}
        if len(r.text) < 2000:
            info["error"] = strip_tags(re.sub(r"<script.*?</script>", " ", r.text, flags=re.S))[:120]
            return info
        keys = ("examId", "answerId", "testPaperId", "testUserRelationId", "courseId", "classId",
                "cpi", "examCheck", "captchaCheck", "needCode", "limitTime", "expiredAutoSubmit",
                "snapshotMonitor", "reset", "captchaCaptchaId", "pageType")
        info["fields"] = {k: hidden(r.text, k) for k in keys}
        m = re.search(r'id="startBtn"[^>]*data="([^"]+)"', r.text)
        if not m:
            m = re.search(r'data="(/exam-ans/exam/test/[^"]+)"', r.text)
        info["start_url"] = m.group(1).replace("&amp;", "&") if m else ""
        return info

    def examcheck(self, f: dict) -> dict:
        """请求进入考试所需 enc；status=false 且 type=captchaVerify 表示要过安全验证"""
        q = (f"{EXAM_ANS}/exam/test/examcheck?view=json&answerId={f.get('answerId','')}"
             f"&examId={f.get('examId','')}&classId={f.get('classId','')}"
             f"&courseId={f.get('courseId','')}&cpi={f.get('cpi','')}"
             f"&code=&sdlkey=&facekey=&captchavalidate=&_={int(time.time()*1000)}")
        r = self.sess.get(q, timeout=30)
        try:
            return r.json()
        except Exception:
            return {"status": False, "msg": f"非 JSON 响应 HTTP {r.status_code}", "raw": r.text[:200]}


# ---------------- 输出 ----------------
# ---------------- 试卷页侦察 ----------------
Q_SELECTORS = ("questionLi", "mark_name", "TiMu", "singleQuesId", "stem_answer",
               "answerList", "Zy_TItle", "questionType", "mark_chapter")


def inspect_paper(cli: "ExamClient", url: str, dump: Optional[str] = None) -> None:
    """抓试卷页、报告 DOM 结构与它依赖的 js（从中找保存/交卷接口）"""
    r = cli.sess.get(url, timeout=40)
    r.encoding = "utf-8"
    ttl = re.search(r"<title>(.*?)</title>", r.text)
    print(f"[试卷页] HTTP {r.status_code}  {len(r.text)} B  title={ttl.group(1) if ttl else '?'}")
    if len(r.text) < 3000:
        print("  内容过短，疑似被拦：", strip_tags(re.sub(r"<script.*?</script>", " ", r.text, flags=re.S))[:160])
        print("  -> 请确认 URL 里的 enc 是浏览器里真实进入考试后地址栏上的那串。")
        return
    print("\n[题型/题目 DOM 计数]")
    for sel in Q_SELECTORS:
        print(f"  {sel:<14} {r.text.count(sel)}")

    # 题型标题样本
    kinds = re.findall(r'class="mark_name[^"]*"[^>]*>(.*?)<', r.text, re.S)
    if kinds:
        print("\n[题型标题]", [strip_tags(k)[:16] for k in kinds[:20]])

    print("\n[隐藏域]")
    for m in re.finditer(r'<input[^>]*type="hidden"[^>]*>', r.text):
        s = m.group(0)
        i = re.search(r'id="([^"]*)"', s)
        v = re.search(r'value="([^"]*)"', s)
        if i and v and v.group(1) and len(v.group(1)) < 120:
            print(f"  {i.group(1):<24} = {v.group(1)}")

    srcs = re.findall(r'src="([^"]+\.js[^"]*)"', r.text)
    print("\n[依赖 js]")
    for s in srcs:
        print("  ", s)
    seen: set[str] = set()
    print("\n[js 里的考试接口]")
    for s in srcs[:12]:
        u = s if s.startswith("http") else ("https:" + s if s.startswith("//") else HOST + s)
        if u in seen:
            continue
        seen.add(u)
        try:
            jr = cli.sess.get(u, timeout=30)
            jr.encoding = "utf-8"
            js = jr.text
        except Exception:
            continue
        hits = sorted(set(re.findall(r'["\'](/exam-?[a-z]*/[A-Za-z0-9_\-/\.]*)["\']', js)))
        hits = [h for h in hits if any(k in h.lower() for k in
                                      ("save", "submit", "answer", "question", "hand", "commit", "check"))]
        if hits:
            print(f"  {u.split('/')[-1][:36]:<38} {len(js)//1024}KB")
            for h in hits:
                print("      ", h)
    if dump:
        os.makedirs(dump, exist_ok=True)
        p = os.path.join(dump, "paper.html")
        open(p, "w", encoding="utf8").write(r.text)
        print(f"\n[dump] 试卷页已保存 {p}")


def print_table(exams: list[Exam], only_todo: bool = False) -> None:
    rows = [e for e in exams if (e.todo if only_todo else True)]
    if not rows:
        print("（没有符合条件的考试）")
        return
    w = max(len(e.title) for e in rows)
    w = max(12, min(w, 34))
    print(f"{'#':>3}  {'考试名称':<{w}}  {'状态':<6} {'剩余时间':<16} "
          f"{'examId':<10} {'relationId':<11} {'testPaperId':<11}")
    print("-" * (w + 70))
    for i, e in enumerate(rows, 1):
        t = e.title if len(e.title) <= w else e.title[:w - 1] + "…"
        print(f"{i:>3}  {t:<{w}}  {e.status:<6} {e.left_time:<16} "
              f"{e.exam_id:<10} {e.relation_id:<11} {e.paper_id:<11}")


def main() -> None:
    ap = argparse.ArgumentParser(
        description="超星/学习通 考试 CLI（纯 requests，读列表与进入考试参数）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
进入考试链路（本脚本已验证的前两步）：
  1. GET /exam-ans/exam/test/examcode/examnotes?courseId&classId&examId&cpi
     -> 页面隐藏域给出 answerId / testPaperId / limitTime / expiredAutoSubmit，
        #startBtn 的 data 属性就是试卷页地址：
        /exam-ans/exam/test/reVersionTestStartNew?courseId&classId&tId&id&p=1&tag=1&enc=?&cpi&openc&newMooc=true
  2. GET /exam-ans/exam/test/examcheck?view=json&answerId&examId&classId&courseId&cpi
     -> 成功返回 {"status":true,"enc":"xxxx"}，把 enc=? 替换掉即试卷页
     -> 若返回 {"type":"captchaVerify"} 说明该考试开启了「安全验证」，
        enc 只能由真人在浏览器里过验证后拿到（脚本不绕过验证码）。
""")
    ap.add_argument("-u", "--username", help="手机号/账号")
    ap.add_argument("-p", "--password", help="密码")
    ap.add_argument("-c", "--course", help="课程 id（不给则配合 --all 扫全部课程）")
    ap.add_argument("--all", action="store_true", help="扫描所有课程的考试")
    ap.add_argument("--list", action="store_true", help="列出考试（默认动作）")
    ap.add_argument("--todo", action="store_true", help="只要未完成的（待做）")
    ap.add_argument("--detail", type=int, metavar="N", help="查看第 N 场考试的须知与进入参数")
    ap.add_argument("--json", metavar="FILE", help="把结果写成 json")
    ap.add_argument("--dump", metavar="DIR", help="保存考试列表原始 html 到目录")
    ap.add_argument("--paper-url", metavar="URL",
                    help="已进入考试后的试卷页地址（含真实 enc），抓下来并侦察题型结构")
    a = ap.parse_args()

    configure_console_logger("WARNING")
    if not a.username or not a.password:
        ap.error("需要 -u 账号 -p 密码")
    if not a.course and not a.all and not a.paper_url:
        ap.error("需要 -c 课程id，或 --all 扫全部课程，或 --paper-url 直接喂试卷页")

    cli = ExamClient(a.username, a.password)
    cli.login()

    if a.paper_url:
        inspect_paper(cli, a.paper_url, a.dump)
        return

    all_exams: list[Exam] = []
    targets = cli.courses if a.all else [cli.find_course(a.course)]
    for c in targets:
        try:
            _ctx, ex = cli.exams_of(c, save_dir=a.dump)
        except SystemExit:
            raise
        except Exception as ex_:
            print(f"[跳过] {c.get('title','')[:18]} 读取失败：{type(ex_).__name__} {ex_}")
            continue
        all_exams += ex
        if not a.all:
            print(f"\n课程：{c.get('title')}  (courseId={c.get('courseId')} "
                  f"clazzId={c.get('clazzId')} cpi={c.get('cpi')})")
            print_table(ex)
        else:
            done = sum(1 for x in ex if x.done)
            print(f"  {str(c.get('courseId')):<11} {c.get('title','')[:26]:<28} 考试 {len(ex):>2} 场  已完成 {done}")
        time.sleep(0.4)

    if a.all:
        todo = [x for x in all_exams if x.todo]
        print(f"\n=== 全部课程考试 {len(all_exams)} 场，待做 {len(todo)} 场 ===")
        if a.todo or True:
            for x in todo:
                print(f"  {x.course_title[:16]:<18} | {x.title[:30]:<32} | {x.status} | "
                      f"{x.left_time:<16} | examId={x.exam_id} relationId={x.relation_id} "
                      f"paperId={x.paper_id} end={x.end_time}")

    # --detail
    if a.detail:
        pool = [x for x in (all_exams if a.all else all_exams)]
        shown = [x for x in pool if (x.todo if a.todo else True)]
        if not 1 <= a.detail <= len(shown):
            raise SystemExit(f"--detail 超出范围（1..{len(shown)}）")
        e = shown[a.detail - 1]
        print(f"\n===== 考试详情：{e.title} =====")
        print(f"课程 {e.course_title} ({e.course_id})  状态 {e.status}  {e.left_time}")
        print(f"examId={e.exam_id} relationId={e.relation_id} testPaperId={e.paper_id}")
        print(f"endTime={e.end_time} isRetest={e.is_retest}")
        info = cli.exam_notes(e)
        if info.get("error"):
            print("考试须知页异常：", info["error"])
        else:
            f = info["fields"]
            print("\n[须知页隐藏域]")
            for k, v in f.items():
                if v:
                    print(f"  {k:<22} = {v}")
            print("\n[进入考试页 URL 模板]")
            print("  " + HOST + info["start_url"] if info["start_url"].startswith("/") else info["start_url"])
            ck = cli.examcheck(f)
            print("\n[examcheck]")
            print("  " + json.dumps(ck, ensure_ascii=False)[:300])
            if not ck.get("status"):
                if ck.get("type") == "captchaVerify":
                    print("  -> 该考试开启了「安全验证」：enc 必须真人在浏览器过验证后才会下发。")
                    print("     请在浏览器打开：")
                    print("     " + (HOST + info["start_url"] if info["start_url"].startswith("/")
                                      else info["start_url"]))
                else:
                    print(f"  -> 未能直接进入：{ck.get('msg')}")
            else:
                url = (HOST + info["start_url"] if info["start_url"].startswith("/") else info["start_url"])
                print("  试卷页（可直接 GET）：", url.replace("enc=?", "enc=" + str(ck.get("enc", ""))))
        if a.dump:
            os.makedirs(a.dump, exist_ok=True)
            open(os.path.join(a.dump, f"examnotes_{e.exam_id}.html"), "w",
                 encoding="utf8").write(info.get("html", ""))

    if a.json:
        json.dump([asdict(x) for x in all_exams], open(a.json, "w", encoding="utf8"),
                  ensure_ascii=False, indent=1)
        print(f"\n[json] 已写入 {a.json}（{len(all_exams)} 条）")


if __name__ == "__main__":
    main()
