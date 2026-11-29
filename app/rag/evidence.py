"""按行校验模型给出的证据，流式和同步请求共用相同的输出逻辑。"""
import json
import re

INSUFFICIENT = "现有资料未提供足以回答该问题的依据。"
TYPICAL_ONLY = "该依据仅列出典型值，未给出所问的最大值。"
UNIT = r"(?:°[CF]|℃|%|[fnpμµmkMGT]?(?:Hz|Ω|Ohm|A|V|W|F|s))"
NUMERIC = r"[+±−-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
NUMBER = re.compile(r"0[xX][0-9a-fA-F]+|" + NUMERIC + "(?:" + UNIT + ")?")


def compact(text):
    return re.sub(r"\s+", "", text).replace("µ", "μ").replace("℃", "°C").replace("−", "-")


def number_tokens(text):
    return {value.lower() if value.startswith(("0x", "0X")) else value
            for value in NUMBER.findall(compact(text))}


def table_rows(quote):
    def cells(line):
        return [c.strip() for c in line.strip().strip("|").split("|")]

    lines = quote.splitlines()
    for i in range(1, len(lines)):
        if "|" not in lines[i] or not all(re.fullmatch(r":?-{3,}:?", c) for c in cells(lines[i])):
            continue
        for row in lines[i + 1:]:
            if "|" not in row:
                break
            yield zip(cells(lines[i - 1]), cells(row))

    # 对合并单元格不猜测列归属，原表仍保留在引用中。
    if "<tr" in quote.lower() and not re.search(r"(?:rowspan|colspan)\s*=", quote, re.I):
        rows = []
        for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", quote, re.I | re.S):
            cols = re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", tr, re.I | re.S)
            rows.append([re.sub(r"<[^>]+>", "", c).strip() for c in cols])
        for row in rows[1:]:
            yield zip(rows[0], row)


def supported_numbers(quote, model):
    values = number_tokens(quote) | number_tokens(model)
    # 规格表常将单位写在列名里。只给同一列的数据添加该列的单位。
    for row in table_rows(quote):
        for header, cell in row:
            unit = re.search(r"[（(\[]\s*(" + UNIT + r")\s*[）)\]]", header)
            if unit:
                values.update(n + compact(unit[1]) for n in re.findall(NUMERIC, compact(cell)))
    return values


def grounded_lines(deltas, documents, question=""):
    """模型每行给出一条结论和一段原文。只向客户端发送已核对的行。"""
    pending = ""
    for delta in deltas:
        pending += delta
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            if result := validate_claim(line, documents, question):
                yield result
    if result := validate_claim(pending, documents, question):
        yield result


def validate_claim(line, documents, question=""):
    try:
        row = json.loads(line)
    except (ValueError, TypeError):
        return None
    if not isinstance(row, dict):
        return None
    ref, quote, claim = (row.get(k) for k in ("source", "quote", "claim"))
    if type(ref) is not int or not 1 <= ref <= len(documents):
        return None
    if not all(isinstance(x, str) and x.strip() for x in (quote, claim)):
        return None
    doc = documents[ref - 1]
    models = {d["item_name"] for d in documents if d.get("item_name")}
    requested = {m for m in models if re.search(
        r"(?<![A-Za-z0-9])" + re.escape(m) + r"(?![A-Za-z0-9])", question, re.I)}
    if requested and doc.get("item_name") and doc["item_name"] not in requested:
        return None
    if compact(quote) not in compact(doc.get("text") or ""):
        return None
    # 保护数值及紧随的单位。型号可能位于元数据中。
    allowed = supported_numbers(quote, doc.get("item_name") or "")
    if not number_tokens(claim).issubset(allowed):
        return None
    limit = r"最大|上限|maximum|\bmax\b"
    if re.search(r"典型|typical|\btyp\b", quote, re.I) and not re.search(limit, quote, re.I):
        if re.search(limit, question, re.I):
            claim = TYPICAL_ONLY
        elif re.search(limit, claim, re.I):
            return None
    citation = {
        "source": ref, "chunk_id": doc.get("chunk_id"), "document_id": doc.get("document_id"),
        "document": doc.get("file_title") or doc.get("title"),
        "version": doc.get("version"), "section": doc.get("parent_title") or doc.get("title"),
        "quote": quote.strip(), "url": doc.get("url"),
    }
    return claim.strip() + f" [{ref}]", citation
