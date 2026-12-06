"""协作审听：稿件版本 DAG、三方合稿与审听意见传播（纯函数，无 IO、无数据库）。

术语：
* 稿件版本（script version）：一份剪辑编排，由若干片段组成；版本不可变，
  「另存」产生单父新版本，「合稿」产生双父新版本，整体构成 DAG。
* 片段编号 seg_id：在整份稿的修订历史中全局唯一、不重复分配；片段可被
  增、删、改，删除只意味着它不再出现在新版本里，编号永不复用。
* 编排指纹 arrangement fingerprint：某样本位置上全部覆盖片段的
  「片段编号、馆藏编号、源样本位置」组合（含叠音）；静音处为空组合。
  挪位置、换来源、添一层叠音都会改变指纹，即使混音结果相同也算改动。

本模块只做坐标/结构层面的运算，不读取存储柜、不做混音。
"""

from __future__ import annotations

from .exhibition import MAX_PROGRAM_SAMPLES

SEGMENT_FIELDS = ("recording_id", "source_start", "source_end", "program_start")


class CollabError(ValueError):
    """协作流程的输入性错误（坐标不合法、区间越界等），映射 HTTP 400。"""


class MergeConflict(Exception):
    """合稿存在未解决冲突，携带完整冲突位置清单，映射 HTTP 409。"""

    def __init__(self, conflicts):
        super().__init__("合稿存在 %d 处未解决冲突" % len(conflicts))
        self.conflicts = conflicts


class BaseNotLcaError(ValueError):
    """指定底稿不是两版最近的共同底稿（或不是共同祖先），映射 HTTP 409。"""


# ---------------- 坐标校验 ----------------
def validate_segments(segments):
    """结构校验一份稿件的片段表；不合法抛 CollabError。

    只检查不依赖存储柜的结构条件：整数类型、区间左闭右开、非负起点、
    节目长度上限。源区间是否超出原录音样本数在发布/转正时随档案校验
    与 WAV 检查一并完成（那条路径本来就要读柜）。
    """
    if not isinstance(segments, list):
        raise CollabError("segments 必须是列表")
    seen_ids = set()
    for i, seg in enumerate(segments):
        if not isinstance(seg, dict):
            raise CollabError("第 %d 段不是对象" % i)
        seg_id = seg.get("seg_id")
        if seg_id is not None:
            if isinstance(seg_id, bool) or not isinstance(seg_id, int) or seg_id <= 0:
                raise CollabError("第 %d 段片段编号无效" % i)
            if seg_id in seen_ids:
                raise CollabError("片段编号 %d 在同一版内重复出现" % seg_id)
            seen_ids.add(seg_id)
        rid = seg.get("recording_id")
        if not rid or not isinstance(rid, str):
            raise CollabError("第 %d 段缺少馆藏编号 recording_id" % i)
        s0 = _int("source_start", seg.get("source_start"), i)
        s1 = _int("source_end", seg.get("source_end"), i)
        ps = _int("program_start", seg.get("program_start"), i)
        if s0 < 0 or s1 <= s0:
            raise CollabError(
                "第 %d 段源区间无效：须满足 0 <= source_start < source_end" % i
            )
        if ps < 0:
            raise CollabError("第 %d 段节目起点无效：program_start 须 >= 0" % i)
    length = program_length(segments)
    if length > MAX_PROGRAM_SAMPLES:
        raise CollabError("节目长度超出上限 %d 样本" % MAX_PROGRAM_SAMPLES)
    return length


def _int(name, value, index):
    if isinstance(value, bool) or not isinstance(value, int):
        raise CollabError("第 %d 段 %s 必须是整数" % (index, name))
    return value


def program_length(segments):
    """节目长度：到最后一段在节目中的结束位置为止；空稿为 0。"""
    end = 0
    for seg in segments:
        pe = seg["program_start"] + (seg["source_end"] - seg["source_start"])
        if pe > end:
            end = pe
    return end


# ---------------- 版本 DAG：祖先与最近共同底稿 ----------------
def ancestor_sets(parents):
    """parents: {version_id: [parent_id, ...]}，返回每版的祖先集合（含自身）。"""
    order = topological_order(parents)
    anc = {}
    for vid in order:
        acc = {vid}
        for p in parents.get(vid, ()):  # 父版必然已在拓扑序中出现
            acc |= anc[p]
        anc[vid] = acc
    return anc, order


def topological_order(parents):
    """对版本 DAG 做拓扑排序（父在前、子在后）。"""
    ids = set(parents)
    for ps in parents.values():
        ids.update(ps)
    indeg = {vid: 0 for vid in ids}
    children = {vid: [] for vid in ids}
    for vid, ps in parents.items():
        indeg[vid] = len(ps)
        for p in ps:
            children[p].append(vid)
    ready = sorted(v for v, d in indeg.items() if d == 0)
    order = []
    while ready:
        vid = ready.pop(0)
        order.append(vid)
        for child in children[vid]:
            indeg[child] -= 1
            if indeg[child] == 0:
                ready.append(child)
        ready.sort()
    if len(order) != len(ids):
        raise CollabError("版本来历存在环，无法拓扑排序")
    return order


def common_ancestors(anc, left, right):
    if left not in anc or right not in anc:
        raise CollabError("版本不存在于来历图中")
    return anc[left] & anc[right]


def latest_common_ancestors(anc, left, right):
    """最近共同底稿集合：共同祖先中没有另一个共同祖先是其后代者。

    DAG 里 LCA 可能不止一个（菱形合回前的交叉合稿）；调用方指定的底稿
    必须落在这个集合内，否则说明还存在比它更新的共同后代。
    """
    common = common_ancestors(anc, left, right)
    latest = set()
    for vid in common:
        if any(
            other != vid and other in common and vid in anc[other]
            for other in common
        ):
            continue
        latest.add(vid)
    return latest


def assert_base_is_lca(parents, base, left, right):
    """校验 base 是 left/right 的最近共同底稿；否则抛 BaseNotLcaError。"""
    anc, _ = ancestor_sets(parents)
    if left not in anc:
        raise CollabError("版本不存在: %s" % left)
    if right not in anc:
        raise CollabError("版本不存在: %s" % right)
    if base not in anc:
        raise CollabError("底稿版本不存在: %s" % base)
    common = anc[left] & anc[right]
    if base not in common:
        raise BaseNotLcaError(
            "版本 %s 不是 %s 与 %s 的共同祖先，不能作为合稿底稿"
            % (base, left, right)
        )
    newer = [
        v for v in common
        if v != base and base in anc[v]
    ]
    if newer:
        raise BaseNotLcaError(
            "底稿 %s 不是最近共同底稿：还存在更新的共同后代 %s"
            % (base, sorted(newer))
        )


# ---------------- 三方合稿 ----------------
def _index(segments):
    out = {}
    for seg in segments:
        out[seg["seg_id"]] = seg
    return out


def _same_fields(a, b):
    return all(a[f] == b[f] for f in SEGMENT_FIELDS)


def three_way_merge(base_segments, left_segments, right_segments, choices=None):
    """三方合稿。

    单边增删改直接纳入；同一旧片段两边的不同字段改动同时纳入；
    同字段不同新值、或一边删除另一边修改时产生冲突。choices 给出
    seg_id -> "left"/"right" 的选边后冲突才可消解；仍有未解决冲突时
    抛 MergeConflict，不产出任何结果片段。
    返回按 seg_id 排序的合稿片段列表。
    """
    choices = choices or {}
    base, left, right = _index(base_segments), _index(left_segments), _index(right_segments)
    conflicts = []
    merged = {}
    for seg_id in sorted(set(base) | set(left) | set(right)):
        b, l, r = base.get(seg_id), left.get(seg_id), right.get(seg_id)
        choice = choices.get(seg_id)
        if choice is not None and choice not in ("left", "right"):
            raise CollabError("片段 %s 的选边只能是 left 或 right" % seg_id)

        # 新增片段：编号全局唯一，只会出现在其中一边（另一边与底稿都没有）。
        if b is None:
            if l is not None and r is None:
                merged[seg_id] = dict(l)
            elif r is not None and l is None:
                merged[seg_id] = dict(r)
            else:
                raise CollabError("片段编号 %s 同时出现在两边，违反全局唯一" % seg_id)
            continue

        deleted_l, deleted_r = l is None, r is None
        if deleted_l and deleted_r:
            continue  # 两边都删
        if deleted_l or deleted_r:
            side_deleted = "left" if deleted_l else "right"
            side_kept = r if deleted_l else l
            if _same_fields(b, side_kept):
                continue  # 另一边没改，删除直接生效
            conflict = {
                "seg_id": seg_id,
                "type": "delete_vs_modify",
                "deleted_side": side_deleted,
                "base": {f: b[f] for f in SEGMENT_FIELDS},
                "modified_side": side_deleted == "left" and "right" or "left",
                "modified": {f: side_kept[f] for f in SEGMENT_FIELDS},
            }
            if choice == side_deleted:
                continue
            if choice:
                merged[seg_id] = dict(side_kept)
                continue
            conflicts.append(conflict)
            continue

        # 两边都保留：逐字段比对。
        changed_l = [f for f in SEGMENT_FIELDS if l[f] != b[f]]
        changed_r = [f for f in SEGMENT_FIELDS if r[f] != b[f]]
        if not changed_l and not changed_r:
            merged[seg_id] = dict(b)
            continue
        if not changed_l:
            merged[seg_id] = dict(r)
            continue
        if not changed_r:
            merged[seg_id] = dict(l)
            continue

        field_conflicts = []
        result_seg = dict(b)
        for f in SEGMENT_FIELDS:
            lv, rv, bv = l[f], r[f], b[f]
            l_changed, r_changed = f in changed_l, f in changed_r
            if l_changed and r_changed:
                if lv == rv:
                    result_seg[f] = lv  # 两边改成相同新值
                else:
                    field_conflicts.append({
                        "seg_id": seg_id, "type": "field", "field": f,
                        "base": bv, "left": lv, "right": rv,
                    })
            elif l_changed:
                result_seg[f] = lv
            elif r_changed:
                result_seg[f] = rv
        if not field_conflicts:
            merged[seg_id] = result_seg
            continue
        if choice == "left":
            merged[seg_id] = dict(l)
            continue
        if choice == "right":
            merged[seg_id] = dict(r)
            continue
        conflicts.extend(field_conflicts)

    if conflicts:
        raise MergeConflict(conflicts)
    return [merged[k] for k in sorted(merged)]


# ---------------- 审听意见传播 ----------------
def union_intervals(intervals):
    """区间并集，返回排序后的不相交区间。"""
    ivals = sorted((s, e) for s, e in intervals if s < e)
    out = []
    for s, e in ivals:
        if out and s <= out[-1][1]:
            if e > out[-1][1]:
                out[-1] = (out[-1][0], e)
        else:
            out.append((s, e))
    return out


def subtract_intervals(total_start, total_end, covered):
    """从 [total_start, total_end) 中减去 covered（已合并区间），返回空档列表。"""
    gaps = []
    cursor = total_start
    for s, e in union_intervals(covered):
        if s > cursor:
            gaps.append((cursor, min(s, total_end)))
        if e > cursor:
            cursor = e
        if cursor >= total_end:
            break
    if cursor < total_end:
        gaps.append((cursor, total_end))
    return [(s, e) for s, e in gaps if s < e]


def _segment_program_span(seg):
    return (seg["program_start"],
            seg["program_start"] + (seg["source_end"] - seg["source_start"]))


def _stable_pieces(parent_segments, child_segments):
    """子版相对父版编排保持不变的节目区间（按**子版轴**，左闭右开）。

    对每个同编号片段，比较其在父子两版中的身份（馆藏编号）与源样本位置
    映射：完全一致时，该片段在子版中的节目区间对来自父版的意见稳定
    （片段整体挪动位置时，意见跟随到新位置；源位置映射或馆藏变了则失效）。
    子版新增片段（含合稿从另一父稿并入的片段）所在区间不稳定；子版任一
    位置叠了额外片段（叠音）也不稳定——即使混音相同也算编排改动。
    没有任何片段覆盖的静音处天然稳定（不出现在任何片段区间内）。
    """
    parent = {s["seg_id"]: s for s in parent_segments}
    child = {s["seg_id"]: s for s in child_segments}
    stable, unstable = [], []
    for sid, c in child.items():
        c0, c1 = _segment_program_span(c)
        p = parent.get(sid)
        if p is None:
            unstable.append((c0, c1))  # 子版新增
            continue
        if (p["recording_id"] != c["recording_id"]
                or p["source_start"] != c["source_start"]
                or p["source_end"] != c["source_end"]):
            unstable.append((c0, c1))  # 换来源/换馆藏：源位置组合已变
            continue
        stable.append((c0, c1))        # 身份与源位置映射一致（允许挪节目位置）
    # 叠音：被子版两个及以上片段覆盖的位置一律不稳定（全部两两配对，
    # 复杂度只与片段数有关，与静音样本数无关）。
    spans = [_segment_program_span(c) for c in child_segments]
    for i in range(len(spans)):
        for j in range(i + 1, len(spans)):
            ox, oy = max(spans[i][0], spans[j][0]), min(spans[i][1], spans[j][1])
            if ox < oy:
                unstable.append((ox, oy))
    if not stable:
        return []
    stable_union = union_intervals(stable)
    unstable_union = union_intervals(unstable)
    out = []
    for s, e in stable_union:
        cursor = s
        for us, ue in unstable_union:
            if ue <= cursor:
                continue
            if us >= e:
                break
            if us > cursor:
                out.append((cursor, min(us, e)))
            cursor = max(cursor, ue)
            if cursor >= e:
                break
        if cursor < e:
            out.append((cursor, e))
    return [(s, e) for s, e in out if s < e]


def propagate_reviews(parents, segments_by_version, lengths, reviews):
    """审听意见沿版本 DAG 传播一遍，返回每个版本当前承载的意见片段。

    reviews: 仅含**有效（未撤回）**意见，[(review_id, signed_version, start, end)]。
    返回 cover: {version_id: [(start, end, review_id), ...]}（区间已合并）。

    有效性规则（题意）：意见从签署版到目标版存在一条来历路径，且沿途每版
    在该位置都保留相同的「片段编号、馆藏编号、源样本位置」组合。做法是按
    拓扑序逐版传播：意见在签署版按该版编排切块，之后每经过一版，只在子版
    相对父版**编排稳定**的区间上存活（见 _stable_pieces）；合稿节点把不同
    父稿传来的片段取并集——可从不同父稿继承不同区间，但平行稿（非祖先）
    的意见永远不会流入。复杂度只与片段边界数有关，与静音样本数、来历路径
    条数都无关（菱形/交叉合回不需要枚举路径）。
    """
    anc, order = ancestor_sets(parents)
    signed_at = {}
    for rid, vid, s, e in reviews:
        signed_at.setdefault(vid, []).append((rid, s, e))
    stable_cache = {}

    def stable_of(parent_vid, child_vid):
        key = (parent_vid, child_vid)
        if key not in stable_cache:
            stable_cache[key] = union_intervals(_stable_pieces(
                segments_by_version.get(parent_vid, []),
                segments_by_version.get(child_vid, []),
            ))
        return stable_cache[key]

    cover = {vid: [] for vid in order}
    for vid in order:
        pieces = []
        limit = lengths[vid]
        # 1) 本版签署的意见：允许给已有后代的旧稿补签，随后随拓扑流向后代。
        for review_id, s, e in signed_at.get(vid, []):
            s, e = max(s, 0), min(e, limit)
            if s < e:
                pieces.append((s, e, review_id))
        # 2) 从父版继承：只保留子版相对该父版编排稳定的部分。
        for p in parents.get(vid, ()):
            stable = stable_of(p, vid)
            for x, y, review_id in cover[p]:
                x, y = max(x, 0), min(y, limit)
                if x >= y:
                    continue
                for sx, sy in stable:
                    ix, iy = max(x, sx), min(y, sy)
                    if ix < iy:
                        pieces.append((ix, iy, review_id))
        merged = {}
        for x, y, review_id in pieces:
            merged.setdefault(review_id, []).append((x, y))
        cover[vid] = [
            (s, e, review_id)
            for review_id, ivals in merged.items()
            for s, e in union_intervals(ivals)
        ]
    return cover, order, anc


def review_status(parents, segments_by_version, lengths, active_reviews, target):
    """计算目标版的审听状态：有效意见编号及其有效区间、待审空档。

    active_reviews: 未撤回意见 [(review_id, signed_version, start, end), ...]。
    纯数据库坐标运算，不读柜、不混音。
    """
    cover, _order, anc = propagate_reviews(
        parents, segments_by_version, lengths, active_reviews
    )
    if target not in anc:
        raise CollabError("版本不存在: %s" % target)
    length = lengths[target]
    by_review = {}
    for s, e, review_id in cover[target]:
        by_review.setdefault(review_id, []).append((s, e))
    valid = []
    covered_all = []
    for review_id in sorted(by_review):
        ivals = union_intervals(by_review[review_id])
        valid.append({"review_id": review_id, "intervals": [[s, e] for s, e in ivals]})
        covered_all.extend(ivals)
    gaps = subtract_intervals(0, length, covered_all)
    return {
        "version_id": target,
        "program_samples": length,
        "valid_reviews": valid,
        "gaps": [[s, e] for s, e in gaps],
        "fully_covered": length > 0 and not gaps and bool(covered_all),
    }
