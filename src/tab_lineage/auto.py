"""起動中の Vivaldi のタブを, 裏で並べ直す (auto).

タスクスケジューラなどから定期的に呼ぶ. 1 回の呼び出しで次を確かめ, そろったときだけ arrange と apply をする.
  1. PC を idle 分以上操作していない (Windows だけ確かめる).
     操作中でも, 前の整理のあと新しく開いたタブが busy_tabs 枚以上あり, 前の整理から busy_interval 分たっていれば整理する.
     そのときは idle 分以内に見たタブに触らない
  2. Vivaldi がデバッグのポートを開いている
  3. 前の整理のあと, 開いているタブの URL が変わった. 手でタブを並べ替えただけなら整理し直さない
前の整理のあと手で別のワークスペースやスタックへ移したタブは, 開いている間は動かさず閉じない (moved_by_hand).
適用は quiet で行う. 各ウィンドウで選ばれているタブと固定したタブは動かさず, ワークスペースも切り替えない.
ただし最後に使ったウィンドウの外で STALE_HOURS 時間より前に見たきりのタブは, タブの一番多いウィンドウへ集める.
入力しかけのページは閉じも休止もしない (vivaldi.apply).
セッションファイルの代わりに, 起動中の Vivaldi から今のタブを読む (起動中はセッションファイルを読めない).
案と適用前の控えは <state>/runs/<日時>/ に残す. URL と題名がそのまま入るので公開しない.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import shutil
import sys
from collections import defaultdict
from typing import NamedTuple

from . import arrange, config, plan, session, snapshot, vivaldi

KEEP_RUNS = 14
LOG_MAX = 512 * 1024
STALE_HOURS = 3   # ほかのウィンドウで選ばれていても, これより前に見たきりのタブは集める


class Skip(Exception):
    """条件がそろわないので今回は何もしない."""


def default_state() -> pathlib.Path:
    if os.name == 'nt':
        base = pathlib.Path(os.environ.get('LOCALAPPDATA', pathlib.Path.home() / 'AppData/Local'))
    else:
        base = pathlib.Path(os.environ.get('XDG_STATE_HOME', pathlib.Path.home() / '.local/state'))
    return base / 'tab-lineage' / 'auto'


def idle_seconds() -> float | None:
    """最後にキーボードかマウスを触ってからの秒数. Windows 以外は None (確かめない)."""
    if os.name != 'nt':
        return None
    import ctypes

    class LastInput(ctypes.Structure):
        _fields_ = [('cbSize', ctypes.c_uint), ('dwTime', ctypes.c_uint)]

    li = LastInput(ctypes.sizeof(LastInput), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li)):
        return None
    # どちらも起動からのミリ秒で 49.7 日で一周する. 差を 32 ビットで取れば一周をまたいでも合う
    return ((ctypes.windll.kernel32.GetTickCount() - li.dwTime) & 0xFFFFFFFF) / 1000


def fingerprint(tabs: list[dict]) -> str:
    """固定していないタブの URL の集まり. 並べ替え・ワークスペースの移動・選ぶタブの変化では変わらない."""
    urls = sorted(t.get('url') or '' for t in tabs if not t.get('pinned'))
    return hashlib.sha256('\n'.join(urls).encode('utf-8')).hexdigest()


def _mark(url: str) -> str:
    return hashlib.sha256(url.encode('utf-8')).hexdigest()[:16]


def url_marks(tabs: list[dict]) -> list[str]:
    """固定していないタブの URL のハッシュ. 状態のファイルに URL そのものを残さない."""
    return sorted({_mark(t.get('url') or '') for t in tabs if not t.get('pinned')})


def new_tabs(tabs: list[dict], saved: dict) -> int:
    """前の整理のときに無かった URL の, 固定していないタブの枚数. 覚えていなければ全部数える."""
    seen = set(saved.get('urls') or ())
    return sum(1 for t in tabs if not t.get('pinned') and _mark(t.get('url') or '') not in seen)


def minutes_since(saved: dict) -> float | None:
    """前の整理からの分数. 整理したことが無ければ None."""
    try:
        return (dt.datetime.now() - dt.datetime.fromisoformat(saved['applied'])).total_seconds() / 60
    except (KeyError, TypeError, ValueError):
        return None


def _ext(t: dict) -> dict:
    try:
        ext = json.loads(t.get('vivExtData') or '{}')
    except (TypeError, ValueError):
        return {}
    return ext if isinstance(ext, dict) else {}


def to_tabs(tabs: list[dict]) -> list[session.Tab]:
    return [session.Tab(t['id'], t.get('url') or '', t.get('title') or '', window=t.get('window', 0),
                        index=t.get('index', -1), ext=_ext(t))
            for t in sorted(tabs, key=lambda t: (t.get('window', 0), t.get('index', -1)))]


def places(tabs: list[dict]) -> list[list]:
    """固定していないタブの [ID, URL のハッシュ, ワークスペース, スタック]. 次の回に, 手で置き直したかを見分ける."""
    return [[t['id'], _mark(t.get('url') or ''), _ext(t).get('workspaceId'), _ext(t).get('group') or '']
            for t in tabs if not t.get('pinned')]


def _ok(row, n: int) -> bool:
    """state.json の places / held の 1 行が使える形か. 手で壊れた state.json でも止まらないようにする."""
    return (isinstance(row, list) and len(row) == n and isinstance(row[0], int) and isinstance(row[1], str)
            and (n < 4 or isinstance(row[3], str)))


class Place(NamedTuple):
    id: int
    mark: str
    ws: object   # ワークスペースの ID. 属していなければ None
    stack: str   # スタックの ID. 入っていなければ ''


def moved_by_hand(tabs: list[dict], saved: dict) -> list[int]:
    """前の整理のあと利用者が手で別のワークスペースかスタックへ移したタブの ID.
    前の回にそう見たタブ (held) も, 開いている間は含め続ける.
    タブは ID で照らし, 記録に無い ID のタブ (新しく開いたタブ) は照らさない. 記録した ID のタブが 1 枚も無ければ,
    Vivaldi を起動し直して ID が振り直されたので URL のハッシュで照らす (ワークスペースとスタックの ID は変わらない)."""
    rows = [Place(*r) for r in saved.get('places') or () if _ok(r, 4)]
    held = [h for h in saved.get('held') or () if _ok(h, 2)]
    now = [(t['id'], _mark(t.get('url') or ''), _ext(t)) for t in tabs if not t.get('pinned')]
    restarted = not {tab_id for tab_id, _, _ in now} & ({r.id for r in rows} | {h[0] for h in held})

    def key(tab_id: int, mark: str):
        return mark if restarted else tab_id

    recorded = defaultdict(list)
    for r in rows:
        recorded[key(r.id, r.mark)].append(r)
    # 起動し直した後は held を URL で照らすので, 同じ URL の hold していないタブと見分けるため, held のタブを記録した場所も見る.
    # 場所の記録が無い held (適用後のタブを読めなかった回) は URL だけで照らす
    at = {r.id: (r.ws, r.stack) for r in rows}
    holding = defaultdict(list)   # 照らす鍵 -> held のタブを記録した場所. None はどこでもよい
    for tab_id, mark in held:
        holding[key(tab_id, mark)].append(at.get(tab_id) if restarted else None)
    where = defaultdict(list)   # 照らす鍵 -> 今の (ワークスペース, スタック)
    for tab_id, mark, ext in now:
        where[key(tab_id, mark)].append((ext.get('workspaceId'), ext.get('group') or ''))
    stacks_now = {stack for places_ in where.values() for _, stack in places_ if stack}

    def taken_apart(stack: str) -> bool:
        """記録したスタックを利用者が崩したか. スタックが残っていれば, そこから抜き出した.
        残っていなければ, 記録した 2 枚以上が同じワークスペースにスタックなしでいれば, スタックを解いた.
        閉じたり別のワークスペースへ移したりして 1 枚になったスタックは Vivaldi が解くので, 残った 1 枚は動かしていない.
        同じワークスペースの中で 1 枚を残して抜き出したときも, 解いたときと見分けが付かないので残りの 1 枚まで含む
        (今の場所のまま動かさない側に倒れる)."""
        if stack in stacks_now:
            return True
        loose = [r for r in rows if r.stack == stack and (r.ws, '') in where.get(key(r.id, r.mark), ())]
        return len(loose) >= 2

    def differs(r: Place, ws, stack: str) -> bool:
        if r.ws != ws:
            return True
        if stack:
            return stack != r.stack
        return bool(r.stack) and taken_apart(r.stack)

    out = []
    for tab_id, mark, ext in now:
        k = key(tab_id, mark)
        ws, stack = ext.get('workspaceId'), ext.get('group') or ''
        held_here = any(p is None or p == (ws, stack) for p in holding.get(k, ()))
        if held_here or (recorded.get(k) and all(differs(r, ws, stack) for r in recorded[k])):
            out.append(tab_id)
    return out


def without(arr: dict, urls: set[str]) -> dict:
    """案から urls を外す. 空になった項目・ワークスペース・ブックマークのフォルダも外す.
    order はそのまま残す (案に無いワークスペースの並びにも使う)."""
    def links(xs):
        return [x for x in xs if x[1] not in urls]

    def folder(node: dict, root: bool) -> dict | None:
        kids = [k for k in (folder(c, False) for c in node.get('children') or ()) if k]
        out = {**node, 'children': kids, 'links': links(node.get('links') or ())}
        return out if root or out['children'] or out['links'] else None

    spaces = []
    for w in arr['workspaces']:
        items = [{**it, 'tabs': links(it['tabs'])} for it in w['items']]
        items = [it for it in items if it['tabs']]
        if items:
            spaces.append({**w, 'items': items})
    out = {**arr, 'workspaces': spaces, 'close': [c for c in arr.get('close') or () if c['url'] not in urls]}
    if arr.get('bookmarks') is not None:
        out['bookmarks'] = folder(arr['bookmarks'], True)
    return out


def load_state(state: pathlib.Path) -> dict:
    try:
        return json.loads((state / 'state.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def save_state(state: pathlib.Path, data: dict) -> None:
    tmp = state / 'state.json.tmp'
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    tmp.replace(state / 'state.json')


def prune(state: pathlib.Path, keep: int = KEEP_RUNS) -> None:
    if not (state / 'runs').is_dir():
        return
    runs = sorted(p for p in (state / 'runs').iterdir() if p.is_dir())
    for old in runs[:-keep] if keep else runs:
        shutil.rmtree(old, ignore_errors=True)


def make_plan(history: pathlib.Path, tabs: list[dict], config_path: str | None, labels_path: str | None,
              state: pathlib.Path | None = None) -> tuple[dict, str]:
    """(案, AI の判定のログの行) を返す. state が無ければ AI に判定させない."""
    from .cli import analyze, judged
    r = analyze([str(history)], config_path)
    acfg = arrange.ArrangeConfig.from_config(r.cfg)
    placed = plan.classify(to_tabs(tabs), r.graph, r.timeline, r.lcfg, r.ecfg, r.privacy, r.last_visit,
                           labels=config.load_labels(labels_path),
                           anchored=plan.anchor_labels(r.visits, acfg.anchors, r.privacy), visits=r.visits,
                           local=True)
    verdicts, line = judged(r, placed, acfg, config_path, state)
    return arrange.validate(arrange.build(placed, acfg, verdicts)), line


def check(state: pathlib.Path, port: int, idle_min: float, force: bool,
          busy_tabs: int = 0, busy_interval: float = 60) -> tuple[list[dict], str, bool]:
    """整理してよければ, 今のタブ・その fingerprint・操作中に整理するか を返す. だめなら Skip.
    busy_tabs が 0 なら操作中には整理しない."""
    busy = ''
    if not force:
        idle = idle_seconds()
        if idle is None and os.name == 'nt':   # 取れないときは操作されているものとして扱う
            raise Skip('無操作の時間を取れない')
        if idle is not None and idle < idle_min * 60:
            busy = f'操作されている (無操作 {int(idle // 60)} 分)'
            if busy_tabs <= 0:
                raise Skip(busy)
    try:
        tabs = vivaldi.tabs(port)
    except SystemExit as e:   # ポートが開いていない・Vivaldi ではない
        raise Skip(str(e))
    fp = fingerprint(tabs)
    saved = load_state(state)
    if busy:
        n, since = new_tabs(tabs, saved), minutes_since(saved)
        if n < busy_tabs:
            raise Skip(f'{busy}. 新しいタブ {n} 枚 ({busy_tabs} 枚から整理する)')
        if since is not None and since < busy_interval:
            raise Skip(f'{busy}. 新しいタブ {n} 枚, 前の整理から {int(since)} 分 ({busy_interval:g} 分あける)')
    if not force and saved.get('fingerprint') == fp:
        raise Skip('前の整理のあとタブが変わっていない')
    return tabs, fp, bool(busy)


def run(state: pathlib.Path, port: int, profile: pathlib.Path, config_path: str | None = None,
        labels_path: str | None = None, idle_min: float = 30, close: bool = False, refile: bool = False,
        force: bool = False, dry_run: bool = False, busy_tabs: int = 0, busy_interval: float = 60) -> list[str]:
    """1 回分. 報告の行を返す. 条件がそろわなければ Skip."""
    from .cli import apply_report
    tabs, fp, busy = check(state, port, idle_min, force, busy_tabs, busy_interval)
    hold = moved_by_hand(tabs, load_state(state))
    run_dir = state / 'runs' / f'{dt.datetime.now():%Y%m%d-%H%M%S}'
    try:
        run_dir.mkdir(parents=True)
    except FileExistsError:   # 同じ秒に別の回が走った. 前の回の控えを上書きしない
        raise Skip(f'{run_dir.name} が既にある')
    history = snapshot.copy_history(profile, run_dir)
    try:
        arr, judge_line = make_plan(history, tabs, config_path, labels_path, state)
    finally:
        history.unlink(missing_ok=True)   # 大きい. 案と控えがあれば足りる
    # その URL のタブが全部手で置き直したものなら, 案に載せない (開き直さず, ブックマークにも入れない).
    # 同じ URL のほかのタブは案のとおりに置く
    held_urls = {t.get('url') or '' for t in tabs if t['id'] in hold}
    held_urls -= {t.get('url') or '' for t in tabs if not t.get('pinned') and t['id'] not in hold}
    if held_urls:
        arr = without(arr, held_urls)
    (run_dir / 'plan.json').write_text(json.dumps(arr, ensure_ascii=False, indent=1), encoding='utf-8')
    (run_dir / 'before.json').write_text(json.dumps(tabs, ensure_ascii=False, indent=1), encoding='utf-8')
    lines = ([f'操作中なので, {idle_min:g} 分以内に見たタブには触らない'] if busy else []) + ([judge_line] if judge_line else [])
    if hold:
        lines.append(f'手で置き直したタブ {len(hold)} 枚は動かさない')
    lines.append(arrange.outline(arr))
    if dry_run:
        return lines
    res = vivaldi.apply(arr, port=port, close=close, quiet=True, recent_ms=int(idle_min * 60_000) if busy else 0,
                        stale_ms=STALE_HOURS * 3_600_000, hold=hold)
    lines += apply_report(res, close)
    if res['failed'] and not (res['adopted'] or res['already'] or res['made']):
        # 1 枚も置けなかった. 済んだことにせず, 次の回にやり直す
        raise RuntimeError(f'案のタブを 1 枚も置けなかった ({len(res["failed"])} 件失敗)')
    if refile:
        from .cli import move_bookmarks, refile_plan
        acfg = arrange.ArrangeConfig.from_config(config.load(config_path))
        moves, refile_line = refile_plan(vivaldi.reading_links(port, acfg.reading_root), config_path, state)
        lines += [refile_line] if refile_line else []
        if moves:
            try:   # 控えを取れない・移せないときも, タブを並べた回は済んだことにする
                res = move_bookmarks(port, acfg.reading_root, moves, profile, state)
                lines.append(f'あとで読むを振り分けた {res["moved"]} 件, 題名を直した {res.get("renamed", 0)} 件, '
                             f'消した {len(res.get("removed") or [])} 件')
            except (Exception, SystemExit) as e:
                lines.append(f'あとで読むを振り分けなかった: {type(e).__name__}: {e}')
    # 適用で変わった後のタブを覚える. 次の回はここから URL が変わったときだけ整理する
    try:
        after = vivaldi.tabs(port)
    except (Exception, SystemExit) as e:   # 読めなければ前の値で覚える. 次の回にもう一度整理するだけで済む
        lines.append(f'適用の後のタブを読めなかった: {e}')
        after = None
    # 置いた後の場所も覚える. 次の回にこれと違えば, 利用者が手で置き直したタブとして動かさない.
    # 読めなければ場所は覚えない. 適用の前の場所を覚えると, 次の回に auto が移したタブを手で移したと見てしまう
    # (手で置き直したタブは適用で動かないので, それだけは適用の前のタブから覚える)
    held_ids, last = set(hold), tabs if after is None else after
    save_state(state, {'fingerprint': fingerprint(last), 'urls': url_marks(last),
                       'places': [] if after is None else places(after),
                       'held': [[t['id'], _mark(t.get('url') or '')] for t in last if t['id'] in held_ids],
                       'applied': dt.datetime.now().isoformat(timespec='seconds'), 'run': run_dir.name})
    return lines


def log(state: pathlib.Path, msg: str) -> None:
    line = f'{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}'
    if sys.stdout is not None:
        print(line, flush=True)
    path = state / 'auto.log'
    if path.exists() and path.stat().st_size > LOG_MAX:   # 15 分おきの skip で伸び続けないよう 1 世代だけ残す
        path.replace(path.with_name('auto.log.1'))
    with path.open('a', encoding='utf-8') as f:
        f.write(line + '\n')
