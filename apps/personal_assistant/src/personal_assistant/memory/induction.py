"""把独立反馈组归纳为可撤回候选；复用贡献去重，不从图关联、助手摘要或重复浏览增加支持数。"""

from personal_assistant.contracts import digest, encode

STRATEGY_VERSION = 1


def consolidate(connection, dimension: str, now: str):
    """同事务保存证据组、反例和时间跨度；只有独立选择的评价变化才增加归纳修订。"""
    evidence = [dict(row) for row in connection.execute("""SELECT f.choice_id,f.source_event_id,f.revision,
        CASE WHEN e.state='excluded' THEN 0 ELSE f.value END AS value,f.created_at,f.updated_at
        FROM feedback_contributions f JOIN events e ON e.id=f.source_event_id
        WHERE f.account='owner' AND f.dimension=? ORDER BY f.choice_id""", (dimension,))]
    fingerprint = digest([[item["choice_id"], item["value"]] for item in evidence])
    previous = connection.execute("SELECT revision,evidence_hash,strategy_version FROM preference_inductions WHERE dimension=?", (dimension,)).fetchone()
    changed = previous is None or (previous["evidence_hash"], previous["strategy_version"]) != (fingerprint, STRATEGY_VERSION)
    revision = (previous["revision"] if previous else 0) + int(changed)
    active = [item for item in evidence if item["value"]]
    # 同一个 choice 的重复评价不能拉长独立样本时间跨度；最新评价时间只留在证据组里。
    first = min((item["created_at"] for item in active), default=None)
    last = max((item["created_at"] for item in active), default=None)
    connection.execute("""INSERT INTO preference_inductions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'candidate')
        ON CONFLICT(dimension) DO UPDATE SET revision=excluded.revision,strategy_version=excluded.strategy_version,
        evidence_hash=excluded.evidence_hash,evidence_json=excluded.evidence_json,omitted_groups=excluded.omitted_groups,
        positive=excluded.positive,negative=excluded.negative,withdrawn=excluded.withdrawn,first_at=excluded.first_at,
        last_at=excluded.last_at,updated_at=CASE WHEN preference_inductions.revision!=excluded.revision
        THEN excluded.updated_at ELSE preference_inductions.updated_at END""",
        (dimension, revision, STRATEGY_VERSION, fingerprint, encode(evidence[:128]), max(0, len(evidence) - 128),
         sum(item["value"] == 1 for item in evidence), sum(item["value"] == -1 for item in evidence),
         sum(item["value"] == 0 for item in evidence), first, last, now))


def refresh_after_forget(connection, now: str):
    """来源排除或依赖建议撤回后重算已存在的候选；只读、重开与图重建均不触发归纳。"""
    dimensions = [row[0] for row in connection.execute("SELECT dimension FROM preference_inductions")]
    for key in dimensions:
        consolidate(connection, key, now)
