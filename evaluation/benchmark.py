"""在固定语料上对比三条检索路径。运行 python -m evaluation.benchmark。"""
import argparse
from collections import Counter
from contextlib import ExitStack
import json
import math
from pathlib import Path
import re
import time
from unittest.mock import patch
from uuid import uuid4

import numpy as np

from app.rag.evidence import INSUFFICIENT, TYPICAL_ONLY, compact, validate_claim

ROOT = Path(__file__).resolve().parent
MODES = ("dense", "hybrid", "hybrid_rerank")


def load_data():
    docs = []
    for path in sorted((ROOT / "corpus").glob("*.md")):
        for heading, body in re.findall(r"^## (.+?)\n([\s\S]*?)(?=^## |\Z)", path.read_text(encoding="utf8"), re.M):
            page, section = heading.split(" · ")
            model = path.stem.split("-")[0]
            docs.append({"key": f"{path.stem}/{section}", "text": body.strip(), "title": heading,
                         "file_title": path.stem, "document_id": path.stem, "item_name": model,
                         "version": "Rev. D" if model == "TMP117" else "Rev. A", "page": page})
    cases = [json.loads(line) for line in (ROOT / "questions.jsonl").read_text(encoding="utf8").splitlines()]
    keys = {d["key"] for d in docs}
    if len(keys) != len(docs) or len({q["id"] for q in cases}) != len(cases):
        raise ValueError("重复的章节或题号")
    for q in cases:
        if not set(q["evidence"]) <= keys or bool(q["evidence"]) != bool(q["required"]):
            raise ValueError(f"题目标注无效 {q['id']}")
    return docs, cases


def tokens(text):
    words = re.findall(r"[a-z]+[a-z0-9]*|[±+-]?\d+(?:\.\d+)?|[\u3400-\u9fff]+", text.lower())
    result = []
    for word in words:
        if "\u3400" <= word[0] <= "\u9fff":
            result.extend(word)
            result.extend(word[i:i+2] for i in range(len(word) - 1))
        else:
            result.append(word)
    return result


def unit(vec):
    return vec / np.maximum(np.linalg.norm(vec, axis=-1, keepdims=True), 1e-12)


class OfflineIndex:
    """用同一语料训练 LSA 表示，混合 TF-IDF，再在候选中使用 BM25 重排。"""
    def __init__(self, docs):
        self.docs = docs
        counts = [Counter(tokens(d["file_title"] + " " + d["title"] + " " + d["text"])) for d in docs]
        vocab = sorted(set().union(*counts))
        self.vocab = {word: i for i, word in enumerate(vocab)}
        tf = np.array([[row[w] for w in vocab] for row in counts], dtype=float)
        df = np.count_nonzero(tf, axis=0)
        self.idf = np.log((len(docs) + 1) / (df + 1)) + 1
        self.sparse = unit(np.log1p(tf) * self.idf)
        _, _, vt = np.linalg.svd(self.sparse, full_matrices=False)
        self.basis = vt[:min(8, len(vt))]
        self.dense = unit(self.sparse @ self.basis.T)
        lengths = tf.sum(axis=1, keepdims=True)
        self.bm25 = np.log1p((len(docs) - df + 0.5) / (df + 0.5)) * tf * 2.2 / (
            tf + 1.2 * (0.25 + 0.75 * lengths / lengths.mean()))

    def retrieve(self, question, mode):
        q = np.zeros(len(self.vocab))
        for word in tokens(question):
            if word in self.vocab:
                q[self.vocab[word]] += 1
        sparse_q = unit(np.log1p(q) * self.idf)
        dense_scores = self.dense @ unit(self.basis @ sparse_q)
        scores = dense_scores if mode == "dense" else 0.9 * dense_scores + 0.1 * (self.sparse @ sparse_q)
        order = np.argsort(-scores, kind="stable")[:10]
        if mode == "hybrid_rerank":
            order = order[np.argsort(-(self.bm25[order] @ (q > 0)), kind="stable")]
        return [self.docs[i] for i in order[:5]]

    def answer(self, question, docs):
        # 单条抽取式答案是本地对照，输入只有问题和检索结果。
        query_terms = set(tokens(question))
        best = (0.0, 0, "")
        for i, d in enumerate(docs, 1):
            for sentence in re.split(r"[。\n]", d["text"]):
                if not sentence.strip() or not re.search(r"[a-zA-Z0-9\u3400-\u9fff]", sentence):
                    continue
                terms = set(tokens(sentence))
                score = len(query_terms & terms) / max(len(query_terms | terms), 1)
                if score > best[0]:
                    best = score, i, sentence
        score, source, quote = best
        if score < 0.15:
            return INSUFFICIENT, []
        # 复用线上逐条引用校验器。
        result = validate_claim(json.dumps(dict(source=source, claim=quote, quote=quote)), docs, question)
        return (result[0], [source]) if result else (INSUFFICIENT, [])


class BgeIndex:
    """使用独立临时集合验证真实 Milvus、BGE 召回/重排和聊天模型。"""
    def __init__(self, docs, resources):
        from app.infra.config import infra_config
        from app.infra.llm import llm_provider
        from app.infra.vectorstore import milvus_gateway
        from app.rag.document_versions import manifest_collection
        from app.rag.import_.embedding_service import generate_chunk_embeddings
        from app.rag.import_.index_service import index_chunks, prepare_chunks_collection
        from app.rag.import_.item_name_service import apply_item_name
        from app.rag.import_.split_service import refine_chunks, split_by_titles

        self.provider = llm_provider
        self.models = sorted({d["item_name"] for d in docs})
        name = "rag_eval_" + uuid4().hex
        resources.enter_context(patch.object(infra_config.milvus, "chunks_collection", name))
        db = milvus_gateway.client()
        if db is None:
            raise RuntimeError("无法连接评测所需的 Milvus")
        prepare_chunks_collection()
        resources.callback(db.drop_collection, collection_name=name)
        resources.callback(manifest_collection(name).drop)
        metadata = {d["document_id"]: d for d in docs}
        for path in sorted((ROOT / "corpus").glob("*.md")):
            doc = metadata[path.stem]
            sections = split_by_titles(path.read_text(encoding="utf8"), path.stem)
            chunks = apply_item_name(refine_chunks(sections), doc["item_name"])
            state = dict(chunks=chunks, local_file_path=str(path), file_title=path.stem,
                         item_name=doc["item_name"], document_id=path.stem, document_version=doc["version"])
            index_chunks(generate_chunk_embeddings(state))

    def retrieve(self, question, mode):
        from app.rag.query.rerank_service import merge_rrf_and_web, score_and_sort_chunks
        from app.rag.query.search_embedding_service import search_chunks
        chunks = search_chunks(rewritten_query=question, item_names=self.models, limit=10,
                               dense_only=mode == "dense")
        docs = merge_rrf_and_web(chunks, [])
        if mode == "hybrid_rerank":
            docs = score_and_sort_chunks({"original_query": question}, docs)
        for doc in docs:
            section = doc["parent_title"].split(" · ", 1)[-1]
            doc["key"] = f"{doc['file_title']}/{section}"
        return docs[:5]

    def answer(self, question, docs):
        from app.rag.query.answer_output_service import build_answer_prompt
        from app.rag.evidence import grounded_lines
        prompt = build_answer_prompt(docs, question, [], [])
        response = self.provider.chat().invoke(prompt)
        lines = list(grounded_lines([response.content], docs, question))
        return "\n".join(text for text, _ in lines) or INSUFFICIENT, [c["source"] for _, c in lines]


def contains_term(answer, term):
    pattern = re.escape(compact(term).lower())
    # 数字小数必须完整匹配，例如 ±0.1 不匹配 ±0.15。
    if term[0].isdigit():
        pattern = r"(?<![\d.])" + pattern
    if term[-1].isdigit():
        pattern += r"(?![\d.])"
    return re.search(pattern, compact(answer).lower()) is not None


def evaluate(index, cases):
    rows = []
    for q in cases:
        for mode in MODES:
            start = time.perf_counter()
            docs = index.retrieve(q["question"], mode)
            retrieved = time.perf_counter()
            answer, refs = index.answer(q["question"], docs)
            elapsed = time.perf_counter() - start
            keys = [d["key"] for d in docs]
            evidence = set(q["evidence"])
            cited = {keys[i - 1] for i in refs}
            hit = evidence.issubset(keys) if evidence else None
            correct = (evidence <= cited and all(contains_term(answer, t) for t in q["required"])
                       if evidence else answer == INSUFFICIENT or answer.startswith(TYPICAL_ONLY))
            rows.append(dict(id=q["id"], question=q["question"], mode=mode, retrieved=keys,
                             expected=q["evidence"], hit=hit, answer=answer, cited=sorted(cited),
                             matched=correct, retrieval_ms=(retrieved-start)*1000, total_ms=elapsed*1000))
    return rows


def summary(rows):
    result = {}
    for mode in MODES:
        part = [r for r in rows if r["mode"] == mode]
        positives = [r for r in part if r["hit"] is not None]
        negatives = [r for r in part if r["hit"] is None]
        result[mode] = dict(hit_at_5=sum(r["hit"] for r in positives), answerable=len(positives),
                            answer_rule_pass=sum(r["matched"] for r in part), questions=len(part),
                            correct_abstentions=sum(r["matched"] for r in negatives), unanswerable=len(negatives))
        for col in ("retrieval_ms", "total_ms"):
            times = sorted(r[col] for r in part)
            result[mode]["p95_" + col] = round(times[math.ceil(len(times)*0.95)-1], 3)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", choices=("offline", "bge"), default="offline")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    docs, questions = load_data()
    with ExitStack() as resources:
        index = OfflineIndex(docs) if args.backend == "offline" else BgeIndex(docs, resources)
        rows = evaluate(index, questions)
    report = dict(backend=args.backend, summary=summary(rows), results=rows)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
