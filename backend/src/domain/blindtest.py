"""冻结校正模型的盲测编排：并号身份、名单锁定、替补与发布口径。

业务规则（见 BUSINESS.md「冻结模型盲测」）：

- 复测读数开看前先锁定盲测名单和替补顺序，锁定后名单不再随新并号变动。
- 返修轮会轮换编号；并号记录把同一只物理轮先后使用的编号并为一个轮组，
  并号可迟到，按确认时刻追加，支持传递并号。
- 盲测中认出训练轮即整组剔除；同一物理轮的多个编号只保留先入选的编号，
  缺额按候选原顺序由替补补齐，替补同样避开训练轮和已入选轮。
- 只有目标名额补足后才发布新结果；被并号或剔除影响的旧分数保留可查并标明失效。
- 并号与发布并发时，一律按发布时刻已经确认的轮组身份计分，发布之后才确认的
  并号不能改写该次发布，只能让受影响发布在后续发布中失效。
"""

from dataclasses import dataclass, field

CODE_CHARS = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-')


def _check_code(value: str, label: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 64 or not value[0].isalnum() \
            or any(char not in CODE_CHARS for char in value):
        raise ValueError(f'{label}须以英文字母或数字开头，仅含点、下划线和连字符，长度为 1 至 64。')
    return value


@dataclass
class WheelRegistry:
    """轮组编号台账：维护编号到物理轮组的并查集与各轮组的训练暴露状态。"""

    parent: dict[str, str] = field(default_factory=dict)
    train_wheels: set[str] = field(default_factory=set)
    merges: list[dict] = field(default_factory=list)

    def _find(self, code: str) -> str:
        root = code
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[code] != root:
            self.parent[code], code = root, self.parent[code]
        return root

    def register(self, code: str, *, trained: bool = False) -> str:
        """登记一个轮组编号，返回其物理轮组标识。已登记编号幂等返回。"""
        _check_code(code, '轮组编号')
        if code not in self.parent:
            self.parent[code] = code
        root = self._find(code)
        if trained:
            self.train_wheels.add(root)
        return root

    def merge(self, left: str, right: str, *, confirmed_at: int, note: str = '') -> str:
        """按确认时刻追加一条并号记录，把两个编号归入同一物理轮组，返回轮组标识。"""
        _check_code(left, '并号编号')
        _check_code(right, '并号编号')
        if not isinstance(confirmed_at, int) or isinstance(confirmed_at, bool) or confirmed_at < 0:
            raise ValueError('并号确认时刻须为非负整数。')
        if self.merges and confirmed_at < self.merges[-1]['confirmed_at']:
            raise ValueError('并号记录按确认时刻追加，不能早于已确认的并号。')
        self.register(left)
        self.register(right)
        root_left, root_right = self._find(left), self._find(right)
        # 以较早出现的编号作为稳定轮组标识，保证迟到并号下身份可追溯。
        root = min(root_left, root_right)
        if root_left != root_right:
            self.parent[root_left] = root
            self.parent[root_right] = root
            if root_left in self.train_wheels or root_right in self.train_wheels:
                self.train_wheels.discard(root_left)
                self.train_wheels.discard(root_right)
                self.train_wheels.add(root)
        record = {'merge_id': f'M{len(self.merges) + 1:03d}', 'left': left, 'right': right,
                  'wheel_id': root, 'confirmed_at': confirmed_at,
                  'already_connected': root_left == root_right, 'note': note}
        self.merges.append(record)
        return root

    def wheel_id(self, code: str) -> str:
        if code not in self.parent:
            raise ValueError(f'轮组编号 {code} 尚未登记。')
        return self._find(code)

    def is_train_wheel(self, code: str) -> bool:
        return self._find(code) in self.train_wheels

    def aliases(self, code: str) -> list[str]:
        root = self._find(code)
        return sorted(alias for alias in self.parent if self._find(alias) == root)

    def snapshot(self, *, confirmed_before: int | None = None) -> 'WheelRegistry':
        """取某一时刻（含该时刻）已确认并号构成的身份快照，用于发布时冻结计分口径。"""
        frozen = WheelRegistry()
        for code in self.parent:
            frozen.register(code)
        for record in self.merges:
            if confirmed_before is None or record['confirmed_at'] <= confirmed_before:
                frozen.merge(record['left'], record['right'], confirmed_at=record['confirmed_at'],
                             note=record['note'])
        # 训练状态按当前根在快照内的连通关系重新归并，保证未确认并号不传播训练身份。
        frozen.train_wheels = {frozen._find(root) for root in self.train_wheels if root in frozen.parent}
        return frozen


def lock_roster(registry: WheelRegistry, candidate_codes: list[str], target_size: int) -> dict:
    """在看复测读数前锁定盲测名单与替补顺序。

    候选按给定顺序排队；训练轮直接剔除；同一物理轮只保留最先出现的编号；
    其余编号依次入选，满额后进入替补，替补同样排除训练轮与已入选轮。
    名单与替补在锁定时刻定型，后续并号不改变本次锁定结果。
    """
    if not isinstance(target_size, int) or isinstance(target_size, bool) or target_size <= 0:
        raise ValueError('盲测目标名额须为正整数。')
    if not candidate_codes:
        raise ValueError('盲测候选名单不能为空。')
    selected: list[dict] = []
    substitutes: list[dict] = []
    excluded: list[dict] = []
    seen_wheels: set[str] = set()
    for order, code in enumerate(candidate_codes, start=1):
        _check_code(code, '候选轮组编号')
        wheel_id = registry.wheel_id(code)
        entry = {'position': order, 'code': code, 'wheel_id': wheel_id,
                 'aliases': registry.aliases(code), 'is_train_wheel': registry.is_train_wheel(code)}
        if entry['is_train_wheel']:
            excluded.append({**entry, 'reason': '训练轮，禁止进入盲测'})
            continue
        if wheel_id in seen_wheels:
            excluded.append({**entry, 'reason': '同一物理轮的重复编号，保留先入选编号'})
            continue
        seen_wheels.add(wheel_id)
        if len(selected) < target_size:
            selected.append({**entry, 'roster_position': len(selected) + 1})
        else:
            substitutes.append({**entry, 'substitute_position': len(substitutes) + 1})
    return {
        'target_size': target_size,
        'selected': selected,
        'substitutes': substitutes,
        'excluded': excluded,
        'is_complete': len(selected) == target_size,
        'shortfall': max(0, target_size - len(selected)),
    }


def _promote_substitutes(registry: WheelRegistry, selected: list[dict], substitutes: list[dict],
                         target_size: int, removed_wheels: set[str]) -> tuple[list[dict], list[dict]]:
    """按锁定的替补顺序补位，满额即停；跳过训练轮、已入选轮和本轮被剔除的物理轮。"""
    remaining = []
    for candidate in substitutes:
        wheel_id = registry.wheel_id(candidate['code'])
        blocked = (registry.is_train_wheel(candidate['code']) or wheel_id in removed_wheels
                   or any(registry.wheel_id(item['code']) == wheel_id for item in selected))
        if blocked or len(selected) >= target_size:
            remaining.append(candidate)
            continue
        selected.append({**candidate, 'roster_position': len(selected) + 1,
                         'aliases': registry.aliases(candidate['code']),
                         'is_train_wheel': registry.is_train_wheel(candidate['code']),
                         'promoted_from_substitute': candidate['substitute_position']})
    return selected, remaining


def _collapse_substitutes(registry: WheelRegistry, substitutes: list[dict],
                          selected_wheels: set[str]) -> list[dict]:
    """并号到达后重排替补：训练轮和已入选物理轮剔除，同轮多号只留最先出现者。"""
    collapsed = []
    seen_wheels = set(selected_wheels)
    removed = []
    for candidate in substitutes:
        wheel_id = registry.wheel_id(candidate['code'])
        entry = {**candidate, 'wheel_id': wheel_id, 'aliases': registry.aliases(candidate['code']),
                 'is_train_wheel': registry.is_train_wheel(candidate['code'])}
        if entry['is_train_wheel']:
            removed.append({**entry, 'reason': '并号后确认该替补为训练轮，移出替补序列'})
        elif wheel_id in seen_wheels:
            removed.append({**entry, 'reason': '并号后与已入选或在先替补同属一只物理轮，保留在先编号'})
        else:
            seen_wheels.add(wheel_id)
            collapsed.append({**entry, 'substitute_position': len(collapsed) + 1})
    return collapsed, removed


def disqualify_training_wheels(registry: WheelRegistry, roster: dict) -> dict:
    """盲测中认出训练轮：整组剔除并按原替补顺序补位，返回更新后的锁定名单。"""
    selected, substitutes = list(roster['selected']), list(roster['substitutes'])
    removed = []
    kept = []
    removed_wheels = set()
    for entry in selected:
        if registry.is_train_wheel(entry['code']):
            removed.append({**entry, 'reason': '盲测中认出训练轮，整组剔除'})
            removed_wheels.add(registry.wheel_id(entry['code']))
        else:
            kept.append(entry)
    selected, substitutes = _promote_substitutes(registry, kept, substitutes,
                                                 roster['target_size'], removed_wheels)
    for index, entry in enumerate(selected, start=1):
        entry['roster_position'] = index
    return {**roster, 'selected': selected, 'substitutes': substitutes,
            'excluded': [*roster['excluded'], *removed],
            'is_complete': len(selected) == roster['target_size'],
            'shortfall': max(0, roster['target_size'] - len(selected)),
            'disqualified': removed}


def reconcile_merged_wheels(registry: WheelRegistry, roster: dict) -> dict:
    """迟到并号到达后重算身份：同轮多号只留先入选者，腾出的缺额按替补顺序补齐。"""
    selected, substitutes = list(roster['selected']), list(roster['substitutes'])
    kept, removed = [], []
    seen_wheels: set[str] = set()
    removed_wheels = set()
    for entry in selected:
        wheel_id = registry.wheel_id(entry['code'])
        if registry.is_train_wheel(entry['code']):
            removed.append({**entry, 'wheel_id': wheel_id, 'reason': '并号后确认该轮为训练轮，整组剔除'})
            removed_wheels.add(wheel_id)
        elif wheel_id in seen_wheels:
            removed.append({**entry, 'wheel_id': wheel_id, 'reason': '并号后与先入选编号同属一只物理轮，保留先入选编号'})
            removed_wheels.add(wheel_id)
        else:
            seen_wheels.add(wheel_id)
            kept.append({**entry, 'wheel_id': wheel_id, 'aliases': registry.aliases(entry['code'])})
    substitutes, sub_removed = _collapse_substitutes(registry, substitutes, seen_wheels)
    selected, substitutes = _promote_substitutes(registry, kept, substitutes,
                                                 roster['target_size'], removed_wheels)
    for index, entry in enumerate(selected, start=1):
        entry['roster_position'] = index
    return {**roster, 'selected': selected, 'substitutes': substitutes,
            'excluded': [*roster['excluded'], *removed, *sub_removed],
            'is_complete': len(selected) == roster['target_size'],
            'shortfall': max(0, roster['target_size'] - len(selected)),
            'merged_out': removed}


def publish_blind_result(registry: WheelRegistry, roster: dict, readings: dict[str, float], *,
                         published_at: int, previous: list[dict] | None = None) -> dict:
    """按发布时已确认的轮组身份计分并发布；名额未补足则拒绝发布。

    发布瞬间对台账做身份快照，晚于 ``published_at`` 确认的并号不影响本次分数。
    历史发布中，凡轮组身份在新快照下发生并号或被认定为训练轮的，一律保留记录并
    标明失效（``superseded``），其分数仍可查询。
    """
    if not roster['is_complete']:
        raise ValueError(f"盲测名单尚缺 {roster['shortfall']} 个名额，补足后才能发布新结果。")
    snapshot = registry.snapshot(confirmed_before=published_at)
    scored = []
    for entry in roster['selected']:
        code = entry['code']
        if code not in readings:
            raise ValueError(f'入选编号 {code} 缺少复测读数，不能发布。')
        value = readings[code]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError(f'编号 {code} 的复测读数须为数值。')
        wheel_id = snapshot.wheel_id(code)
        scored.append({'roster_position': entry['roster_position'], 'code': code, 'wheel_id': wheel_id,
                       'aliases': snapshot.aliases(code), 'is_train_wheel': snapshot.is_train_wheel(code),
                       'score_mm': round(float(value), 6)})
    publications = list(previous or [])
    for publication in publications:
        if publication['status'] != 'active':
            continue
        stale = any(
            snapshot.wheel_id(item['code']) != item['wheel_id']
            or snapshot.is_train_wheel(item['code']) != item['is_train_wheel']
            for item in publication['scores'] if item['code'] in snapshot.parent)
        if stale:
            publication['status'] = 'superseded'
            publication['superseded_at'] = published_at
            publication['superseded_reason'] = '发布时已确认的并号或训练轮身份改变了计分轮组'
    new_publication = {
        'publication_id': f'P{len(publications) + 1:03d}', 'published_at': published_at,
        'status': 'active', 'merge_cutoff_at': published_at,
        'confirmed_merges': [record['merge_id'] for record in snapshot.merges],
        'scores': scored,
    }
    publications.append(new_publication)
    return {'publication': new_publication, 'publications': publications,
            'active_publication_id': new_publication['publication_id']}
