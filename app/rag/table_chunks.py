"""对规格表按整行分块，重复表头与相邻的测试条件。"""
import re

TABLE = re.compile(
    r"<table\b[^>]*>.*?</table>|"
    r"^[^\n]*\|[^\n]*\n[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*\|[\s:|\-]*?\n(?:^[^\n]*\|[^\n]*(?:\n|$))+",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)


def split_around_tables(body, limit, split_prose):
    """HTML 合并单元格保留整表。超长 Markdown 表按行拆分。"""
    offset = 0
    for match in TABLE.finditer(body):
        before = body[offset:match.start()].strip()
        if before:
            yield from split_prose(before)
        table = match.group().strip()
        caption = before.split("\n\n")[-1] if before else ""
        after = body[match.end():].strip()
        note = after.split("\n\n")[0] if re.match(r"^(注|说明|条件|Note|\*)", after, re.I) else ""
        if table.lower().startswith("<table"):
            yield "\n".join(filter(None, [caption, table, note]))
        else:
            header, separator, *rows = table.splitlines()
            prefix = "\n".join(filter(None, [caption, header, separator]))
            block = prefix
            for row in rows:
                if block != prefix and len(block) + len(row) + len(note) + 2 > limit:
                    yield "\n".join(filter(None, [block, note]))
                    block = prefix
                block += "\n" + row
            yield "\n".join(filter(None, [block, note]))
        offset = match.end()
    if tail := body[offset:].strip():
        yield from split_prose(tail)
