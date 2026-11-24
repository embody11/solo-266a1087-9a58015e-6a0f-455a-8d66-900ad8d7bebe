"""逐字对齐核心算法。

对齐模型
--------
原文 S（长度 m）与识别稿 D（长度 n）之间的单调对齐路径，步骤为：

* 对角：S[i] 对应 D[j]（相同记 0 步，替换/错认记 1 步）；
* 竖直：删除 S[i]（漏识，记 1 步）；
* 水平：插入 D[j]（多识，记 1 步）。

三步各计一步，最少编辑距离即 Levenshtein 距离。一条对齐路径从
(0, 0) 走到 (m, n)，每个原文位置恰好被一个对角步或竖直步消费。

不变量与做法
------------
本模块**不枚举对齐方案**。先用前向/后向距离矩阵求出全局最少编辑
距离 d；一条边 (u -> v) 落在某个全稿最少编辑对齐上，当且仅当

    dist_start[u] + edge_cost + dist_end[v] == d

据此可在最优对齐构成的 DAG 上做可达性判断。已确认的位置是路径
上必须经过的边（对角步或某个竖直步），带约束的可达集合按行推进，
复杂度 O(m·n)，一次即可得到某位置的全部可行选项，或判定一个新
选择与别处确认能否共存。

索引约定：模块内部一律使用 0 基索引；HTTP / 数据库层负责 1 基转换。
"""

from __future__ import annotations

# 每稿最多 500 个 Unicode 码点（Python 的 len(str) 即码点数）。
MAX_CODEPOINTS = 500


class Alignment:
    """两份文本的对齐空间；构造时计算前向/后向距离矩阵。"""

    __slots__ = ("source", "draft", "m", "n", "forward", "backward", "distance")

    def __init__(self, source: str, draft: str):
        self.source = source
        self.draft = draft
        self.m = len(source)
        self.n = len(draft)
        self.forward = self._build_forward()
        self.backward = self._build_backward()
        self.distance = self.forward[self.m][self.n]

    # -- 距离矩阵 ---------------------------------------------------------

    def _build_forward(self) -> list[list[int]]:
        m, n = self.m, self.n
        source, draft = self.source, self.draft
        f = [[0] * (n + 1) for _ in range(m + 1)]
        for i in range(1, m + 1):
            f[i][0] = i
        for j in range(1, n + 1):
            f[0][j] = j
        for i in range(1, m + 1):
            si = source[i - 1]
            row, prev = f[i], f[i - 1]
            for j in range(1, n + 1):
                best = prev[j - 1] + (0 if si == draft[j - 1] else 1)
                delete = prev[j] + 1
                insert = row[j - 1] + 1
                if delete < best:
                    best = delete
                if insert < best:
                    best = insert
                row[j] = best
        return f

    def _build_backward(self) -> list[list[int]]:
        m, n = self.m, self.n
        source, draft = self.source, self.draft
        b = [[0] * (n + 1) for _ in range(m + 1)]
        for i in range(m - 1, -1, -1):
            b[i][n] = m - i
        for j in range(n - 1, -1, -1):
            b[m][j] = n - j
        for i in range(m - 1, -1, -1):
            si = source[i]
            row, nxt = b[i], b[i + 1]
            for j in range(n - 1, -1, -1):
                best = nxt[j + 1] + (0 if si == draft[j] else 1)
                delete = nxt[j] + 1
                insert = row[j + 1] + 1
                if delete < best:
                    best = delete
                if insert < best:
                    best = insert
                row[j] = best
        return b

    # -- 最优边判定 -------------------------------------------------------

    def _diagonal_ok(self, i: int, j: int) -> bool:
        """S[i] 与 D[j] 对角相连的边是否在某个最优对齐上。"""
        if not (0 <= i < self.m and 0 <= j < self.n):
            return False
        cost = 0 if self.source[i] == self.draft[j] else 1
        return (
            self.forward[i][j] + cost + self.backward[i + 1][j + 1]
            == self.distance
        )

    def _vertical_ok(self, i: int, j: int) -> bool:
        """删除 S[i]（从 (i, j) 竖直走到 (i+1, j)）是否在最优对齐上。"""
        if not (0 <= i < self.m and 0 <= j <= self.n):
            return False
        return (
            self.forward[i][j] + 1 + self.backward[i + 1][j] == self.distance
        )

    def _horizontal_ok(self, i: int, j: int) -> bool:
        """插入 D[j]（从 (i, j) 水平走到 (i, j+1)）是否在最优对齐上。"""
        if not (0 <= i <= self.m and 0 <= j < self.n):
            return False
        return (
            self.forward[i][j] + 1 + self.backward[i][j + 1] == self.distance
        )

    # -- 带约束的行可达集合 ----------------------------------------------

    def _close_right(self, row: int, columns: set[int]) -> set[int]:
        """在固定行内向右补全所有最优水平边可到达的列。"""
        result = set(columns)
        for j in range(self.n):
            if j in result and self._horizontal_ok(row, j):
                result.add(j + 1)
        return result

    def _close_left(self, row: int, columns: set[int]) -> set[int]:
        """反向：在固定行内向左补全所有最优水平边可到达的列。"""
        result = set(columns)
        for j in range(self.n - 1, -1, -1):
            if (j + 1) in result and self._horizontal_ok(row, j):
                result.add(j)
        return result

    def _forward_reachable(
        self,
        target_row: int,
        fixed_align: dict[int, int],
        fixed_missing: set[int],
    ) -> set[int]:
        """从 (0, 0) 出发、遵守第 0..target_row-1 行约束时，第 target_row
        行可到达的列集合（已含该行内的最优水平移动）。"""
        current = self._close_right(0, {0})
        for row in range(target_row):
            if row in fixed_align:
                j0 = fixed_align[row]
                nxt = (
                    {j0 + 1}
                    if j0 in current and self._diagonal_ok(row, j0)
                    else set()
                )
            elif row in fixed_missing:
                nxt = {j for j in current if self._vertical_ok(row, j)}
            else:
                nxt = set()
                for j in current:
                    if self._diagonal_ok(row, j):
                        nxt.add(j + 1)
                    if self._vertical_ok(row, j):
                        nxt.add(j)
            current = self._close_right(row + 1, nxt)
        return current

    def _backward_reachable(
        self,
        start_row: int,
        fixed_align: dict[int, int],
        fixed_missing: set[int],
    ) -> set[int]:
        """从 (m, n) 倒推、遵守第 start_row..m-1 行约束时，第 start_row
        行可到达的列集合（已含该行内的最优水平移动）。"""
        current = self._close_left(self.m, {self.n})
        for row in range(self.m, start_row, -1):
            transition_row = row - 1
            if transition_row in fixed_align:
                j0 = fixed_align[transition_row]
                prev = (
                    {j0}
                    if (j0 + 1) in current
                    and self._diagonal_ok(transition_row, j0)
                    else set()
                )
            elif transition_row in fixed_missing:
                prev = {
                    j
                    for j in current
                    if self._vertical_ok(transition_row, j)
                }
            else:
                prev = set()
                for j in current:
                    if j - 1 >= 0 and self._diagonal_ok(transition_row, j - 1):
                        prev.add(j - 1)
                    if self._vertical_ok(transition_row, j):
                        prev.add(j)
            current = self._close_left(transition_row, prev)
        return current

    # -- 对外查询 ---------------------------------------------------------

    def options(
        self,
        position: int,
        fixed_align: dict[int, int],
        fixed_missing: set[int],
    ) -> list[int | None]:
        """原文第 position 位（0 基）在保留别处确认时的全部选项。

        返回 0 基识别稿位置（升序），漏识以 None 表示并排在最后。
        调用方必须已把 position 自身的确认从约束中排除。
        """
        i = position
        prefix = self._forward_reachable(i, fixed_align, fixed_missing)
        suffix = self._backward_reachable(i + 1, fixed_align, fixed_missing)

        options: list[int | None] = [
            j
            for j in range(self.n)
            if j in prefix
            and (j + 1) in suffix
            and self._diagonal_ok(i, j)
        ]
        omitted = any(
            j in prefix and j in suffix and self._vertical_ok(i, j)
            for j in range(self.n + 1)
        )
        if omitted:
            options.append(None)
        return options

    def feasible(
        self,
        fixed_align: dict[int, int],
        fixed_missing: set[int],
    ) -> bool:
        """整组确认能否落在同一个全稿最少编辑对齐上。"""
        return self.n in self._forward_reachable(
            self.m, fixed_align, fixed_missing
        )


def edit_distance(source: str, draft: str) -> int:
    """两份文本的最少编辑距离（插入 / 删除 / 替换各计一步）。"""
    return Alignment(source, draft).distance
