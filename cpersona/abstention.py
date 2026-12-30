"""Latin/CJK lexical IDF-coverage abstention signal for CPersona ``reconstruct``.

Opt-in via ``CPERSONA_ABSTENTION_ENABLED=true`` (default ``false``, preserving exact
existing responses when off). Computes query content-term coverage and corpus IDF
coverage over returned evidence items so callers can detect ungrounded / out-of-corpus
queries even when dense cosine similarities stay high across topically related text.

Scope note: lexical extraction targets Latin/alphanumeric tokens plus Japanese/CJK
Kanji and Katakana compounds. When no content terms can be extracted from a query
(e.g., pure punctuation or scripts outside Latin/CJK), ``decision`` is reported as
``"unassessed"`` rather than ``"pass"`` so callers can distinguish unassessed queries
from lexically grounded evidence.
"""

from __future__ import annotations

import dataclasses
import math
import re
from typing import Any, Sequence

from . import config
from .isolation import isolation_where, source_id_where

# Latin/alphanumeric + CJK content-term extractors.
# _QUOTE_RE requires no whitespace inside quotes so multi-word phrases are not double-counted
# alongside their constituent words.
_QUOTE_RE = re.compile(r'["\'「『]([^\s"\'」』]{2,64})["\'」』]')
_KATA_RE = re.compile(r"[ァ-ヶー]{2,}")
_KANJI_RE = re.compile(r"[一-龠々]{2,}")
_ALNUM_RE = re.compile(r"[A-Za-z][A-Za-z0-9._\-/]{1,}|[0-9]+[A-Za-z]+")

_GENERIC_STOPWORDS: frozenset[str] = frozenset(
    {
        # English function words
        "the", "and", "for", "with", "that", "this", "from", "what", "when", "where",
        "which", "who", "how", "are", "was", "were", "have", "has", "had", "does",
        "did", "not", "can", "could", "would", "should", "about", "into", "your",
        # Japanese generic nouns/auxiliaries
        "こと", "もの", "ため", "よう", "これ", "それ", "あれ", "どれ", "現在",
        "正確", "具体", "内容", "方法", "場合", "状態", "確認", "決定",
    }
)


MAX_TERM_LEN = 128


def extract_query_terms(query: str, *, max_terms: int = 20, max_term_len: int = MAX_TERM_LEN) -> list[str]:
    """Extract deduplicated content terms from a query string (Latin + CJK, up to ``max_terms``)."""
    terms: list[str] = []
    seen: set[str] = set()
    for pat in (_QUOTE_RE, _KATA_RE, _KANJI_RE, _ALNUM_RE):
        for raw in pat.findall(query or ""):
            t = raw.strip()
            tl = t.lower()
            if len(t) < 2 or len(t) > max_term_len or tl in _GENERIC_STOPWORDS or tl in seen:
                continue
            seen.add(tl)
            terms.append(t)
            if len(terms) >= max_terms:
                return terms
    return terms


def extract_cjk_kanji_terms(query: str, *, max_term_len: int = MAX_TERM_LEN) -> list[str]:
    """Extract deduplicated Kanji compound terms (empty for non-CJK queries)."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in _KANJI_RE.findall(query or ""):
        if len(raw) > max_term_len or raw in _GENERIC_STOPWORDS or raw in seen:
            continue
        seen.add(raw)
        out.append(raw)
    return out


@dataclasses.dataclass(frozen=True)
class PreparedAbstention:
    """Pre-fetched scope-isolated DF statistics and candidate similarities for ``reconstruct``.

    Built once before ``reconstruct``'s budget/mode cap search so that each candidate
    prefix can evaluate its ``abstention`` field purely in memory and have its serialized
    token count included inside ``MODE_CAPS[mode]``.
    """

    query: str
    terms: tuple[str, ...]
    term_doc_freqs: dict[str, int]
    corpus_size: int
    sim_by_ref: dict[str, float]


def evaluate_evidence_coverage(
    *,
    query: str,
    evidence_texts: Sequence[str],
    term_doc_freqs: dict[str, int],
    corpus_size: int,
    max_similarity: float | None = None,
    degraded: bool = False,
    strong_idf_max: float | None = None,
    caution_idf_max: float | None = None,
    strong_cos_min: float | None = None,
    caution_cos_min: float | None = None,
    combo_cos_max: float | None = None,
) -> dict[str, Any]:
    """Compute additive abstention signal (`pass` | `caution` | `strong` | `unassessed`)."""
    strong_max = config.ABSTENTION_STRONG_IDF_MAX if strong_idf_max is None else float(strong_idf_max)
    caution_max = config.ABSTENTION_CAUTION_IDF_MAX if caution_idf_max is None else float(caution_idf_max)
    s_cos_min = config.ABSTENTION_STRONG_COS_MIN if strong_cos_min is None else float(strong_cos_min)
    c_cos_min = config.ABSTENTION_CAUTION_COS_MIN if caution_cos_min is None else float(caution_cos_min)
    c_cos_max = config.ABSTENTION_COMBO_COS_MAX if combo_cos_max is None else float(combo_cos_max)

    sim_val: float | None = (
        float(max_similarity)
        if isinstance(max_similarity, (int, float)) and not isinstance(max_similarity, bool) and math.isfinite(float(max_similarity))
        else None
    )

    if not evidence_texts:
        return {
            "decision": "strong",
            "reason": "no_evidence",
            "idf_coverage": 0.0,
            "token_coverage": 0.0,
            "kanji_coverage": None,
            "max_similarity": None,
            "query_terms": 0,
        }

    if degraded:
        return {
            "decision": "caution",
            "reason": "embedding_degraded",
            "idf_coverage": None,
            "token_coverage": None,
            "kanji_coverage": None,
            "max_similarity": None if sim_val is None else round(sim_val, 4),
            "query_terms": len(extract_query_terms(query)),
        }

    terms = extract_query_terms(query)
    if not terms:
        if sim_val is not None and s_cos_min > 0.0 and sim_val < s_cos_min:
            dec, rsn = "strong", "low_semantic_similarity"
        elif sim_val is not None and c_cos_min > 0.0 and sim_val < c_cos_min:
            dec, rsn = "caution", "borderline_similarity"
        else:
            dec, rsn = "unassessed", "no_extractable_terms"
        return {
            "decision": dec,
            "reason": rsn,
            "idf_coverage": None,
            "token_coverage": None,
            "kanji_coverage": None,
            "max_similarity": None if sim_val is None else round(sim_val, 4),
            "query_terms": 0,
        }

    combined_lower = "\n".join(evidence_texts).lower()
    n_docs = max(1, int(corpus_size))
    weights: list[float] = []
    hits: list[bool] = []
    for t in terms:
        tl = t.lower()
        df = max(0, int(term_doc_freqs.get(tl, 0)))
        weights.append(math.log(1.0 + n_docs / (1.0 + df)))
        hits.append(tl in combined_lower)

    denom = sum(weights)
    idf_cov = (sum(w for w, h in zip(weights, hits) if h) / denom) if denom > 0.0 else 0.0
    tok_cov = sum(1 for h in hits if h) / len(terms)

    kanji_terms = extract_cjk_kanji_terms(query)
    kanji_cov: float | None = (
        sum(1 for k in kanji_terms if k.lower() in combined_lower) / len(kanji_terms)
        if kanji_terms
        else None
    )

    if sim_val is not None and s_cos_min > 0.0 and sim_val < s_cos_min:
        decision, reason = "strong", "low_semantic_similarity"
    elif idf_cov < strong_max and (sim_val is None or sim_val <= c_cos_max):
        decision, reason = "strong", "low_idf_coverage"
    elif kanji_cov is not None and kanji_cov <= 0.0 and idf_cov < caution_max and (sim_val is None or sim_val <= c_cos_max):
        decision, reason = "strong", "zero_kanji_low_idf"
    elif (sim_val is not None and c_cos_min > 0.0 and sim_val < c_cos_min) or idf_cov < caution_max:
        decision, reason = "caution", "borderline_coverage"
    else:
        decision, reason = "pass", "grounded"

    return {
        "decision": decision,
        "reason": reason,
        "idf_coverage": round(idf_cov, 4),
        "token_coverage": round(tok_cov, 4),
        "kanji_coverage": None if kanji_cov is None else round(kanji_cov, 4),
        "max_similarity": None if sim_val is None else round(sim_val, 4),
        "query_terms": len(terms),
    }


async def _single_pass_table_dfs(
    db: Any,
    table: str,
    text_col: str,
    *,
    agent_id: str | None,
    channel: str,
    project_id: str | None,
    source_id: str,
    include_source: bool,
    terms_lower: Sequence[str],
) -> tuple[int, list[int]]:
    """Compute ``(row_count, [df_for_term...])`` in a single SQL pass via literal ``instr``."""
    iso = isolation_where(agent_id=agent_id, project_id=project_id, channel=channel)
    src = source_id_where(source_id) if include_source else source_id_where("")
    agg_parts = ["COUNT(*)"]
    agg_params: list[Any] = []
    for tl in terms_lower:
        agg_parts.append(f"COALESCE(SUM(CASE WHEN instr(LOWER({text_col}), ?) > 0 THEN 1 ELSE 0 END), 0)")
        agg_params.append(tl)
    if iso.clause:
        sql = f"SELECT {', '.join(agg_parts)} FROM {table} WHERE {iso.clause}{src.and_clause}"
        where_params: tuple[Any, ...] = (*iso.params, *src.params)
    elif src.clause:
        sql = f"SELECT {', '.join(agg_parts)} FROM {table} WHERE 1=1{iso.and_clause}{src.and_clause}"
        where_params = (*iso.params, *src.params)
    else:
        sql = f"SELECT {', '.join(agg_parts)} FROM {table} WHERE 1=1{iso.and_clause}"
        where_params = iso.params
    row = await (await db.execute(sql, (*agg_params, *where_params))).fetchone()
    if not row:
        return 0, [0] * len(terms_lower)
    return int(row[0] or 0), [int(row[i + 1] or 0) for i in range(len(terms_lower))]


async def prepare_reconstruct_abstention(
    db: Any,
    *,
    agent_id: str,
    channel: str,
    project_id: str | None,
    source_id: str = "",
    query: str,
    candidate_refs: Sequence[str],
    query_vec: Sequence[float] | None = None,
) -> PreparedAbstention:
    """Prefetch scope-isolated DF counts and candidate similarities in one DB round-trip."""
    terms = tuple(extract_query_terms(query))
    terms_lower = [t.lower() for t in terms]
    mem_n, mem_dfs = await _single_pass_table_dfs(
        db,
        "memories",
        "content",
        agent_id=agent_id,
        channel=channel,
        project_id=project_id,
        source_id=source_id,
        include_source=True,
        terms_lower=terms_lower,
    )

    # Mirror memory_handlers episode visibility rule: episodes have no per-user source tag,
    # so a source-scoped recall sees episodes only when a channel scopes them too.
    episodes_visible = not source_id or bool(channel)
    if episodes_visible:
        ep_n, ep_dfs = await _single_pass_table_dfs(
            db,
            "episodes",
            "summary",
            agent_id=agent_id,
            channel=channel,
            project_id=project_id,
            source_id="",
            include_source=False,
            terms_lower=terms_lower,
        )
    else:
        ep_n, ep_dfs = 0, [0] * len(terms_lower)

    corpus_size = mem_n + ep_n
    dfs = {tl: mem_dfs[i] + ep_dfs[i] for i, tl in enumerate(terms_lower)}

    sim_by_ref: dict[str, float] = {}
    if query_vec is not None and candidate_refs:
        import numpy as np

        qv = np.asarray(query_vec, dtype=np.float32)
        q_norm = float(np.linalg.norm(qv))
        if q_norm > 1e-12:
            qn = qv / q_norm
            mem_ids: list[int] = []
            ep_ids: list[int] = []
            for ref in candidate_refs:
                if not isinstance(ref, str) or ":" not in ref:
                    continue
                kind, raw_id = ref.split(":", 1)
                try:
                    int_id = int(raw_id)
                except ValueError:
                    continue
                if kind == "mem":
                    mem_ids.append(int_id)
                elif kind == "ep" and episodes_visible:
                    ep_ids.append(int_id)

            # Respect embedding model rejection policy (CPERSONA_EMBEDDING_MODEL_MODE=reject)
            # so vectors rejected by search cannot relax abstention via high cosine similarity.
            from . import vector as _vector

            all_rids = [("mem", i) for i in set(mem_ids)] + [("ep", i) for i in set(ep_ids)]
            rejected = await _vector.rejected_rids(db, all_rids) if all_rids else set()
            mem_ids = [i for i in mem_ids if ("mem", i) not in rejected]
            ep_ids = [i for i in ep_ids if ("ep", i) not in rejected]

            iso = isolation_where(agent_id=agent_id, project_id=project_id, channel=channel)
            src = source_id_where(source_id)
            table_specs = (
                ("mem", "memories", mem_ids, f"{iso.and_clause}{src.and_clause}", (*iso.params, *src.params)),
                ("ep", "episodes", ep_ids, iso.and_clause, iso.params),
            )
            for kind, table, ids, extra_sql, extra_params in table_specs:
                if not ids:
                    continue
                uniq_ids = sorted(set(ids))
                marks = ",".join("?" for _ in uniq_ids)
                cur = await db.execute(
                    f"SELECT id, embedding FROM {table} WHERE id IN ({marks}) AND embedding IS NOT NULL{extra_sql}",
                    (*uniq_ids, *extra_params),
                )
                for row_id, blob in await cur.fetchall():
                    if not isinstance(blob, (bytes, bytearray)) or len(blob) != qv.size * 4:
                        continue
                    rv = np.frombuffer(blob, dtype=np.float32)
                    r_norm = float(np.linalg.norm(rv))
                    if r_norm > 1e-12:
                        sim = float(np.dot(qn, rv / r_norm))
                        if math.isfinite(sim):
                            sim_by_ref[f"{kind}:{row_id}"] = sim

    return PreparedAbstention(
        query=query,
        terms=terms,
        term_doc_freqs=dfs,
        corpus_size=corpus_size,
        sim_by_ref=sim_by_ref,
    )


def evaluate_prepared_abstention(
    prepared: PreparedAbstention,
    *,
    items: Sequence[dict[str, Any]],
    degraded: bool = False,
) -> dict[str, Any]:
    """Evaluate abstention purely in memory from pre-fetched scope statistics."""
    evidence_texts = [str(it.get("content") or "") for it in items if isinstance(it, dict)]
    max_sim: float | None = None
    for it in items:
        if not isinstance(it, dict):
            continue
        ref = it.get("head_ref")
        if isinstance(ref, str) and ref in prepared.sim_by_ref:
            sim = prepared.sim_by_ref[ref]
            if max_sim is None or sim > max_sim:
                max_sim = sim
    return evaluate_evidence_coverage(
        query=prepared.query,
        evidence_texts=evidence_texts,
        term_doc_freqs=prepared.term_doc_freqs,
        corpus_size=prepared.corpus_size,
        max_similarity=max_sim,
        degraded=degraded,
    )


async def compute_reconstruct_abstention(
    db: Any,
    *,
    agent_id: str,
    channel: str,
    project_id: str | None,
    source_id: str = "",
    query: str,
    items: Sequence[dict[str, Any]],
    query_vec: Sequence[float] | None = None,
    degraded: bool = False,
) -> dict[str, Any]:
    """One-shot helper computing scope-isolated abstention directly for ``items``."""
    if degraded or not items:
        return evaluate_evidence_coverage(
            query=query,
            evidence_texts=[str(it.get("content") or "") for it in items if isinstance(it, dict)],
            term_doc_freqs={},
            corpus_size=0,
            max_similarity=None,
            degraded=degraded,
        )
    refs = [str(it.get("head_ref")) for it in items if isinstance(it, dict) and it.get("head_ref")]
    prepared = await prepare_reconstruct_abstention(
        db,
        agent_id=agent_id,
        channel=channel,
        project_id=project_id,
        source_id=source_id,
        query=query,
        candidate_refs=refs,
        query_vec=query_vec,
    )
    return evaluate_prepared_abstention(prepared, items=items, degraded=degraded)
