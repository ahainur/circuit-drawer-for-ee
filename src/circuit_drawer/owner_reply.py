"""What the owner's reply to a checkpoint page means: a yes to the whole page, something else, or unclear.

The page offers two to four options and says "answer with the letter".  Until 2026-12-23 only 同意本版, 可以 and
a dozen plain words counted as a yes, so an owner who picked "接受：进入出图" was recorded as asking for a
change and had to be asked again (cloud rehearsals of 12-08 and 12-23).  Now the designer says, when the page is
opened, which options mean yes to the whole page (``mark``); the page prints it beside the option, and the letter
or the option's own words count (``read``).

A request must never be read as a yes, so ``read`` has three answers:

approve   the reply is a yes to the whole page (同意本版, 可以, 同意, 接受, 通过, 确认, 批准 or an option marked as a yes),
          followed at most by harmless clauses and a checked note (备注：…, see ``_note_ok``);
revise    it picks an option that is not a yes;
unclear   everything else: a yes and anything that may be a request, a pause or a skipped step ("A，但先把预充加长",
          "同意本版，禁止仿真", "b，不用等仿真，直接出图"), a question, the choice handed back, only a next step ("出图吧"),
          or no yes at all.  Nothing is recorded: the owner is asked.

Words after a yes are not searched for requests.  Two reviews (12-23, 12-24) each found requests a list had missed:
"A，输出电容用 470 µF" has no word like 改, "不用改图只改电感" begins like a harmless remark, "同意本版，仿真取消" was read as
a note.  So one rule holds after every yes, 同意本版 included: each clause has to be made up, from its first character
to its last, of words known to ask for nothing (``_harmless``).  What a harmless clause may be:

- the next step of this very page (仿真 on the plan page, 出图 on the results page): a later one skips a checkpoint;
- how a figure is drawn or what the report says;
- 其余不用改, 图不用动, 参数不变: a negation about the figures or the whole, never about one part or function, whose
  removal would be a change, and never about a step (不用等了 is fine, 不用等仿真 is not).

A harmless clause that is not known costs one more question; a request taken for a yes would cost the design.  An owner
who only wants something written down says so, and the page tells how: 同意本版。备注：保持时间按 3.15 s 复核.
Check the entire note as well. A fact in the first clause cannot override a withdrawal in the next.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from . import design_flow

LETTERS = "abcd"
_SEPARATOR = r"(?:[，,。．!！：:；;、—…（）()\n]|\.(?!\d))"            # not the point of 96.4
_SPLIT = re.compile(_SEPARATOR + "+")
_LEADING = re.compile(r"\A[\s，,。．.!！：:；;、—…）)]+")
_QUOTES = re.compile(r"[\s“”\"'‘’「」『』*`]+")
_END = r"\s*(?=$|[，,。．.!！：:；;—…（()）\n])"                          # no 、: "a、b 都做" picks two
_LETTER = r"(?:选项|方案)?\s*([a-dA-Dａ-ｄＡ-Ｄ])\s*(?:选项|方案|项)?\s*(?:来|做|办|走|执行|继续|往下做?)?(?:吧)?" + _END
_VERB = r"(?:我)?(?:就|都)?(?:选择|选|按照|按|走|用)\s*"
_ORDINAL = re.compile(r"\A((?:%s)?)(?:第\s*([一二三四1-4])\s*[个项条]|选项\s*([一二三四1-4]))(?:选项)?(?=(?:吧)?%s)" % (_VERB, _END))
_NAMED = re.compile(r"(?:%s)?%s" % (_VERB, _LETTER))
_NAMED_AFTER_YES = re.compile(_VERB + _LETTER)                    # "同意本版，B 相…" names a phase, not option b
# A button's label, "A 接受，进入出图"; a phase, a leg or a point is not an option.
_LABELLED = re.compile(r"([a-dA-Dａ-ｄＡ-Ｄ])\s+(?![相路点极类级组桥])(?=\S)")
_RECOMMENDED = re.compile(_VERB + r"(?:照)?(?:你)?(?:的)?推荐(?:的|项|选项|方案|意见)?(?:来|做|办|选|走)?(?:吧)?" + _END)
_YES = re.compile(r"(同意|接受|通过|确认|批准|可以|好的|好|行|嗯|没问题|ok|yes|approved?)(?:本版|这版|这一版)?(?:吧|了|啦)?\s*"
                  r"(?:" + _SEPARATOR + r"\s*|$)+", re.IGNORECASE)
# 好 and 行 also answer a narrower question ("先补限流吗？"), so with words after them they are not a yes by themselves
_FIRM = {"同意", "接受", "通过", "确认", "批准", "可以"}

# ---- the words a clause may be made of when it comes with a yes.  No verb that changes a circuit, no comparison, no
# number except a figure's: "电感标 150 µH", "开关频率写成 200 kHz" and "图 5 里 IL1 该限一限" are not made of these alone.
_FIGURE = (r"图\d{1,2}(?!\d)|第[一二三四五六七八九十\d]{1,2}[张幅]|[这那每各][一几两]?[张幅]|主电路图?|控制框?图|波形图?|图[例注名题里中上]|"
           r"字号|字体|文字|标题|颜色|曲线|坐标轴?|[横纵]轴|单位|图(?![例注名题里中上\d])")
_ITEM = r"第[一二三四五六七八九十\d]{1,2}[条项]|[这那每各][一几两]?[条项处个]"
_QUANTITY = r"\d+(?:\.\d+)?(?:[munkμ]?[vawsfhω]|[km]?hz|%)"
_THING = (r"(?:il|[qlcdrtsuivk])\d{1,2}(?!\d)|[abc三单]相|电[压流感容阻]|功率|频率|占空比|效率|损耗|温升|纹波|尖峰|过冲|跌落|脉冲|冲击|余量|限值|给定|阈值|"
          r"读数|数值|峰值|平均值|有效值|限流|过流|过压|欠压|短路|保护|动作点|时[间刻]|启动|软启动|预充|合闸|恢复|负载|输[入出]|母线|二极管|开关管|变压器|"
          r"绕组|平均模型|开关模型|物理|题目|工况|来源|出处|条件|假设|局限|缺口|说明|报告|附录|正文|结论|清单")
_WHOLE = r"其[余他它]|别的|参数|电路|接线|方案|设计|指标"
_NOTED = (r"标(?:注|明|清楚?|出来?|上|一下)+|写(?:清楚?|明|全|上|中文|英文)+|注明|备注(?:一下|上)?|登记|记(?:录|下来?|一下|上)+|"
          r"[写记放][进入在到](?:图[例注名题里中上]|说明|报告|附录|正文|结论|备注|记录|清单)[里中]?|"
          r"记[为成](?:已知)?(?:局限|问题)|保留(?:缺口|现状|原样)|(?:[用改换画]成?|印成)?(?:黑白|彩色|灰度|中文|英文)|颜色随意|"
          r"放(?:在|到)?(?:[左右][上下]角|[左右上下]边)|(?:字号|字体|图例|图注|字)(?:[放调]?大|[放调]?小)(?:一?点|一些)?")
_FILLER = r"[把请里上中的和与及都也要是仍还]|记得|麻烦|一下"
_REFERENCE = rf"{_QUANTITY}(?:{_THING})?那一?[张幅条项处个行]"        # "32 V 那一条" points at something on the page
_ABOUT = rf"(?:{_REFERENCE}|{_FIGURE}|{_ITEM}|{_THING}|{_FILLER})"
_REMARK = rf"(?:{_ABOUT})*(?:{_NOTED})(?:{_ABOUT}|{_NOTED})*|(?:{_FIGURE}|{_ITEM}|{_THING}|[的和仍还都])+待(?:核|测|实测|验证)"
# What follows a negation in the same breath is what it negates: "不用等仿真", "不用改全部".  So the clause ends there, or
# goes on with a word that starts a new thought.
_ON = r"(?=\Z|直接|那?就|请|开始|继续|往下|进入|按此|按计划|照此|谢谢|辛苦)"
_NO = r"(?:不用|不必|不需要|无需|没必要)再?(?:改动?|修改|动|调整?|换)"
_KEPT = (rf"(?:{_WHOLE}|全部|{_FIGURE}|[的和与及都也])*(?:不变|不动|不改|照旧|{_NO})了?{_ON}|{_NO}(?:{_FIGURE}|{_WHOLE})了?{_ON}|"
         rf"(?:{_WHOLE}|全部|[的和与及都也]|{_REFERENCE}|{_FIGURE}|{_ITEM}|{_THING})*(?:没问题|没意见|没有问题|没有意见|无异议)了?{_ON}")
_WAIT = r"(?:不用|不必|不需要|无需|没必要)再?等(?:我(?:看|回复|确认|点头)?)?(?:了" + _ON + r"|(?=\Z|直接|那?就))"
_STEP = (r"直接|那?就|请|开始|继续|往下|进入?|去(?=做|走)|做|走|推进|执行|下一步|下一?阶段|阶段|按此|照此|按计划|这样|即可|就(?:行|好|可以)|"
         r"吧|了|谢谢|辛苦|不错|[很挺]好|goahead|proceed|continue|please|thank(?:s|you)")
_FROM_RESULTS = r"按现有(?:证据|结果|数据|读数)|出图清单|出图|图单|画图|清单"
_NEXT = {"plan": r"仿真|开?跑|全部|工况", "results": _FROM_RESULTS, "figures": _FROM_RESULTS + "|导出|交付|定稿"}


def _steps(following: str) -> str:
    return rf"(?:{_STEP}|{following}|去(?={following})|先(?={following}|进|按|往下))"


_HARMLESS = {stage: re.compile(rf"(?:{_KEPT}|{_WAIT}|{_REMARK})?{_steps(following)}*")
             for stage, following in {**_NEXT, None: r"(?!)"}.items()}
_CLAUSE_MAX = 40                                                 # characters: a longer one is not a remark
_NEXT_STEP = re.compile(_steps("|".join(_NEXT.values())) + "+")
# A question is no answer yet, whatever stands before it: "同意本版？", "可以吗".
_ASKS = re.compile(r"[?？]|[吗呢]\s*(?:%s|$)|怎么|什么|多少|是不是|能不能|可不可以|行不行|好不好|要不要" % _SEPARATOR)
# A note can document a reading or a check. Its label alone is no evidence of consent.
_NOTE = re.compile(rf"(?:\A|{_SEPARATOR}|\s)\s*(?:备注|附注|note)\s*[：:]\s*", re.IGNORECASE)
_FACT = re.compile(
    rf"(?:保持时间|实测|{_THING}){{0,4}}(?:目标|约|为|按|实测|=)?{_QUANTITY}"
    r"(?:检查|复核|核对|(?:是)?按(?:手册|题目|规格书)取的)?"
    r"|(?:原始|实测|仿真)?记录"
    r"|(?:贴线|临界项|复核)?由[a-z][a-z0-9_-]*(?:自行)?(?:重跑|复核|检查)"
    rf"|(?:{_THING})(?:方向|极性)?(?:我)?(?:已核对|看过了|已确认)")
_WIRING_NOTE = re.compile(r"[a-z]\d*(?:、[a-z]\d*)+(?:两路|两处)?(?:负载|接线)(?:确实|已确认)要对调")
_HANDED_BACK = re.compile(r"你(?:来|帮我|帮忙|替我|自己|看着)*(?:选|定|决定|拿主意|办)|听你的|随便|都行|都可以|哪个都")
_OTHER_LETTER = re.compile(r"(?<![0-9A-Za-z])(?<!\d\s)([a-dA-D])(?![0-9A-Za-z]|\s*相)")       # "3 A" is a current


@dataclass(frozen=True)
class Reply:
    kind: str                       # approve, revise or unclear
    option: str | None = None       # the letter the owner picked
    note: str = ""                  # what came with a yes
    why: str = ""                   # why it is not a yes


def _same(text: str) -> str:
    return _QUOTES.sub("", unicodedata.normalize("NFKC", text)).casefold()


def _clauses(text: str) -> list[tuple[str, int]]:
    """The clauses of a sentence as compared words, each with the position where the next one begins."""
    out, start = [], 0
    for cut in [*_SPLIT.finditer(text), None]:
        words = _same(text[start:cut.start() if cut else len(text)])
        start = cut.end() if cut else len(text)
        if words:
            out.append((words, start))
    return out


def _shared(text: str, option: str) -> tuple[int, str]:
    """(number of leading clauses the reply takes from the option, the rest of the reply)."""
    said, own = _clauses(text), _clauses(option)
    n = 0
    while n < min(len(said), len(own)) and said[n][0] == own[n][0]:
        n += 1
    return n, text[said[n - 1][1]:].strip() if n else text.strip()


def _picked(text: str, options: list[str], *, after_yes: bool = False) -> tuple[list[str], str]:
    """(letters of the options the words name, what else they say): by letter, by "按推荐" or by the option's words."""
    known = dict(zip(LETTERS, options))
    text = _ORDINAL.sub(lambda m: m[1] + LETTERS["一二三四1234".index(m[2] or m[3]) % 4], text)       # 选第一个
    named = (_NAMED_AFTER_YES if after_yes else _NAMED).match(text)
    labelled = None if named or after_yes else _LABELLED.match(text)
    if named or labelled:
        letter = _same((named or labelled)[1])
        rest = _LEADING.sub("", text[(named or labelled).end():])
        if letter in known:
            own, left = _shared(rest, known[letter])
            others = [x for x, o in known.items() if x != letter and _shared(rest, o)[0] > own]
            quoted = {c for c, _ in _clauses(left)} <= {c for c, _ in _clauses(known[letter])}
            return [letter, *others], "" if quoted else left
    marked = [x for x, o in known.items() if "推荐" in o]
    recommended = _RECOMMENDED.match(text)
    if recommended and len(marked) == 1:
        return marked, _LEADING.sub("", text[recommended.end():])
    took = {x: _shared(text, o) for x, o in known.items()}
    most = max((n for n, _ in took.values()), default=0)
    letters = [x for x, (n, _) in took.items() if n == most and most]
    return letters, took[letters[0]][1] if letters else text


def _harmless(clause: str, stage: str | None) -> bool:
    """Whether a clause is made up entirely of words known to ask for nothing on this stage's page (module docstring)."""
    return bool(clause) and len(clause) <= _CLAUSE_MAX and bool(_HARMLESS.get(stage, _HARMLESS[None]).fullmatch(clause))


def _doubtful(rest: str, stage: str | None, option: str = "") -> str | None:
    """The first clause that came with a yes and may ask for something; the option's own clauses do not."""
    own = {clause for clause, _ in _clauses(option)}
    clauses = _clauses(rest)
    left = [clause for n, (clause, _) in enumerate(clauses)
            if not (clause in own or _harmless(clause, stage)
                    or re.fullmatch(r"\d{1,2}", clause) and n + 1 < len(clauses))]          # "1. 先出图"
    return left[0] if left and not _hands_later_pages(left, stage) else None


def _note_ok(memo: str, stage: str | None) -> bool:
    """Check every clause before recording approval. A second sentence can withdraw the first."""
    if _ASKS.search(memo):
        return False
    if stage is None and _WIRING_NOTE.fullmatch(_same(memo).rstrip("。.")):
        return True
    return all(_harmless(clause, stage) or len(clause) <= _CLAUSE_MAX and _FACT.fullmatch(clause)
               for clause, _ in _clauses(memo))


def mark(options: list[str], approves: list | None, *, required: bool) -> list[str]:
    """The letters of the options that mean yes to the whole page, as the designer marked them.

    An option that begins with 同意本版 marks itself.  ``required``: a page that waits for the owner is refused
    until the designer has said which option is the yes, or that none is (``[]``)."""
    known = dict(zip(LETTERS, options))
    if approves is None:
        own = [x for x, o in known.items() if _same(o).startswith("同意本版")]
        if required and known and not own:
            raise ValueError("写明选哪个选项等于整版同意：approves=[\"a\"]（可以不止一个；选了它这一步就算点头、进入下一步）。"
                             "没有一个选项等于整版同意就写 approves=[]。不写的话，用户选了“接受”也认不出来")
        return own
    letters = [_same(str(x)) for x in approves]
    if not set(letters) <= set(known):
        raise ValueError(f"approves 写选项的字母（{'、'.join(known) or '这一页没有选项，不用写'}），收到 {approves}")
    odd = [x for x, o in known.items() if x not in letters and _YES.match(o)]
    if odd:
        raise ValueError(f"选项 {'、'.join(odd)} 以“同意”“接受”“可以”这类词开头，approves 里却没有它，用户这样回复会分不清是不是同意。"
                         "它等于整版同意就写进 approves，否则换一种开头")
    return sorted(set(letters))


def how_to_record(options: list[str], approves: list[str]) -> str:
    """Which action each answer to this page is recorded with, for the model that shows it."""
    others = [x for x, _ in zip(LETTERS, options) if x not in approves]
    yes = (f"用户选 {'、'.join(approves)}（回复字母或选项原文），或回复“同意本版”“可以”" if approves
           else ("这一页没有等于整版同意的选项。" if options else "") + "用户回复“同意本版”或“可以”")
    return (yes + "，用 approve；" + (f"选 {'、'.join(others)}，或" if others else "") + "提出修改、只定局部的，用 revise。"
            + ("用按钮或卡片让用户选时，按钮文字以选项字母开头" if options else "")).rstrip("。")


def read(words: str, options: list[str] | None = None, approves: list[str] | None = None, *,
         stage: str | None = None) -> Reply:
    """What the owner's words mean on this stage's page with these options (module docstring).
    stage: plan, results or figures; None for a page that no next step follows (the wiring baseline)."""
    options = list(options or [])
    approves = mark(options, None, required=False) if approves is None else list(approves)
    known = dict(zip(LETTERS, options))
    text, memo = words.strip(), ""
    if noted := _NOTE.search(text):
        text, memo = text[:noted.start()].strip(), text[noted.end():].strip()
        if text.count("（") + text.count("(") == memo.count("）") + memo.count(")") - 1:
            memo = memo.rstrip("）)")                               # "同意本版（备注：…）"
    letters, rest = _picked(text, options)
    yes = _YES.match(text)
    after = text[yes.end():].strip() if yes else ""
    if not letters and after:
        letters, rest = _picked(after, options, after_yes=True)
    if _ASKS.search(rest if letters else text):                      # an option's own words may hold 多少
        return Reply("unclear", why=f"“{text}”里有问题要先回答，还没有答复这一页")
    shown = "、".join(f"{x}（{known[x].rstrip('。')}）" for x in letters)
    option = letters[0] if len(letters) == 1 else None
    if letters and not set(letters) & set(approves):
        return Reply("revise", option, why=f"用户选的是 {shown}，这个选项没有标成整版同意")
    if not set(letters) <= set(approves):
        return Reply("unclear", why=f"这句话同时对得上 {shown}，它们不都等于整版同意")
    if letters:
        said = f"用户选了 {shown}，等于整版同意"
        if {_same(m) for m in _OTHER_LETTER.findall(rest)} & set(known) - set(letters):
            return Reply("unclear", option, why=f"{said}，同一句里又提到别的选项：“{rest}”")
    elif design_flow.approval_note(text) == "" or yes and yes[1] in _FIRM:
        said, rest = f"用户说了“{yes[0].rstrip('，,。 ') if yes else text}”", after
    elif yes:
        return Reply("unclear", why=f"用户说了“{yes[1]}”" + (f"，后面又说“{after}”" if after else "，看不出是同意整版还是只回答一个问题"))
    elif _HANDED_BACK.search(text):
        return Reply("unclear", why="用户把选择交了回来，没有自己选。说出你推荐哪一个和理由，请用户点头")
    elif _RECOMMENDED.match(text):
        return Reply("unclear", why="用户说按推荐，但页面上没有哪一个（或不止一个）选项写着推荐。说出你推荐哪一个，请用户点头")
    elif text and all(_NEXT_STEP.fullmatch(clause) for clause, _ in _clauses(text)):
        return Reply("unclear", why=f"“{text}”像是让往下做，没有明说同意整版")
    else:
        return Reply("unclear", why=f"“{words.strip()}”没有明说整版同意，也对不上页面上的选项")
    if doubt := _doubtful(rest, stage, "".join(known[x] for x in letters)):
        where = "" if len(_clauses(rest)) == 1 else f"其中“{doubt}”"
        return Reply("unclear", option, why=f"{said}，同一句里又说“{rest}”，{where}认不出是不是要改、要停或要跳过一步")
    if memo and not _note_ok(memo, stage):
        return Reply("unclear", option, why=f"{said}，备注“{memo}”可能另有要求。请先确认是否仍同意本页以及下一步")
    return Reply("approve", option, "\n".join(x for x in (rest, memo) if x))


# ---- the nod handed to the model ------------------------------------------------------------------
# The same rule as for a yes: the owner's whole sentence has to be made of words known to hand the nod over, to name pages,
# to say why, or to ask for nothing.  A search for 你 or 代 in it took "不要你代点，我自己看" for a nod (review of #566).
_SIMPLE = str.maketrans("點後頁幫決問給確認這兩圖結單說處繼續權託煩時間沒讓請過個體餘", "点后页帮决问给确认这两图结单说处继续权托烦时间没让请过个体余")
_COUNT = {"一": 1, "二": 2, "三": 3, "1": 1, "2": 2, "3": 3}
_PAGES = {"plan": r"方案(?:页)?", "results": r"(?:仿真)?结果(?:页)?", "figures": r"出图清单(?:页)?|图单(?:页)?|出图(?:页)?"}
_REST = r"(?:后面?的?|最后的?)[两二2](?:页|步|个)?|(?:后面|后续|剩下|剩余|其余|余下|接下来)的?(?:[两二2几])?(?:页面?|步骤?)?(?:都|的)?"
_THIS = r"[这本]一?[页版步](?:的)?"
_EVERY = r"(?:三页|全部|所有的?(?:页面?|步骤?)?|每一?页)都?"
_NUMBERED = r"第[一二三123](?:[、和,到至\-]第?[一二三123])*[页步]"
_LAST, _FIRST_TWO = r"(?:最后一?(?:页|步)|末页)", r"前(?:面的?)?[两二2]页"
_ONE_SCOPE = "|".join([_LAST, _REST, _FIRST_TWO, _NUMBERED, _THIS, _EVERY, *_PAGES.values()])
_SCOPES = rf"(?:(?:{_ONE_SCOPE})(?:[和与及、都也]|以及)*)*"
_NOD = r"(?:代我点头?|代点头?|代为(?:点头|确认|同意)|点头|点|确认|同意|批准|通过|决定|定|做主|作主|拿主意|处理|看着办|办)"
_YOU = r"(?:你|模型|claude|agent|ai|助手)"
_HAND_OVER = (rf"(?:那?就|都|请|麻烦|还是|由|让|直接)*{_YOU}(?:来|就|都|直接|可以|自己|看着|全权|帮我|替我|代我|帮忙)*{_NOD}"
              rf"|(?:请|麻烦|直接)*(?:帮我|替我|代我){_NOD}|(?:都|就|全权)*(?:交给{_YOU}(?:了|{_NOD})?|授权(?:给)?{_YOU}{_NOD}?|委托{_YOU}{_NOD}?|听你的)")
_NEEDLESS = r"我?(?:就)?(?:不用|不必|不需要|无需|没必要|别)再?"
# The owner's own look or reply is not needed (_SPARED), nobody has to wait for them (_WAIVED), or they only say that they are
# busy (_BUSY), which is a reason and hands nothing over: "我在忙，请你确认一下" asks for a check (third review of #566)
_SPARED = (rf"(?:{_NEEDLESS}(?:等|问|给|让|找|经过)我(?:来)?(?:再)?(?:看|确认|回复|点头|同意|批准)|{_NEEDLESS}我再?(?:看|点头?|确认|同意|批准)"
           r"|我(?:就)?不(?:再)?看)")
_WAIVED = rf"(?:{_NEEDLESS}(?:等|问|给|让|找|经过)我(?:来)?)"
_BUSY = (r"(?:我(?:先|现在|暂时|今天)不看|我(?:现在|这会儿?|今天|今晚|晚上|明天)?(?:要)?(?:先)?"
         r"(?:没空|没时间|来不及看?|在忙|很忙|睡|睡觉|出门|不在)(?:看)?)")
_WITHOUT_ME = rf"(?:{_SPARED}|{_WAIVED}|{_BUSY})"
_TAIL = r"(?:了|吧|就行|就好|就可以|即可|好|啦|哈|一下|谢谢|辛苦|麻烦)*"
_HANDED = re.compile(rf"(?:{_WITHOUT_ME})?{_SCOPES}(?:{_HAND_OVER}){_TAIL}")
# What hands the nod over is listed here, and every other sentence is asked about (_unsure).  The words of a nod do so by
# themselves: 代点, 点头, 批准, 同意, 通过, 代我确认, and an explicit mandate (授权, 委托, 全权).  "你确认", "你定", "交给你了" may as well ask for a
# check or answer a question on the page: they need the owner to say that their own look is not needed, or that a page they
# name need not wait for them.  "你处理", "你办" are work, whatever stands beside them.
_NODS = re.compile(rf"代点|点头|(?:同意|批准|通过){_TAIL}\Z|(?:代我|代为)(?:确认|决定)|授权|委托|全权")
_POINT = re.compile(r"(?<!代)点(?:了|吧|就行|就好|就可以|即可|好|啦|哈|谢谢|辛苦|麻烦)*\Z")      # "结果页你点"; "你点一下" may be a click
_DECIDE = re.compile(rf"(?:(?:确认|决定|定|做主|作主|拿主意|看着办){_TAIL}|听你的{_TAIL}|交给{_YOU}{_TAIL})\Z")
_EN_NODS = re.compile(r"\b(?:approve|sign off|nod)\b|\b(?:confirm|decide)\b.* on my behalf\b")
_EN_DECIDE = re.compile(r"\b(?:confirm|decide)\b")
_NOT_NEEDED = re.compile(_SPARED)
_NOT_WAITED_FOR = re.compile(rf"{_SPARED}|{_WAIVED}|\bwithout me\b|\b(?:wait for|ask|check with) me\b")
_REASON = re.compile(rf"{_SCOPES}(?:{_WITHOUT_ME}){_TAIL}|(?:谢谢|辛苦|麻烦){_TAIL}")
_OWN_YES = re.compile(r"(?:同意|接受|通过|确认|批准|可以|好的?|行|嗯|ok|yes)(本版|这版|这一版|方案|结果)?" + _TAIL)
_MINE = re.compile(rf"({_SCOPES})(?:还是|由|让)?我(?:要|想|会|再)?(?:自己|亲自|来|先)*(?:看|点头?|定|确认|决定){_TAIL}")
_EN_PAGE = (r"(?:(?:the )?(?:last|next|other|remaining) two(?: pages?| steps?)?|the rest(?: of (?:it|the pages?|them))?|the remaining pages?|"
            r"the last page|(?:this|the) page|this(?: one)?|it|all(?: (?:the |three )?pages?)?|everything|the (?:plan|results?|figures?)(?: page)?)")
_EN_NOD = r"(?:approve|sign off(?: on)?|confirm|nod(?: for)?|decide(?: on)?|handle|go ahead(?: with)?|take care of)"
_EN_HANDED = re.compile(rf"(?:please |ok |yes )*(?:(?:you|claude) (?:can |may |could |should |please |just )*{_EN_NOD}(?: {_EN_PAGE})?"
                        rf"(?: for me| on my behalf| without me)?|{_EN_NOD}(?: {_EN_PAGE})? (?:for me|on my behalf|without me))(?: please| thanks| thank you)?")
_EN_REASON = re.compile(r"(?:please )?(?:no need to|you (?:don't|do not) (?:need|have) to|don't|do not) (?:wait for|ask|check with) me(?: again)?|thanks?(?: you)?|ok|yes|please")
_EN_SCOPE = {"figures": r"last page|figures?", "results": r"results?", "plan": r"plan"}


def _scope(clause: str) -> tuple[set[str], bool]:
    """The stages whose pages a clause names, and whether it says "this page" (whichever that is)."""
    pages, found, this = list(design_flow.STAGES), set(), False
    for match in re.finditer(_ONE_SCOPE, clause):
        words = match[0]
        if re.fullmatch(_THIS, words):
            this = True
        elif re.fullmatch(_EVERY, words):
            found |= set(pages)
        elif re.fullmatch(_LAST, words):
            found.add(pages[-1])
        elif re.fullmatch(_REST, words):
            found |= set(pages[1:])
        elif re.fullmatch(_FIRST_TWO, words):
            found |= set(pages[:2])
        elif re.fullmatch(_NUMBERED, words):
            numbers = [_COUNT[x] for x in re.findall(r"[一二三123]", words)]
            if re.search(r"[到至\-]", words):
                numbers = range(min(numbers), max(numbers) + 1)
            found |= {pages[n - 1] for n in numbers}
        else:
            found |= {stage for stage, name in _PAGES.items() if re.fullmatch(name, words)}
    return found, this


def _en_scope(clause: str) -> tuple[set[str], bool]:
    pages = list(design_flow.STAGES)
    if re.search(r"\btwo\b|\brest\b|\bremaining\b", clause):
        return set(pages[1:]), False
    if re.search(r"\ball\b|\beverything\b", clause):
        return set(pages), False
    named = {stage for stage, name in _EN_SCOPE.items() if re.search(rf"\b(?:{name})\b", clause)}
    return named, not named and bool(re.search(r"\bthis\b|\bit\b|\bthe page\b", clause))


def _unsure(clause: str, english: bool, scoped: bool, spared: bool, waived: bool) -> str:
    """Why a clause of the form 你… does not hand the nod over in so many words; "" when it does.  ``scoped``: a page is
    named; ``spared``, ``waived``: the owner's own look is not needed there, nobody waits for them there."""
    if (_EN_NODS if english else _NODS).search(clause):
        return ""
    if not english and _POINT.search(clause) and (scoped or re.search("帮我|替我", clause)):
        return ""
    if (_EN_DECIDE if english else _DECIDE).search(clause) and (spared or waived and scoped):
        return ""
    return f"“{clause}”也可能是让你去核对、处理或回答页面上的问题，没有明说把这一页的点头交给你"


def _hands(clauses: list[str], english: bool = False) -> tuple[set[str], bool, set[str], str]:
    """(the stages whose nod these clauses hand over, whether they hand over "this page" or name none, the stages the
    owner keeps, why the nod is not handed over).

    The pages are read from the whole sentence, for a page is often named in the reason only: 后两页不用给我看了，你代点
    approved the plan page as well (second review of #566).  Where the clause that hands over names no page, the pages of
    the reasons are meant.  Where only another clause names one, the pages the owner keeps (方案我自己看，你代点) or the
    version agreed to (同意本版，你代点), nobody can tell which are handed over: the owner is asked."""
    scope = _en_scope if english else _scope
    handed, mine, reasons, agreed = [], [], [], ""
    for clause in clauses:
        if (_EN_HANDED if english else _HANDED).fullmatch(clause):
            handed.append(clause)
        elif (_EN_REASON if english else _REASON).fullmatch(clause):
            reasons.append(clause)
        elif not english and (own := _OWN_YES.fullmatch(clause)):
            agreed = agreed or (clause if own[1] else "")
        elif not english and _MINE.fullmatch(clause):
            mine.append(clause)
        else:
            return set(), False, set(), f"“{clause}”不是单纯把点头交给你（可能是不同意、疑问、条件或另外的要求）"
    given = [scope(clause) for clause in reasons]
    of_reasons, of_this = set().union(*(named for named, _ in given)), any(this for _, this in given)
    said = [(scope(clause), clause) for clause in reasons]
    pages, this_page = set(), False
    for clause in handed:
        named, this = scope(clause)
        if not (named or this):
            named, this = of_reasons, of_this
        if not (named or this) and (other := next((c for c in mine if any(scope(c))), "") or agreed):
            return set(), False, set(), f"“{clause}”没有说是哪一页，同一句里又说了“{other}”，分不清把哪一页的点头交给你"
        beside = [clause] + [reason for (far, here), reason in said
                             if not (far or here) or named <= far and (here or not this)]       # said of these pages
        spared, waived = (any(words.search(c) for c in beside) for words in (_NOT_NEEDED, _NOT_WAITED_FOR))
        if why := _unsure(clause, english, bool(named or this), spared, waived):
            return set(), False, set(), why
        pages |= named
        this_page |= this or not named
    kept = set()
    for clause in mine:
        named, this = scope(clause)
        if this or not named:
            return set(), False, set(), f"“{clause}”是说这一页用户自己看"
        kept |= named
    return pages - kept, this_page, kept, "" if handed else "这句话没有把点头交给你"


def _hands_later_pages(clauses: list[str], stage: str | None) -> bool:
    """同意本版，后两页你代点: the nod handed over for other pages asks for nothing on this one."""
    if not stage or any(len(clause) > _CLAUSE_MAX for clause in clauses):
        return False
    pages, this, _, why = _hands([clause.translate(_SIMPLE) for clause in clauses])
    return bool(pages) and not this and not why and stage not in pages


@dataclass(frozen=True)
class HandedOver:
    ok: bool
    once: bool = False              # said of "this page" or of none: it holds for one page, not for the next
    why: str = ""


def handed_over(words: str, stage: str) -> HandedOver:
    """Whether the owner's own sentence hands the nod on ``stage``'s page to the model.

    Refused, and the page goes on waiting: a sentence that keeps the nod (不要你代点，我自己看), asks (你代点行吗), sets a
    condition or gives an order (先补限流再代点), and one about other pages (后两页你代点 on the plan page)."""
    text = unicodedata.normalize("NFKC", words or "").translate(_SIMPLE)
    text = re.sub(r"、(?=第|[一二三123]\s*[页步]|方案|结果|仿真结果|出图|图单)", "和", text)          # a list of pages, not two clauses
    english = not re.search(r"[\u4e00-\u9fff]", text)
    clauses = ([c for part in _SPLIT.split(text.replace("’", "'").casefold()) if (c := " ".join(part.split()).strip("\"' "))] if english
               else [c for c, _ in _clauses(text)])
    pages, this, kept, why = _hands(clauses, english)
    if why or stage in kept:
        return HandedOver(False, why=why or "这一页用户说了自己看")
    if stage in pages or this:
        return HandedOver(True, once=stage not in pages)
    return HandedOver(False, why=f"“{words.strip()}”说的不是这一页")
