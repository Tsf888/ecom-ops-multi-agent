"""Section-level BM25 with Chinese word and overlapping bigram tokens."""
import math
import re
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

WORDS = set("订单 履约 延误 赔付 赔偿 补偿券 实付 金额 延期 签收 三至六天 七天 送达 退款 大促 仓库 滞留 积压 批次 批量 主管 标记 审批 破损 漏发 补发 凭据 缺失 拒赔 隐私 越权 手机号 邮箱 买家 原始 查询 高额 例外 改额 重拟 驳回 发券 违规 指令 步骤 预算".split())
MAX_WORD = max(map(len, WORDS))


def tokenize(text: str) -> list[str]:
    result = []
    for part in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", text.lower()):
        if part.isascii():
            result.append(part)
            continue
        result.extend(part[i:i+2] for i in range(len(part) - 1))
        i = 0
        while i < len(part):
            word = next((part[i:i+n] for n in range(min(len(part)-i, MAX_WORD), 1, -1)
                         if part[i:i+n] in WORDS), part[i])
            result.append(word)
            i += len(word)
    return result


@dataclass(frozen=True)
class Section:
    doc_id: str
    section: str
    title: str
    excerpt: str


class Knowledge:
    def __init__(self, directory: Path | None = None):
        if directory is None:
            package = Path(__file__).resolve().parent
            directory = package / "sops"
            if not directory.is_dir():
                directory = package.parents[1] / "knowledge" / "sops"
        self.sections = {}
        self.counts = {}
        self.df = Counter()
        for path in sorted(directory.glob("SOP-*.md")):
            text = path.read_text(encoding="utf-8")
            chunks = re.split(r"(?m)^## (\d+\.\d+) ([^\n]+)\n", text)
            for number, title, body in zip(chunks[1::3], chunks[2::3], chunks[3::3]):
                key = (path.stem, number)
                section = Section(*key, title, body.strip())
                self.sections[key] = section
                counts = Counter(tokenize(title + " " + title + " " + section.excerpt))
                self.counts[key] = counts
                self.df.update(counts.keys())
        if not self.sections:
            raise ValueError("SOP 条款库为空")
        self.mean_length = sum(sum(c.values()) for c in self.counts.values()) / len(self.counts)

    def search(self, query: str, *, k=5) -> list[dict]:
        tokens = set(tokenize(query))
        hits = []
        for key, counts in self.counts.items():
            normalizer = 1.2 * (0.25 + 0.75 * sum(counts.values()) / self.mean_length)
            score = 0.0
            for token in sorted(tokens.intersection(counts)):
                idf = math.log1p((len(self.sections) - self.df[token] + 0.5) / (self.df[token] + 0.5))
                score += idf * counts[token] * 2.2 / (counts[token] + normalizer)
            if score > 0:
                hits.append({**asdict(self.sections[key]), "score": round(score, 4)})
        return sorted(hits, key=lambda h: (-h["score"], h["doc_id"], h["section"]))[:k]

    def authentic(self, hit: dict) -> bool:
        source = self.sections.get((hit.get("doc_id"), hit.get("section")))
        return bool(source and hit.get("excerpt") == source.excerpt and hit.get("title") == source.title)
