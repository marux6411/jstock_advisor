"""評価の予定の行(Issue #52。#48 の案 3 の (i))。

推奨 1 件について、評価の期間(営業日の期間・暦日の期間)ごとに 1 行を持つ。評価のバッチは、
推奨の表の全件ではなく、**未評価で期日の来た行だけ**を読む(INDEXED のとき)。

## key の設計

```
schedule_id   "{recommendation_id}#B{営業日の期間}" / "{recommendation_id}#C{暦日の期間}"(決定的)
pending       未評価の間だけ持つ属性(GSI の HASH。済みにしたら REMOVE する = sparse index)
due_key       "{due_date}#{recommended_at}#{schedule_id}"(GSI の RANGE。期日の順・古い順)
```

★ `due_date` は「書いた時に計算した期日」である。営業日の数え方(休業日の file)が後で変わると、
  評価の時の期日とずれうる。このため評価の側は、`due_date` を**候補を選ぶためだけ**に使い、
  評価してよいかの判定は今と同じ計算(`_due_business_horizons`)で改めて行う。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Final, Literal

from jstock_advisor.domain.entities.enums import RecommendationType

ScheduleAxis = Literal["business", "calendar"]

#: GSI の HASH の値(未評価の行だけが持つ)。#53 で並列に読むときに分ける余地を残す。
PENDING_PARTITION: Final = "P"

#: 数の行(済みにした組の累計)の key。GSI の属性を持たないので、期日の Query に現れない。
COMPLETED_COUNTER_ID: Final = "#COUNTER#completed"

_AXIS_CODE: Final[dict[str, str]] = {"business": "B", "calendar": "C"}


def build_schedule_id(recommendation_id: str, axis: ScheduleAxis, horizon: int) -> str:
    """決定的な予定の行の key。同じ (推奨, 軸, 期間) は常に同じ key になる。"""
    if horizon < 1:
        raise ValueError("horizon must be >= 1")
    return f"{recommendation_id}#{_AXIS_CODE[axis]}{horizon}"


@dataclass(frozen=True)
class EvaluationScheduleEntry:
    """未評価の (推奨, 期間) の 1 行。値は推奨の保存の時に決まり、変えない。"""

    recommendation_id: str
    axis: ScheduleAxis
    horizon: int
    due_date: dt.date
    recommended_at: dt.datetime
    recommendation_type: RecommendationType
    stock_code: str

    @property
    def schedule_id(self) -> str:
        return build_schedule_id(self.recommendation_id, self.axis, self.horizon)

    @property
    def due_key(self) -> str:
        return f"{self.due_date.isoformat()}#{self.recommended_at.isoformat()}#{self.schedule_id}"


def due_key_upper_bound(until: dt.date) -> str:
    """`due_date <= until` の行を全て含む、due_key の上限(`~` は ISO 日付の後の文字より大きい)。"""
    return f"{until.isoformat()}~"
