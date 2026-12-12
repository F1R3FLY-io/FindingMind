#!/usr/bin/env python3
r"""
finding-mind: LaTeX -> HTML

Purpose-built for FindingMind/finding_mind.tex and its 89 chapter files.
Two stages:
  1. convert each .tex to an HTML fragment, emitting <a data-ref="key"> stubs
     and recording label -> (number, kind, title, url)
  2. resolve every stub globally

Math is NOT expanded. It is passed through verbatim inside \( \) / \[ \] and
rendered client-side by KaTeX with the book's own 167 macros supplied as a
macro table. This is why the pipeline is robust: no macro reimplementation.
"""
import re, os, json, html, sys, hashlib, subprocess, shutil
from collections import OrderedDict

# Paths. Override with environment variables; defaults assume the repository
# layout (this file lives in <repo>/_build/) and a sibling checkout of the book.
#   FM_BOOK  directory holding finding_mind.tex and its chapter directories
#   FM_OUT   directory the site is written into (default: the repository root)
#   FM_WORK  scratch directory for standalone TikZ compiles
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
ROOT = os.environ.get("FM_BOOK", os.path.join(os.path.dirname(REPO), "publications", "FindingMind"))
OUT  = os.environ.get("FM_OUT", REPO)
WORK = os.environ.get("FM_WORK", os.path.join(HERE, "tikzwork"))
FIGDIR = os.path.join(OUT, "figures")

# ---------------------------------------------------------------- utilities

def strip_comments(t):
    out = []
    for line in t.split("\n"):
        i = 0; res = ""
        while i < len(line):
            c = line[i]
            if c == "\\" and i + 1 < len(line):
                res += line[i:i+2]; i += 2; continue
            if c == "%":
                break
            res += c; i += 1
        out.append(res)
    return "\n".join(out)


def match_brace(s, i):
    """s[i] must be '{'. return index just past matching '}'."""
    assert s[i] == "{"
    d = 0
    while i < len(s):
        if s[i] == "\\":
            i += 2; continue
        if s[i] == "{": d += 1
        elif s[i] == "}":
            d -= 1
            if d == 0:
                return i + 1
        i += 1
    return len(s)


def take_group(s, i):
    """read optional whitespace then a {..} group at i; return (content, next_i)"""
    j = i
    while j < len(s) and s[j] in " \n\t":
        j += 1
    if j < len(s) and s[j] == "{":
        e = match_brace(s, j)
        return s[j+1:e-1], e
    return "", i


def take_opt(s, i):
    j = i
    while j < len(s) and s[j] in " \t":
        j += 1
    if j < len(s) and s[j] == "[":
        d = 0
        k = j
        while k < len(s):
            if s[k] == "[": d += 1
            elif s[k] == "]":
                d -= 1
                if d == 0:
                    return s[j+1:k], k + 1
            k += 1
    return None, i


def find_env(t, name, start=0):
    b = "\\begin{%s}" % name
    e = "\\end{%s}" % name
    i = t.find(b, start)
    if i < 0:
        return None
    depth = 0
    k = i
    while k < len(t):
        nb = t.find(b, k); ne = t.find(e, k)
        if ne < 0:
            return (i, len(t), len(t))
        if nb >= 0 and nb < ne:
            depth += 1; k = nb + len(b)
        else:
            depth -= 1
            if depth == 0:
                return (i, ne, ne + len(e))
            k = ne + len(e)
    return (i, len(t), len(t))


# ---------------------------------------------------------------- state

class Book:
    def __init__(self):
        self.labels = OrderedDict()      # key -> dict(num, kind, title, page, anchor)
        self.parts = []
        self.chapters = []               # dicts
        self.bib = OrderedDict()         # key -> (index, html)
        self.figures = 0
        self.tikz = {}                   # hash -> svg filename

B = Book()
MATH_MACROS = set()
TEXT_MACROS = {}          # name -> (nargs, body); expanded in the source, not by KaTeX

# a macro whose body does any of these is a DOCUMENT macro, not a maths macro.
# handing \chSci to KaTeX renders "Chapter \refch:sci\xspace" instead of a link.
TEXT_TRIGGERS = ("\\ref", "\\cite", "\\pageref", "\\xspace", "\\footnote",
                 "\\index", "\\autoref", "\\eqref", "\\textsc")

ROMAN = ["", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI",
         "XII", "XIII", "XIV", "XV"]

THEOREMS = {
    "definition": "Definition", "theorem": "Theorem", "proposition": "Proposition",
    "remark": "Remark", "example": "Example", "construction": "Construction",
    "conjecture": "Conjecture", "condition": "Condition", "requirement": "Requirement",
    "nonexample": "Non-example", "lemma": "Lemma", "corollary": "Corollary",
    "observation": "Observation", "principle": "Principle", "question": "Question",
    "transfer": "Transfer",
}
PLAIN_STYLE = {"definition", "theorem", "proposition", "lemma", "corollary",
               "principle", "construction", "conjecture", "condition",
               "requirement", "example", "nonexample", "question", "transfer"}

LISTLIKE = ["itemize", "enumerate", "description"]


# ---------------------------------------------------------------- inline

INLINE_SIMPLE = [
    (r"\\emph\s*", "em"), (r"\\textit\s*", "em"), (r"\\textbf\s*", "strong"),
    (r"\\texttt\s*", "code"), (r"\\textsc\s*", "span class=\"sc\""),
    (r"\\underline\s*", "u"),
]


def inline(s, ctx):
    """convert inline LaTeX in a text run (math already extracted)."""
    # font/structure commands with one argument
    def repl_cmd(name, tag, cls=None):
        nonlocal s
        out = ""
        i = 0
        pat = "\\" + name
        while True:
            j = s.find(pat, i)
            if j < 0:
                out += s[i:]; break
            # must not be a longer command name
            k = j + len(pat)
            if k < len(s) and (s[k].isalpha()):
                out += s[i:k]; i = k; continue
            body, nx = take_group(s, k)
            if nx == k:
                out += s[i:k]; i = k; continue
            out += s[i:j] + "<%s%s>" % (tag, (' class="%s"' % cls) if cls else "") \
                   + body + "</%s>" % tag
            i = nx
        s = out

    for name, tag, cls in [("emph", "em", None), ("textit", "em", None),
                           ("textsl", "em", None),
                           ("textbf", "strong", None), ("texttt", "code", None),
                           ("textsc", "span", "sc"), ("underline", "u", None),
                           ("term", "em", None)]:
        repl_cmd(name, tag, cls)

    # cross references ------------------------------------------------------
    def ref_sub(m):
        keys = m.group(1)
        parts = []
        for k in keys.split(","):
            k = k.strip()
            parts.append('<a class="xref" data-ref="%s" href="#">%s</a>' % (html.escape(k), html.escape(k)))
        return ", ".join(parts)
    s = re.sub(r"\\(?:auto|eq|c)?ref\{([^}]*)\}", ref_sub, s)
    s = re.sub(r"\\pageref\{[^}]*\}", "", s)

    def cite_sub(m):
        keys = [k.strip() for k in m.group(2).split(",")]
        extra = m.group(1)
        out = []
        for k in keys:
            out.append('<a class="cite" data-cite="%s" href="#">%s</a>' % (html.escape(k), html.escape(k)))
        txt = ", ".join(out)
        if extra:
            extra = extra.replace("\\S", "\u00a7").replace("~", "\u00a0")
            extra = re.sub(r"\\(?:,|;|!)", " ", extra)
            txt += ", " + html.escape(extra)
        return "[" + txt + "]"
    s = re.sub(r"\\cite(?:\[([^\]]*)\])?\{([^}]*)\}", cite_sub, s)

    # footnotes -------------------------------------------------------------
    def fn_sub(m):
        i = m.start()
        body, nx = take_group(s, m.end() - 1) if False else (None, None)
        return m.group(0)
    out = ""
    i = 0
    while True:
        j = s.find("\\footnote", i)
        if j < 0:
            out += s[i:]; break
        body, nx = take_group(s, j + len("\\footnote"))
        if nx == j + len("\\footnote"):
            out += s[i:j+9]; i = j + 9; continue
        ctx["fn"].append(body)
        n = len(ctx["fn"])
        out += s[i:j] + ('<sup class="fn"><a href="#fn%d" id="fnr%d">%d</a></sup>' % (n, n, n))
        i = nx
    s = out

    # spacing / misc --------------------------------------------------------
    s = re.sub(r"\\(?:label)\{[^}]*\}", "", s)
    s = re.sub(r"\\index\{[^}]*\}", "", s)
    s = re.sub(r"\\(?:qquad|quad)\b", " ", s)
    s = re.sub(r"\\(?:hspace|vspace)\*?\{[^}]*\}", " ", s)
    # list-spacing knobs: \itemsep0pt etc. take a bare dimension, not a group
    s = re.sub(r"\\(?:itemsep|parsep|topsep|parskip|itemindent|labelsep|leftmargin)"
               r"\s*=?\s*-?[\d.]*\s*(?:pt|em|ex|mm|cm|in|\\[a-zA-Z]+)?", "", s)
    s = s.replace("\\\\", "<br>")
    s = re.sub(r"\\newline\b", "<br>", s)
    s = re.sub(r"~", "\u00a0", s)
    s = re.sub(r"\\,|\\;|\\!|\\:", " ", s)
    s = re.sub(r"\\@", "", s)
    s = re.sub(r"\\xspace\b", "", s)
    # dashes and quotes
    s = s.replace("---", "\u2014").replace("--", "\u2013")
    s = re.sub(r"``", "\u201c", s)
    s = re.sub(r"''", "\u201d", s)
    s = re.sub(r"(?<![\w\u201c])`", "\u2018", s)
    s = re.sub(r"'", "\u2019", s)
    # escapes
    s = re.sub(r"\\([&%$#_{}])", r"\1", s)
    s = re.sub(r"\\ldots\b|\\dots\b", "\u2026", s)
    s = re.sub(r"\\S\b", "\u00a7", s)
    s = re.sub(r"\\textrightarrow\b", "\u2192", s)
    s = re.sub(r"\\LaTeX\b", "LaTeX", s)
    s = re.sub(r"\\TeX\b", "TeX", s)
    s = re.sub(r"\\(?=\s)", " ", s)
    # book macros used in text mode: hand them to KaTeX rather than drop them
    if MATH_MACROS and ctx is not None and "math" in ctx:
        def mm(m):
            arg = m.group(2) or ""
            ctx["math"].append(("\\" + m.group(1) + arg, False))
            return "\x00M%d\x00" % (len(ctx["math"]) - 1)
        s = re.sub(r"\\(" + "|".join(sorted(MATH_MACROS, key=len, reverse=True)) +
                   r")(?![a-zA-Z])(\{[^{}]*\})?", mm, s)
    # leftover unknown one-arg commands: keep the argument
    s = re.sub(r"\\[a-zA-Z]+\*?\s*\{([^{}]*)\}", r"\1", s)
    s = re.sub(r"\\[a-zA-Z]+\*?\b", "", s)
    return s


# ---------------------------------------------------------------- blocks

class Ctx(dict):
    pass


def new_ctx(chapnum, url):
    c = Ctx()
    c["chap"] = chapnum
    c["url"] = url
    c["fn"] = []
    c["counters"] = {k: 0 for k in THEOREMS}
    c["sec"] = [0, 0, 0]
    c["fig"] = 0
    c["tab"] = 0
    c["current"] = None      # (number, kind, title) for \label
    c["math"] = []
    c["verb"] = []
    c["anchor_seq"] = 0
    return c


def stash_math(t, ctx):
    """replace math with placeholders; returns text"""
    out = []
    i = 0
    n = len(t)
    def push(tex, display):
        ctx["math"].append((tex, display))
        return "\x00M%d\x00" % (len(ctx["math"]) - 1)
    while i < n:
        c = t[i]
        if c == "\\" and i + 1 < n:
            nxt = t[i+1]
            if nxt == "[":
                j = t.find("\\]", i)
                if j < 0:
                    j = n
                out.append(push(t[i+2:j], True)); i = j + 2; continue
            if nxt == "(":
                j = t.find("\\)", i)
                if j < 0:
                    j = n
                out.append(push(t[i+2:j], False)); i = j + 2; continue
            out.append(t[i:i+2]); i += 2; continue
        if c == "$":
            if t.startswith("$$", i):
                j = t.find("$$", i + 2)
                if j < 0:
                    j = n
                out.append(push(t[i+2:j], True)); i = j + 2; continue
            j = i + 1
            while j < n:
                if t[j] == "\\":
                    j += 2; continue
                if t[j] == "$":
                    break
                j += 1
            out.append(push(t[i+1:j], False)); i = j + 1; continue
        out.append(c); i += 1
    t = "".join(out)
    # amsmath display environments
    for env in ["align*", "align", "gather*", "gather", "equation*", "equation",
                "multline*", "multline", "aligned", "array", "cases", "mathpar"]:
        while True:
            f = find_env(t, env)
            if not f:
                break
            a, b, c2 = f
            body = t[a:c2]
            if env == "mathpar":
                inner = t[a + len("\\begin{mathpar}"):b]
                inner = inner.replace("\\and", "\\\\[1ex]")
                inner = fix_inferrules(inner)
                t = t[:a] + push("\\begin{array}{c}" + inner + "\\end{array}", True) + t[c2:]
            else:
                t = t[:a] + push(body, True) + t[c2:]
    return t


def scan_math_labels(ctx, register):
    r"""\label inside a display carries the \tag or an equation number."""
    for idx, (tex, disp) in enumerate(ctx["math"]):
        for m in re.finditer(r"\\label\{([^}]*)\}", tex):
            key = m.group(1).strip()
            before = tex[:m.start()]
            tg = None
            for t2 in re.finditer(r"\\tag\*?\{([^}]*)\}", before):
                tg = t2.group(1)
            if tg is None:
                ctx["eqn"] = ctx.get("eqn", 0) + 1
                tg = "%d.%d" % (ctx["chap"], ctx["eqn"])
            anc = "eq-" + re.sub(r"[^A-Za-z0-9]+", "-", key)
            register(key, "(%s)" % tg, "Equation", "", anc)
            ctx["math"][idx] = (tex, disp)


def _split_rows(body):
    """split an array body on \\\\ (optionally with [..] spacing), brace-aware."""
    rows, cur, d, i = [], "", 0, 0
    while i < len(body):
        c = body[i]
        if c == "\\" and body.startswith("\\\\", i) and d == 0:
            j = i + 2
            m = re.match(r"\[[^\]]*\]", body[j:])
            if m:
                j += m.end()
            rows.append(cur); cur = ""; i = j; continue
        if c == "\\" and i + 1 < len(body):
            cur += body[i:i+2]; i += 2; continue
        if c == "{": d += 1
        elif c == "}": d -= 1
        cur += c; i += 1
    rows.append(cur)
    return rows


def fix_inferrules(t):
    r"""\inferrule*[right=Name]{premises}{conclusion} -> \dfrac{premises}{conclusion}
    with the rule name set to the right. Premises separated by \\\\ are stacked."""
    out = ""
    i = 0
    while True:
        j = t.find("\\inferrule", i)
        if j < 0:
            out += t[i:]; break
        k = j + len("\\inferrule")
        if k < len(t) and t[k] == "*":
            k += 1
        opt, k = take_opt(t, k)
        prem, k2 = take_group(t, k)
        if k2 == k:
            out += t[i:k]; i = k; continue
        conc, k3 = take_group(t, k2)
        name = ""
        if opt:
            m = re.search(r"(?:right|left|lab)\s*=\s*([^,\]]+)", opt)
            if m:
                name = "\;\\small\\textrm{%s}" % m.group(1).strip()
        prem = prem.strip()
        if "\\\\" in prem:
            prem = "\\begin{array}{c}" + prem + "\\end{array}"
        out += t[i:j] + "\\dfrac{%s}{%s}%s" % (prem, conc.strip(), name)
        i = k3
    return out


def katex_fixups(tex):
    """LaTeX that pdflatex accepts but KaTeX rejects."""
    tex = re.sub(r"\\label\{[^}]*\}", "", tex)            # labels were registered already
    tex = fix_inferrules(tex)
    def fix_array(m):
        spec = re.sub(r"@\{[^}]*\}", "", m.group(2))      # @{..} has no KaTeX equivalent
        ncols = len(re.findall(r"[lcr]", spec))
        body = m.group(3)
        if "\\multicolumn" not in body:
            return m.group(1) + spec + "}" + body + "\\end{array}"
        # rows spanning every column are hoisted into a one-column array below
        main, wide = [], []
        for r in _split_rows(body):
            mm = re.match(r"\s*\\multicolumn\{(\d+)\}\{[^}]*\}", r)
            if mm and int(mm.group(1)) == ncols:
                _, k = take_group(r, mm.end())
                wide.append(r[mm.end():k].strip()[1:-1])
            elif r.strip():
                main.append(r)
        out = m.group(1) + spec + "}" + " \\\\\n".join(main) + "\\end{array}"
        if wide:
            out = ("\\begin{gathered}" + out + " \\\\[4pt]\n\\begin{array}{l}"
                   + " \\\\\n".join(wide) + "\\end{array}\\end{gathered}")
        return out
    tex = re.sub(r"(\\begin\{array\}\{)((?:[^{}]|\{[^{}]*\})*)\}(.*?)\\end\{array\}",
                 fix_array, tex, flags=re.S)
    return tex


def split_intertext(tex):
    r"""\intertext{..} inside an amsmath display: close the environment, set the
    text as a paragraph, reopen the same environment. Returns a list of
    alternating (tex, text) pieces."""
    m0 = re.match(r"\s*(\\begin\{([a-z*]+)\})", tex)
    if not m0 or "\\intertext" not in tex:
        return [tex]
    env = m0.group(1)
    endenv = "\\end{%s}" % m0.group(2)
    pieces = []
    while True:
        m = re.search(r"\\intertext\s*\{", tex)
        if not m:
            pieces.append(tex); break
        body, k = take_group(tex, m.end() - 1)
        head = tex[:m.start()].rstrip()
        head = re.sub(r"(\\\\(\[[^\]]*\])?)\s*$", "", head)       # drop a trailing \\
        pieces.append(head + endenv)
        pieces.append(body)
        tex = env + "\n" + tex[k:]
    return pieces


def restore_math(s, ctx):
    def sub(m):
        tex, disp = ctx["math"][int(m.group(1))]
        tex = katex_fixups(tex.strip())
        if disp:
            pieces = split_intertext(tex)
            out = []
            for i, pc in enumerate(pieces):
                if i % 2 == 0:
                    out.append('<span class="math-d">\\[' + pc + '\\]</span>')
                else:
                    out.append('<p class="intertext">%s</p>' % inline(pc, ctx))
            return "".join(out)
        return '\\(' + tex + '\\)'
    return re.sub("\x00M(\\d+)\x00", sub, s)


def stash_verb(t, ctx):
    for env in ["lstlisting", "verbatim", "tikzpicture", "prooftree"]:
        while True:
            f = find_env(t, env)
            if not f:
                break
            a, b, c2 = f
            head = t[a:b]
            body = head.split("}", 1)[1]
            if body.startswith("["):
                k = body.find("]")
                body = body[k+1:]
            ctx["verb"].append((env, body, t[a:c2]))
            t = t[:a] + ("\x00V%d\x00" % (len(ctx["verb"]) - 1)) + t[c2:]
    return t


def restore_verb(s, ctx):
    def sub(m):
        env, body, whole = ctx["verb"][int(m.group(1))]
        if env in ("lstlisting", "verbatim"):
            return '<pre class="code"><code>%s</code></pre>' % html.escape(body.strip("\n"))
        if env == "tikzpicture":
            h = hashlib.sha1(whole.encode()).hexdigest()[:12]
            fn = B.tikz.get(h)
            if fn:
                return '<figure class="tikz"><img src="../figures/%s" alt="Diagram"></figure>' % fn
            return '<div class="tikz-missing">[diagram]</div>'
        return '<pre class="code"><code>%s</code></pre>' % html.escape(body)
    return re.sub("\x00V(\\d+)\x00", sub, s)


def anchor_for(ctx, kind, num):
    return "%s-%s" % (kind, str(num).replace(".", "-"))


def register_label(ctx, key, num, kind, title, anchor):
    B.labels[key] = dict(num=num, kind=kind, title=title,
                         url=ctx["url"], anchor=anchor)


def take_labels(seg, ctx, num, kind, title, anchor):
    """record every \\label in seg as pointing at (num, kind)"""
    for m in re.finditer(r"\\label\{([^}]*)\}", seg):
        register_label(ctx, m.group(1).strip(), num, kind, title, anchor)


def convert_body(t, ctx):
    """t has math + verbatim stashed. Return HTML."""
    out = []
    i = 0
    n = len(t)

    def flush_text(seg):
        for m in re.finditer(r"\\label\{([^}]*)\}", seg):
            k = m.group(1).strip()
            if k not in B.labels and ctx.get("current"):
                num, kind, ttl = ctx["current"]
                register_label(ctx, k, num, kind, ttl,
                               "sec-" + str(num).replace(".", "-"))
        seg = seg.strip("\n")
        if not seg.strip():
            return
        for para in re.split(r"\n\s*\n", seg):
            p = para.strip()
            if not p:
                continue
            p = inline(p, ctx)
            if p.strip():
                out.append("<p>" + p + "</p>")

    buf = ""
    while i < n:
        m = re.compile(r"\\(section|subsection|subsubsection|paragraph|subparagraph)\*?\s*\{|"
                       r"\\begin\{([a-zA-Z*]+)\}|"
                       r"\\epigraph\s*\{|\\asterism\b|\\qline\s*\{").search(t, i)
        if not m:
            buf += t[i:]
            break
        buf += t[i:m.start()]
        flush_text(buf); buf = ""
        i = m.start()

        if m.group(1):
            level = m.group(1)
            title, nx = take_group(t, m.end() - 1)
            star = "*" in t[m.start():m.end()]
            # trailing label
            keys = []
            while True:
                lm = re.match(r"\s*\\label\{([^}]*)\}", t[nx:nx+400])
                if not lm:
                    break
                keys.append(lm.group(1).strip()); nx += lm.end()
            key = keys[0] if keys else None
            if level == "section":
                if not star:
                    ctx["sec"][0] += 1; ctx["sec"][1] = 0; ctx["sec"][2] = 0
                num = "%d.%d" % (ctx["chap"], ctx["sec"][0])
                tag = "h2"
            elif level == "subsection":
                if not star:
                    ctx["sec"][1] += 1; ctx["sec"][2] = 0
                num = "%d.%d.%d" % (ctx["chap"], ctx["sec"][0], ctx["sec"][1])
                tag = "h3"
            elif level == "subsubsection":
                if not star:
                    ctx["sec"][2] += 1
                num = "%d.%d.%d.%d" % (ctx["chap"], ctx["sec"][0], ctx["sec"][1], ctx["sec"][2])
                tag = "h4"
            else:
                num = ""
                tag = "h5"
            anc = "sec-" + num.replace(".", "-") if num else "p-%d" % ctx["anchor_seq"]
            ctx["anchor_seq"] += 1
            for key in keys:
                register_label(ctx, key, num, "Section", title, anc)
            ctx["current"] = (num, "Section", title)
            ttl = inline(title, ctx)
            nums = '<span class="secnum">%s</span> ' % num if (num and not star) else ""
            out.append('<%s id="%s">%s%s</%s>' % (tag, anc, nums, ttl, tag))
            i = nx
            continue

        if m.group(2):
            env = m.group(2)
            f = find_env(t, env, m.start())
            a, b, c2 = f
            head_end = t.find("}", a) + 1
            body = t[head_end:b]
            opt, after = take_opt(t, head_end)
            if opt is not None:
                body = t[after:b]
            i = c2

            if env in THEOREMS:
                ctx["counters"][env] += 1
                num = "%d.%d" % (ctx["chap"], ctx["counters"][env])
                anc = anchor_for(ctx, env, num)
                take_labels(body, ctx, num, THEOREMS[env], opt or "", anc)
                ctx["current"] = (num, THEOREMS[env], opt or "")
                cls = "plain" if env in PLAIN_STYLE else "remarkish"
                head = '<span class="thm-kind">%s %s</span>' % (THEOREMS[env], num)
                if opt:
                    head += ' <span class="thm-name">%s</span>' % inline(opt, ctx)
                inner = convert_body(body, ctx)
                out.append('<section class="thm %s thm-%s" id="%s" data-kind="%s" data-num="%s">'
                           '<header>%s<a class="permalink" href="#%s" aria-label="Link to %s %s">\u00b6</a></header>%s</section>'
                           % (cls, env, anc, THEOREMS[env], num, head, anc, THEOREMS[env], num, inner))
                continue

            if env == "proof":
                inner = convert_body(body, ctx)
                out.append('<section class="proof"><header>Proof</header>%s</section>' % inner)
                continue

            if env in LISTLIKE:
                out.append(convert_list(body, env, ctx, opt))
                continue

            if env in ("figure", "figure*", "table", "table*"):
                out.append(convert_float(body, env, ctx))
                continue

            if env == "tabular":
                out.append(convert_tabular(t[a:c2], ctx))
                continue

            if env in ("center", "mdframed", "quote", "quotation", "adjustwidth",
                       "spacing", "flushleft", "flushright", "small", "footnotesize"):
                inner = convert_body(body, ctx)
                cls = {"quote": "pullquote", "quotation": "pullquote",
                       "mdframed": "frame", "center": "centered"}.get(env, "plainblock")
                out.append('<div class="%s">%s</div>' % (cls, inner))
                continue

            if env == "thebibliography":
                continue

            inner = convert_body(body, ctx)
            out.append('<div class="env-%s">%s</div>' % (env, inner))
            continue

        if t.startswith("\\epigraph", i):
            a1, nx = take_group(t, i + len("\\epigraph"))
            a2, nx2 = take_group(t, nx)
            out.append('<blockquote class="epigraph"><p>%s</p><cite>%s</cite></blockquote>'
                       % (inline(a1, ctx), inline(a2, ctx)))
            i = nx2
            continue

        if t.startswith("\\asterism", i):
            out.append('<p class="asterism" aria-hidden="true">\u2042</p>')
            i += len("\\asterism")
            continue

        if t.startswith("\\qline", i):
            a1, nx = take_group(t, i + len("\\qline"))
            out.append('<p class="qline">%s</p>' % inline(a1, ctx))
            i = nx
            continue

        buf += t[i]
        i += 1

    flush_text(buf)
    return "\n".join(out)


def _roman(n):
    out = ""
    for v, r in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
                 (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while n >= v:
            out += r; n -= v
    return out


_COUNTERS = {"arabic": ("decimal", str), "roman": ("lower-roman", _roman),
             "Roman": ("upper-roman", lambda n: _roman(n).upper()),
             "alph": ("lower-alpha", lambda n: chr(96 + n)),
             "Alph": ("upper-alpha", lambda n: chr(64 + n))}
_CTR = re.compile(r"\\(arabic|roman|Roman|alph|Alph)\*")


def list_label_spec(opt):
    """Read enumitem's label= and ref= from an enumerate's optional argument.
    Returns (css_counter_style, prefix, suffix, fmt), or None for plain numbering;
    fmt(n) is the text a \ref to item n should show."""
    def val(key):
        m = re.search(r"(?<![a-z])" + key + r"\s*=\s*", opt)
        if not m:
            return None
        k = m.end()
        d = 0
        j = k
        while j < len(opt) and not (opt[j] == "," and d == 0):
            d += opt[j] == "{"; d -= opt[j] == "}"; j += 1
        return opt[k:j]
    def plain(x):
        x = re.sub(r"\\(textbf|textup|textit|emph|textrm|textsc|bfseries|itshape|upshape)\b", "", x)
        return x.replace("{", "").replace("}", "").strip()
    lab = val("label")
    if not lab:
        return None
    lab = plain(lab)
    m = _CTR.search(lab)
    if not m:
        return None
    style, f = _COUNTERS[m.group(1)]
    pre, suf = lab[:m.start()], lab[m.end():]
    if style == "decimal" and pre == "" and suf == ".":
        return None
    ref = val("ref")
    if ref:
        ref = plain(ref)
        rm = _CTR.search(ref)
        rf = _COUNTERS[rm.group(1)][1] if rm else f
        rpre, rsuf = (ref[:rm.start()], ref[rm.end():]) if rm else (ref, "")
        fmt = lambda n: rpre + rf(n) + rsuf
    else:
        fmt = lambda n: pre + f(n) + suf.rstrip(".")
    return style, pre, suf, fmt


def convert_list(body, env, ctx, opt=None):
    spec = list_label_spec(opt) if (opt and env == "enumerate") else None
    body = re.sub(r"^\s*\[[^\]]*\]", "", body)
    items = re.split(r"\\item\b", body)
    lead = items[0]
    items = items[1:]
    tag = "ol" if env == "enumerate" else "ul"
    if env == "description":
        rows = []
        for it in items:
            lab, nx = take_opt(it, 0)
            rows.append("<dt>%s</dt><dd>%s</dd>" % (inline(lab or "", ctx),
                                                    convert_body(it[nx:], ctx)))
        return "<dl>" + "".join(rows) + "</dl>"
    rows = []
    for n_, it in enumerate(items, 1):
        lab, nx = take_opt(it, 0)
        if env == "enumerate":
            anc = "item-%d-%d" % (ctx["anchor_seq"], n_)
            for m in re.finditer(r"\\label\{([^}]*)\}", it[:400]):
                register_label(ctx, m.group(1).strip(),
                               spec[3](n_) if spec else str(n_), "Item", "", anc)
            rows.append('<li id="%s">%s</li>' % (anc, convert_body(it[nx:], ctx)))
        else:
            rows.append("<li>%s</li>" % convert_body(it[nx:], ctx))
    ctx["anchor_seq"] += 1
    pre = convert_body(lead, ctx) if lead.strip() else ""
    if spec:
        esc = lambda x: x.replace("&", "&amp;").replace('"', "&quot;").replace("'", "")
        return pre + '<ol class="lbl lbl-%s" style="--pre:\'%s\';--suf:\'%s\'">%s</ol>' % (
            spec[0], esc(spec[1]), esc(spec[2]), "".join(rows))
    return pre + "<%s>%s</%s>" % (tag, "".join(rows), tag)


def convert_tabular(chunk, ctx):
    f = find_env(chunk, "tabular")
    if not f:
        return ""
    a, b, c2 = f
    head_end = chunk.find("}", a) + 1
    spec, nx = take_group(chunk, head_end)
    body = chunk[nx:b]
    body = re.sub(r"\\(?:toprule|midrule|bottomrule|hline)\b", "\x01", body)
    rows = []
    for raw in body.split("\\\\"):
        raw = raw.replace("\x01", "").strip()
        if not raw:
            continue
        cells = []
        depth = 0; cur = ""
        k = 0
        while k < len(raw):
            ch = raw[k]
            if ch == "\\" and k + 1 < len(raw):
                cur += raw[k:k+2]; k += 2; continue
            if ch == "{": depth += 1
            elif ch == "}": depth -= 1
            if ch == "&" and depth == 0:
                cells.append(cur); cur = ""; k += 1; continue
            cur += ch; k += 1
        cells.append(cur)
        clean = []
        for c in cells:
            c = re.sub(r"\\multicolumn\{\d+\}\{[^}]*\}", "", c)
            clean.append(inline(c.strip(), ctx))
        rows.append(clean)
    if not rows:
        return ""
    head = rows[0]
    rest = rows[1:]
    h = "<thead><tr>" + "".join("<th>%s</th>" % c for c in head) + "</tr></thead>"
    bdy = "<tbody>" + "".join("<tr>" + "".join("<td>%s</td>" % c for c in r) + "</tr>"
                              for r in rest) + "</tbody>"
    return '<div class="tablewrap"><table>%s%s</table></div>' % (h, bdy)


def convert_float(body, env, ctx):
    is_tab = env.startswith("table")
    cap = ""
    cm = re.search(r"\\caption\s*\{", body)
    capnum = ""
    if cm:
        cap, nx = take_group(body, cm.end() - 1)
        if is_tab:
            ctx["tab"] += 1
            capnum = "%d.%d" % (ctx["chap"], ctx["tab"])
            kind = "Table"
        else:
            ctx["fig"] += 1
            capnum = "%d.%d" % (ctx["chap"], ctx["fig"])
            kind = "Figure"
        anc = ("tab-" if is_tab else "fig-") + capnum.replace(".", "-")
        tail = body[nx:nx+300]
        take_labels(tail, ctx, capnum, kind, smart(cap)[:120], anc)
        body = body[:cm.start()] + body[nx:]
    else:
        anc = "float-%d" % ctx["anchor_seq"]; ctx["anchor_seq"] += 1
        kind = "Table" if is_tab else "Figure"
    body = re.sub(r"\\label\{[^}]*\}", "", body)
    body = re.sub(r"\\(?:centering|small|footnotesize|scriptsize)\b", "", body)
    inner = convert_body(body, ctx)
    caphtml = ""
    if cap:
        caphtml = '<figcaption><span class="fignum">%s %s</span> %s</figcaption>' % (
            kind, capnum, inline(cap, ctx))
    return '<figure class="float %s" id="%s">%s%s</figure>' % (
        "tabfloat" if is_tab else "figfloat", anc, inner, capham(caphtml))


def capham(x):
    return x


# ---------------------------------------------------------------- driver

# wrappers that only scale their argument. HTML has no equivalent and needs none:
# keep the content, drop the box. name -> number of leading arguments to discard.
UNWRAP = {"fitwidth": 0, "resizebox": 2, "scalebox": 1, "rotatebox": 1,
          "adjustbox": 1, "makebox": 1, "framebox": 1, "parbox": 1,
          "mbox": 0, "raisebox": 1, "textnormal": 0, "protect": None}


def unwrap_boxes(t):
    """\\fitwidth{<table>} -> <table>. The generic inline cleanup cannot do this
    because the argument contains braces of its own."""
    for name, skip in UNWRAP.items():
        if skip is None:
            t = t.replace("\\" + name, "")
            continue
        pat = "\\" + name
        out = []
        i = 0
        while True:
            j = t.find(pat, i)
            if j < 0:
                out.append(t[i:]); break
            k = j + len(pat)
            if k < len(t) and t[k].isalpha():
                out.append(t[i:k]); i = k; continue
            ok = True
            for _ in range(skip):
                a, k2 = take_group(t, k)
                if k2 == k:
                    ok = False; break
                k = k2
            if not ok:
                out.append(t[i:k]); i = k; continue
            inner, k3 = take_group(t, k)
            if k3 == k:
                out.append(t[i:k]); i = k; continue
            out.append(t[i:j]); out.append(inner)
            i = k3
        t = "".join(out)
    return t


def expand_text_macros(t):
    """Substitute document macros (\\chSci -> Chapter~\\ref{ch:sci}) in the source, so
    the reference machinery sees a real \\ref instead of an opaque token."""
    if not TEXT_MACROS:
        return t
    names = sorted(TEXT_MACROS, key=len, reverse=True)
    pat = re.compile(r"\\(" + "|".join(names) + r")(?![a-zA-Z])")
    for _ in range(4):
        out = []
        i = 0
        hit = False
        for m in pat.finditer(t):
            if m.start() < i:
                continue
            nargs, body = TEXT_MACROS[m.group(1)]
            j = m.end()
            args = []
            for _k in range(nargs):
                a, j = take_group(t, j)
                args.append(a)
            rep = body
            for k, a in enumerate(args, 1):
                rep = rep.replace("#%d" % k, a)
            rep = rep.replace("\\xspace", "")
            out.append(t[i:m.start()]); out.append(rep)
            i = j
            hit = True
        out.append(t[i:])
        t = "".join(out)
        if not hit:
            break
    return t


def framed_minipages(t):
    """\fbox{\begin{minipage}{w} ... \end{minipage}} is how the print edition draws a boxed
    panel; on the web it becomes a frame, and the width argument is dropped."""
    key = "\\fbox{"
    out = []
    i = 0
    while True:
        j = t.find(key, i)
        if j < 0:
            break
        inner, nx = take_group(t, j + len(key) - 1)
        m = re.match(r"\s*\\begin\{minipage\}(?:\[[^\]]*\])?\{[^}]*\}(.*)\\end\{minipage\}\s*$", inner, re.S)
        if not m:
            out.append(t[i:j + len(key)]); i = j + len(key)
            continue
        out.append(t[i:j]); out.append("\\begin{mdframed}" + m.group(1) + "\\end{mdframed}")
        i = nx
    out.append(t[i:])
    return "".join(out)


def convert_file(path, chapnum, url, is_front=False):
    raw = open(os.path.join(ROOT, path)).read()
    t = unwrap_boxes(framed_minipages(expand_text_macros(strip_comments(raw))))
    ctx = new_ctx(chapnum, url)

    m = re.search(r"\\chapter\*?\s*\{", t)
    title = ""
    star = False
    if m:
        star = t[m.start():m.end()].find("*") >= 0
        title, nx = take_group(t, m.end() - 1)
        chkeys = []
        while True:
            lm = re.match(r"\s*\\label\{([^}]*)\}", t[nx:nx+400])
            if not lm:
                break
            chkeys.append(lm.group(1).strip()); nx += lm.end()
        t = t[nx:]
        for chkey in chkeys:
            register_label(ctx, chkey, str(chapnum) if not star else "", "Chapter",
                           title, "top")
        ctx["current"] = (str(chapnum) if not star else "", "Chapter", title)
    t = re.sub(r"\\addcontentsline\{[^}]*\}\{[^}]*\}\{[^}]*\}", "", t)
    t = re.sub(r"\\interludehead\{[^}]*\}\{[^}]*\}", "", t)
    t = stash_verb(t, ctx)
    t = stash_math(t, ctx)
    scan_math_labels(ctx, lambda k, n, kk, ti, a:
                     register_label(ctx, k, n, kk, ti, a))
    body = convert_body(t, ctx)
    body = restore_math(body, ctx)
    body = restore_verb(body, ctx)
    fns = ""
    if ctx["fn"]:
        items = []
        for k, f in enumerate(ctx["fn"], 1):
            c2 = new_ctx(chapnum, url)
            f2 = stash_math(f, c2)
            f2 = inline(f2, c2)
            f2 = restore_math(f2, c2)
            items.append('<li id="fn%d">%s <a class="fnback" href="#fnr%d">\u21a9</a></li>' % (k, f2, k))
        fns = '<section class="footnotes"><h2>Notes</h2><ol>%s</ol></section>' % "".join(items)
    title = smart(title)
    return dict(title=title, body=body + fns, star=star,
                words=len(re.findall(r"\w+", raw)))


def smart(s):
    s = s.replace("---", "\u2014").replace("--", "\u2013")
    s = s.replace("``", "\u201c").replace("''", "\u201d")
    s = re.sub(r"'", "\u2019", s)
    s = re.sub(r"\\[a-zA-Z]+\s*\{([^{}]*)\}", r"\1", s)
    s = re.sub(r"~", "\u00a0", s)
    return s


def parse_macros():
    global MATH_MACROS
    src = open(os.path.join(ROOT, "finding_mind.tex")).read()
    pre = src[:src.index("\\begin{document}")]
    macros = {}
    for m in re.finditer(r"\\(?:re)?newcommand\{?\\([a-zA-Z]+)\}?(?:\[(\d)\])?(?:\[[^\]]*\])?\s*\{", pre):
        name = m.group(1)
        nargs = int(m.group(2) or 0)
        body, _ = take_group(pre, m.end() - 1)
        if any(x in body for x in ["\\fontfamily", "\\selectfont", "\\makebox",
                                   "\\resizebox", "\\scalebox", "\\adjustbox",
                                   "\\parbox", "\\includegraphics", "\\ifdim",
                                   "\\item", "\\par", "\\vspace", "\\noindent",
                                   "\\begin", "\\headrulewidth", "\\centering"]):
            continue
        if any(x in body for x in TEXT_TRIGGERS):
            # font-shape switches mean nothing on the web; drop them from text macros
            body = re.sub(r"\\(upshape|normalfont)\b\s*", "", body)
            TEXT_MACROS[name] = (nargs, body)
            continue
        macros["\\" + name] = body
    for m in re.finditer(r"\\DeclareMathOperator\*?\{\\([a-zA-Z]+)\}\{([^}]*)\}", pre):
        macros["\\" + m.group(1)] = "\\operatorname{%s}" % m.group(2)
    MATH_MACROS = set(k[1:] for k in macros)
    return macros


def parse_bib():
    t = strip_comments(open(os.path.join(ROOT, "bibliography.tex")).read())
    f = find_env(t, "thebibliography")
    a, b, c2 = f
    body = t[t.find("}", t.find("}", a) + 1) + 1:b]
    chunks = re.split(r"\\bibitem\{", body)[1:]
    ctx = new_ctx(0, "bibliography.html")
    for k, ch in enumerate(chunks, 1):
        key, rest = ch.split("}", 1)
        rest = rest.replace("\\newblock", " ").strip()
        c2x = new_ctx(0, "bibliography.html")
        rest = stash_math(rest, c2x)
        h = inline(rest, c2x)
        h = restore_math(h, c2x)
        B.bib[key.strip()] = (k, h)


def render_tikz(refs=None):
    """compile each tikzpicture standalone and convert to SVG.
    refs: label -> printed number, used to resolve \\ref inside a picture (a
    standalone compile has no .aux to take them from)."""
    refs = refs or {}
    src = open(os.path.join(ROOT, "finding_mind.tex")).read()
    head = src[:src.index("\\begin{document}")]
    libs = "\n".join(re.findall(r"\\usetikzlibrary\{[^}]*\}", head))
    defs = "\n".join(re.findall(r"\\definecolor\{[^}]*\}\{[^}]*\}\{[^}]*\}", head))
    mac = []
    for m in re.finditer(r"\\(?:re)?newcommand\{?\\([a-zA-Z]+)\}?(?:\[(\d)\])?\s*\{", head):
        body, _ = take_group(head, m.end() - 1)
        if any(x in body for x in ["\\fontfamily", "\\selectfont", "\\makebox",
                                   "\\resizebox", "\\scalebox", "\\adjustbox",
                                   "\\parbox", "\\includegraphics", "\\ifdim",
                                   "\\item", "\\par", "\\vspace", "\\noindent",
                                   "\\begin", "\\headrulewidth", "\\centering",
                                   "\\fancy"]):
            continue
        n = ("[%s]" % m.group(2)) if m.group(2) else ""
        mac.append("\\providecommand{\\%s}%s{%s}" % (m.group(1), n, body))
    pre = ("\\usepackage{amsmath,amssymb,amsthm,mathtools,stmaryrd}\n"
           "\\usepackage{mathpazo}\n\\usepackage{xcolor}\n\\usepackage{tikz}\n"
           "\\usepackage{bussproofs}\\usepackage{mathpartir}\\usepackage{xspace}\n"
           + libs + "\n" + defs + "\n" + "\n".join(mac) + "\n")
    os.makedirs(FIGDIR, exist_ok=True)
    work = WORK
    os.makedirs(work, exist_ok=True)
    found = []
    for dirp in ["ThePledge", "TheTurn", "ThePrestige", "Interludes"]:
        d = os.path.join(ROOT, dirp)
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".tex"):
                continue
            t = strip_comments(open(os.path.join(d, fn)).read())
            pos = 0
            while True:
                f = find_env(t, "tikzpicture", pos)
                if not f:
                    break
                a, b, c2 = f
                found.append(t[a:c2])
                pos = c2
    # also the master file's part-map figure
    t = strip_comments(src)
    pos = src.index("\\begin{document}")
    while True:
        f = find_env(t, "tikzpicture", pos)
        if not f:
            break
        a, b, c2 = f
        found.append(t[a:c2])
        pos = c2
    ok = 0
    for chunk in found:
        h = hashlib.sha1(chunk.encode()).hexdigest()[:12]
        outsvg = os.path.join(FIGDIR, h + ".svg")
        if os.path.exists(outsvg):
            B.tikz[h] = h + ".svg"; ok += 1; continue
        body = expand_text_macros(chunk)
        body = re.sub(r"\\ref\{([^}]*)\}",
                      lambda m: refs.get(m.group(1).strip(), "??"), body)
        doc = ("\\documentclass[border=6pt]{standalone}\n" + pre +
               "\n\\begin{document}\n" + body + "\n\\end{document}\n")
        p = os.path.join(work, h + ".tex")
        open(p, "w").write(doc)
        r = subprocess.run(["pdflatex", "-interaction=nonstopmode", "-halt-on-error",
                            "-output-directory", work, p],
                           capture_output=True, timeout=120)
        pdf = os.path.join(work, h + ".pdf")
        if os.path.exists(pdf):
            subprocess.run(["pdftocairo", "-svg", pdf, outsvg], capture_output=True)
            if os.path.exists(outsvg):
                B.tikz[h] = h + ".svg"; ok += 1
    print("tikz rendered %d/%d" % (ok, len(found)))


if __name__ == "__main__":
    render_tikz()
    print("macros:", len(parse_macros()))
