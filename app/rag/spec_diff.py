"""按规格表的行、列和测试条件对比两个不可变的发布批次。"""
from collections import defaultdict
from decimal import Decimal, localcontext
import re
import unicodedata

def norm(text):
    return " ".join(unicodedata.normalize("NFKC", text).replace("−", "-").split())


NAME = {"参数", "参数名", "参数名称", "项目", "测试项", "测试项目", "测试参数", "parameter", "test item"}
MODEL = {"型号", "芯片型号", "器件型号", "model", "device"}
UNITS = {"单位", "unit", "units"}
LIMIT = {"限值类型", "类型", "limit type"}
VALUES = {"数值", "值", "限值", "value", "limit", "规格", "规格值", "参数值"}
BOUNDS = {"上限": "上限", "最大": "上限", "max": "上限", "下限": "下限", "最小": "下限",
          "min": "下限", "典型": "典型", "typ": "典型"}
PREFIX = {"": 0, "f": -15, "p": -12, "n": -9, "u": -6, "μ": -6, "m": -3,
          "k": 3, "M": 6, "G": 9}
QUANTITY = re.compile(r"(±?)([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d{1,3})?)\s*(\S*)")
UNIT = re.compile(r"([fpnuμmkMG]?)(A|V|Hz|Ω|W|F|s)")
CONDITION = re.compile(r"条件|温度|温区|量程|工况|电源|供电|偏置|工作电压|测试电压|负载|condition|temperature|range|\b(?:vdd|vcc|vgs|vds)\b", re.I)


def bound(name):
    names = name.lower()
    for word, abbreviation in (("maximum", "max"), ("minimum", "min"), ("typical", "typ")):
        names = names.replace(word, abbreviation)
    for token, label in BOUNDS.items():
        matched = re.search(r"\b" + token + r"\b", names) if token.isascii() else token in names
        if matched:
            return label
    return ""


def header(cell):
    match = re.fullmatch(r"(.*?)\s*[\[(]([^\]()]+)[\])]", norm(cell))
    return (match[1].strip(), match[2].strip()) if match else (norm(cell), "")


def quantity(text, unit):
    m = QUANTITY.fullmatch(norm(text))
    if not m:
        return None
    number = Decimal(m[2])
    # 限制极端指数，避免把异常输入展开为超长十进制串。
    if abs(number.as_tuple().exponent) > 100 or len(number.as_tuple().digits) > 28:
        return None
    suffix = m[3] or norm(unit)
    scaled = UNIT.fullmatch(suffix)
    if scaled:
        declared = UNIT.fullmatch(norm(unit))
        if unit and (not declared or declared[2] != scaled[2]):
            return None
        return number.scaleb(PREFIX[scaled[1]]), scaled[2], m[1], PREFIX[scaled[1]], suffix
    if suffix in {"", "°C", "%"} and (not unit or norm(unit) == suffix):
        return number, suffix, m[1], 0, suffix
    return None


def cells(line):
    inner = line.strip().removeprefix("|").removesuffix("|")
    return [s.strip().replace(r"\|", "|") for s in re.split(r"(?<!\\)\|", inner)]


def extract(chunks):
    groups = defaultdict(list)
    skipped = 0
    for chunk in chunks:
        section = chunk.get("parent_title") or chunk.get("title") or ""
        scope = re.sub(r"^#*\s*(?:第\s*\d+\s*页\s*[·:：-]?\s*)?", "", section)
        lines = chunk["content"].splitlines()
        fenced = False
        for i, line in enumerate(lines):
            if line.lstrip().startswith(("\x60\x60\x60", "~~~")):
                fenced = not fenced
            if fenced or not i or "|" not in line or not all(re.fullmatch(r":?-{3,}:?", s) for s in cells(line)):
                continue
            heads = [header(h) for h in cells(lines[i-1])]
            names = [name.lower() for name, _ in heads]
            values = [j for j, (name, unit) in enumerate(heads)
                      if not CONDITION.search(name) and (name.lower() in VALUES or bound(name) or unit)
                      and name.lower() not in NAME | MODEL | LIMIT | UNITS]
            start = i+1
            end = start
            while end < len(lines) and "|" in lines[end] and lines[end].strip():
                end += 1
            # 表外的短说明/脚注也可能限定温度、供电和量程。
            context = []
            for backwards, side in ((True, reversed(lines[:i-1])), (False, lines[end:])):
                block = []
                for s in side:
                    if not s.strip() and not block:
                        continue
                    if not s.strip() or s.startswith("#") or "|" in s:
                        break
                    block.append(s.strip())
                context.append(list(reversed(block)) if backwards else block)
            for raw in lines[start:end]:
                row = cells(raw)
                if not values or len(row) != len(heads):
                    skipped += 1
                    continue
                model = next((row[j] for j,n in enumerate(names) if n in MODEL), chunk.get("item_name", ""))
                parameter = next((row[j] for j,n in enumerate(names) if n in NAME), "")
                unit = next((row[j] for j,n in enumerate(names) if n in UNITS), "")
                limit = next((row[j] for j,n in enumerate(names) if n in LIMIT), "")
                conditions = [f"{heads[j][0]}={row[j]} {heads[j][1]}".strip()
                              for j,n in enumerate(names) if j not in values and n not in NAME | MODEL | LIMIT | UNITS]
                for j in values:
                    if row[j] in {"", "-", "—", "N/A"}:
                        continue
                    col, colunit = heads[j]
                    label = parameter or col
                    kind = bound(limit) or limit or bound(col) or bound(label)
                    # 同一行含多个带名称的量时保留列名，避免交叉配对。
                    if parameter and names[j] not in VALUES and not re.fullmatch(
                            r"上限|下限|最大值?|最小值?|典型值?|min\.?|max\.?|typ\.?", names[j]):
                        label = f"{parameter} / {col}"
                    caption, note = context
                    entry = dict(parameter=label, model=model, limit=kind, condition="；".join(sorted(conditions)+caption+note),
                                 value=row[j], unit=colunit or unit, document=chunk.get("file_title"),
                                 section=section, chunk_id=chunk.get("chunk_id"),
                                 quote="\n".join([*caption, lines[i-1], line, raw, *note]))
                    groups[(scope, norm(model), norm(label), norm(kind))].append(entry)
    return groups, skipped


def pair_status(left, right):
    a = quantity(left["value"], left["unit"])
    b = quantity(right["value"], right["unit"])
    if not a or not b or a[1:3] != b[1:3]:
        same = (left["value"], left["unit"]) == (right["value"], right["unit"])
        return ("相同" if same else "需核对"), ""
    with localcontext() as ctx:
        ctx.prec = 300
        delta = (b[0] - a[0]).scaleb(-b[3])
    if not delta:
        return ("单位等价" if a[4] != b[4] else "相同"), ""
    kind = right["limit"]
    if kind in {"上限", "下限"}:
        tighter = delta < 0 if kind == "上限" else delta > 0
        status = "限值收紧" if tighter else "限值放宽"
    else:
        status = "数值变化"
    return status, f"{delta:+f} {b[4]}".strip()


def compare_specs(before, after):
    left, skipped_left = extract(before)
    right, skipped_right = extract(after)
    changes = []

    def emit(status, a=None, b=None, delta=""):
        changes.append(dict(status=status, before=a, after=b, delta=delta))

    for key in sorted(left.keys() | right.keys()):
        remaining = [[], []]
        conditions = [defaultdict(list), defaultdict(list)]
        for mapping, entries in zip(conditions, (left[key], right[key])):
            for entry in entries:
                mapping[norm(entry["condition"])].append(entry)
        for cond in sorted(conditions[0].keys() | conditions[1].keys()):
            a, b = (m[cond] for m in conditions)
            if len(a) == len(b) == 1:
                status, delta = pair_status(a[0], b[0])
                emit(status, a[0], b[0], delta)
            elif a and b:
                for row in a:
                    emit("需核对", a=row)
                for row in b:
                    emit("需核对", b=row)
            else:
                remaining[0].extend(a)
                remaining[1].extend(b)
        a, b = remaining
        if len(a) == len(b) == 1:
            emit("条件变更", a[0], b[0])
        else:
            for row in a:
                emit("需核对" if b else "删除", a=row)
            for row in b:
                emit("需核对" if a else "新增", b=row)
    return dict(rows=changes, skipped_before=skipped_left, skipped_after=skipped_right)
