import json
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any


@dataclass
class FuncStat:
    name: str
    module: str
    url: str
    cat: str
    durations: list[float] = field(default_factory=list)

    @property
    def total(self) -> float:
        return sum(self.durations)

    @property
    def count(self) -> int:
        return len(self.durations)

    @property
    def avg(self) -> float:
        return self.total / self.count if self.count else 0

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "module": self.module,
            "url": self.url,
            "cat": self.cat,
            "total_ms": round(self.total / 1000, 1),
            "count": self.count,
            "avg_ms": round(self.avg / 1000, 1),
        }


def _label(stat: FuncStat) -> str:
    return stat.url or stat.module or stat.cat


def _badge(stat: FuncStat) -> str:
    m = stat.module
    u = stat.url
    if m in ("react-native",) or m.startswith("react-native"):
        return "rn"
    if m == "Native":
        return "native"
    if m in ("react-navigation", "@react-navigation") or m.startswith("@react-navigation"):
        return "nav"
    if m and m not in ("root", "metro-runtime", "", "JavaScript"):
        return "lib"
    if u and u.endswith((".tsx", ".ts")) and "node_modules" not in u:
        return "app"
    return "rn"


RN_MODULES = {"react-native", "Native", "root", "metro-runtime"}


def _is_app(stat: FuncStat) -> bool:
    return (
        stat.module not in RN_MODULES
        and not stat.module.startswith("react-native")
        and stat.total > 50_000
    )


def _is_third_party(stat: FuncStat) -> bool:
    return (
        stat.module not in RN_MODULES | {"", "JavaScript"}
        and not stat.module.startswith("react-native")
        and stat.total > 20_000
    )


def analyze(raw: bytes) -> dict[str, Any]:
    events = json.loads(raw)

    # Group by thread
    tid_events: dict[int, list] = defaultdict(list)
    for e in events:
        tid_events[e["tid"]].append(e)

    main_tid = max(tid_events, key=lambda t: len(tid_events[t]))
    evs = sorted(tid_events[main_tid], key=lambda x: x["ts"])

    # Build begin/end pairs
    stack: list = []
    pairs: list[tuple] = []
    for e in evs:
        if e["ph"] == "B":
            stack.append(e)
        elif e["ph"] == "E" and stack:
            begin = stack.pop()
            pairs.append((begin, e["ts"] - begin["ts"]))

    b_events = [e for e in evs if e["ph"] == "B"]

    # Aggregate by function
    by_key: dict[tuple, FuncStat] = {}
    for b, d in pairs:
        name = b.get("name", "?")
        mod = b.get("args", {}).get("node_module", "") or ""
        url = (b.get("args", {}).get("url") or "").split("/")[-1]
        cat = b.get("cat", "")
        key = (name, mod, url, cat)
        if key not in by_key:
            by_key[key] = FuncStat(name=name, module=mod, url=url, cat=cat)
        by_key[key].durations.append(d)

    all_stats = sorted(by_key.values(), key=lambda s: -s.total)

    # Trace duration
    all_ts = [e["ts"] for e in events]
    trace_dur = (max(all_ts) - min(all_ts)) / 1_000_000

    # Gaps > 100ms
    b_ts = [e["ts"] for e in b_events]
    gaps = []
    for i in range(1, len(b_ts)):
        gap = b_ts[i] - b_ts[i - 1]
        if gap > 100_000:
            prev = b_events[i - 1]
            curr = b_events[i]
            gaps.append({
                "gap_ms": round(gap / 1000, 1),
                "after": prev.get("name", "?"),
                "next": curr.get("name", "?"),
                "next_file": (curr.get("args", {}).get("url") or "").split("/")[-1]
                             or curr.get("args", {}).get("node_module", ""),
                "classify": "NATIVE_IO" if prev.get("name", "") in
                            ("callFunctionReturnFlushedQueue", "flushedQueue", "FiberNode")
                            else "JS_BLOCKED",
            })
    gaps.sort(key=lambda g: -g["gap_ms"])

    # intervalLoop with hooks inside
    interval_hooks: set[str] = set()
    interval_loops = []
    for b, d in pairs:
        if b.get("name") == "intervalLoop":
            ts = b["ts"]
            inside = [e for e in b_events if ts <= e["ts"] <= ts + d]
            names = [e.get("name", "") for e in inside]
            hooks = [n for n in names if n.startswith("use")]
            interval_hooks.update(hooks)
            interval_loops.append({
                "dur_ms": round(d / 1000, 1),
                "has_hooks": len(hooks) > 0,
                "hooks": list(set(hooks)),
                "chain": " → ".join(n for n in names[:8] if n),
            })

    # Reconciler counters
    unmount_total = sum(s.total for s in all_stats if s.name == "commitPassiveUnmountOnFiber") / 1000
    unmount_calls = sum(s.count for s in all_stats if s.name == "commitPassiveUnmountOnFiber")
    commit_roots = sum(s.count for s in all_stats if s.name == "commitRoot")
    gc_ms = sum(s.total for s in all_stats if "GC" in s.name) / 1000

    # Top unmount trigger components
    unmount_triggers: dict[str, int] = defaultdict(int)
    for b, d in pairs:
        if b.get("name") == "commitPassiveUnmountOnFiber":
            ts = b["ts"]
            parents = [e.get("name", "") for e in b_events if e["ts"] < ts and ts - e["ts"] < 20_000]
            for p in parents[-10:]:
                if p and p[0].isupper() and p not in ("FiberNode", "Object") \
                        and not p.startswith(("commit", "recursive")):
                    unmount_triggers[p] += 1

    # Overmind flush detail
    overmind_flushes = []
    for b, d in pairs:
        name = b.get("name", "")
        url = (b.get("args", {}).get("url") or "").split("/")[-1]
        if name == "flushTree" and "Overmind" in url:
            ts = b["ts"]
            inside = [e for e in b_events if ts <= e["ts"] <= ts + d]
            hooks = sorted(set(e.get("name", "") for e in inside if e.get("name", "").startswith("use")))
            components = sorted(set(
                e.get("name", "") for e in inside
                if e.get("name", "") and e.get("name", "")[0].isupper()
                and e.get("name", "") not in ("FiberNode",)
                and not e.get("name", "").startswith("use")
            ))
            overmind_flushes.append({
                "dur_ms": round(d / 1000, 1),
                "hooks": hooks,
                "components": components[:8],
            })

    # Sections
    top20 = [s.to_dict() | {"badge": _badge(s), "label": _label(s)} for s in all_stats[:20]]
    app_code = [s.to_dict() | {"badge": _badge(s), "label": _label(s)} for s in all_stats if _is_app(s)][:20]
    third_party = [s.to_dict() | {"badge": _badge(s), "label": _label(s)} for s in all_stats if _is_third_party(s)][:15]

    slowest_avg = sorted(
        [s for s in all_stats if s.count >= 3],
        key=lambda s: -s.avg
    )
    slowest_avg_out = [s.to_dict() | {"badge": _badge(s), "label": _label(s)} for s in slowest_avg[:15]]

    freq = sorted(all_stats, key=lambda s: -s.count)
    freq_out = [s.to_dict() | {"badge": _badge(s), "label": _label(s)} for s in freq[:15]]

    # Biggest single offender
    biggest = all_stats[0] if all_stats else None

    # App code total
    app_total_ms = sum(s.total for s in all_stats if _is_app(s)) / 1000

    # Idle total
    idle_total_ms = sum(g["gap_ms"] for g in gaps)

    return {
        "meta": {
            "trace_dur_s": round(trace_dur, 1),
            "total_events": len(events),
            "total_pairs": len(pairs),
            "commit_roots": commit_roots,
            "gc_ms": round(gc_ms, 0),
        },
        "metrics": {
            "trace_dur_s": round(trace_dur, 1),
            "biggest_name": biggest.name if biggest else "",
            "biggest_ms": round(biggest.total / 1000, 0) if biggest else 0,
            "app_total_ms": round(app_total_ms, 0),
            "idle_total_ms": round(idle_total_ms, 0),
            "gap_count": len(gaps),
            "biggest_gap_ms": round(gaps[0]["gap_ms"], 0) if gaps else 0,
        },
        "reconciler": {
            "unmount_total_ms": round(unmount_total, 0),
            "unmount_calls": unmount_calls,
            "commit_roots": commit_roots,
        },
        "top20": top20,
        "app_code": app_code,
        "third_party": third_party,
        "slowest_avg": slowest_avg_out,
        "freq": freq_out,
        "gaps": gaps[:10],
        "interval_hooks": sorted(interval_hooks),
        "interval_loops": interval_loops,
        "overmind_flushes": overmind_flushes,
        "unmount_triggers": sorted(unmount_triggers.items(), key=lambda x: -x[1])[:12],
    }


def generate_insights(data: dict) -> list[dict]:
    insights = []
    metrics = data["metrics"]
    reconciler = data["reconciler"]
    gaps = data["gaps"]
    interval_loops = data["interval_loops"]
    interval_hooks = data["interval_hooks"]
    overmind_flushes = data["overmind_flushes"]
    unmount_triggers = data["unmount_triggers"]
    top20 = data["top20"]
    third_party = data["third_party"]
    app_code = data["app_code"]

    # — CRITICAL: hooks inside intervalLoop
    loops_with_hooks = [l for l in interval_loops if l["has_hooks"]]
    if loops_with_hooks:
        worst = max(loops_with_hooks, key=lambda l: l["dur_ms"])
        insights.append({
            "severity": "critical",
            "title": "React hook(s) running inside a timer callback",
            "body": (
                f"<code>intervalLoop</code> ran for <strong>{worst['dur_ms']}ms</strong> with hooks inside: "
                f"<code>{'</code>, <code>'.join(worst['hooks'])}</code>. "
                f"Hooks cannot be called from timer callbacks — this violates React's rules of hooks and drives "
                f"component re-renders on a timer schedule rather than from state changes. "
                f"Move the Overmind action to read from state directly instead of calling into hook-land."
            ),
            "pills": [f"intervalLoop: {worst['dur_ms']}ms", f"hooks: {', '.join(worst['hooks'])}"],
        })

    # — CRITICAL: Overmind flush triggering many hooks
    if overmind_flushes:
        worst_flush = max(overmind_flushes, key=lambda f: len(f["hooks"]))
        if len(worst_flush["hooks"]) >= 4:
            insights.append({
                "severity": "critical",
                "title": f"Single Overmind flush triggered {len(worst_flush['hooks'])} hooks simultaneously",
                "body": (
                    f"One <code>flushTree</code> call ({worst_flush['dur_ms']}ms) cascaded into "
                    f"<strong>{len(worst_flush['hooks'])} hooks</strong>: "
                    f"<code>{'</code>, <code>'.join(worst_flush['hooks'][:6])}</code>. "
                    f"Each hook is subscribed to a state slice that was touched by this mutation. "
                    f"Narrow each hook's state access to only the specific fields it renders."
                ),
                "pills": [f"flushTree: {worst_flush['dur_ms']}ms", f"{len(worst_flush['hooks'])} hooks fired"],
            })

    # — CRITICAL: massive unmount cost
    if reconciler["unmount_calls"] > 200:
        top_trigger = unmount_triggers[0][0] if unmount_triggers else "unknown"
        top_count = unmount_triggers[0][1] if unmount_triggers else 0
        insights.append({
            "severity": "critical",
            "title": f"commitPassiveUnmountOnFiber: {reconciler['unmount_calls']} calls ({reconciler['unmount_total_ms']}ms)",
            "body": (
                f"The reconciler tore down and re-registered effects <strong>{reconciler['unmount_calls']} times</strong> "
                f"totalling <strong>{reconciler['unmount_total_ms']}ms</strong>. "
                f"Top trigger: <code>{top_trigger}</code> ({top_count}× unmount contexts). "
                f"This is caused by <code>useEffect</code> deps arrays containing unstable object or function references "
                f"that recreate on every render. Fix with the <code>useRef</code> stable-handler pattern."
            ),
            "pills": [
                f"unmountOnFiber: {reconciler['unmount_calls']}×",
                f"{reconciler['unmount_total_ms']}ms total",
                f"top trigger: {top_trigger} ({top_count}×)" if top_trigger else "",
            ],
        })

    # — HIGH: JS thread blocked gaps
    js_blocked = [g for g in gaps if g["classify"] == "JS_BLOCKED"]
    if js_blocked:
        total_blocked = sum(g["gap_ms"] for g in js_blocked)
        worst_gap = js_blocked[0]
        insights.append({
            "severity": "warning",
            "title": f"JS thread blocked {len(js_blocked)}× totalling {total_blocked:.0f}ms",
            "body": (
                f"<strong>{len(js_blocked)} gaps</strong> where the JS thread stalled without native I/O. "
                f"Worst: <strong>{worst_gap['gap_ms']}ms</strong> after <code>{worst_gap['after']}</code>. "
                f"Common causes: synchronous Unleash <code>isEnabled()</code> calls, lazy module <code>require()</code>, "
                f"DataDog span serialization, or deep object cloning on the hot path."
            ),
            "pills": [f"{len(js_blocked)} JS-blocked gaps", f"worst: {worst_gap['gap_ms']}ms after {worst_gap['after']}"],
        })

    # — HIGH: deepClone in hot path
    deep_clone = next((s for s in app_code if "deepClone" in s["name"] or "cloneDeep" in s["name"]), None)
    if deep_clone:
        insights.append({
            "severity": "warning",
            "title": f"deepClone: {deep_clone['count']}× calls, {deep_clone['total_ms']}ms total ({deep_clone['avg_ms']}ms avg)",
            "body": (
                f"<code>{deep_clone['name']}</code> in <code>{deep_clone['url'] or deep_clone['module']}</code> "
                f"is running {deep_clone['count']}× at {deep_clone['avg_ms']}ms each. "
                f"Each call blocks the JS thread synchronously. "
                f"Replace with <code>structuredClone()</code> (3–5× faster), a shallow spread, or Immer's <code>produce()</code> for structural sharing."
            ),
            "pills": [f"{deep_clone['count']}× calls", f"{deep_clone['total_ms']}ms total", f"{deep_clone['avg_ms']}ms avg"],
        })

    # — HIGH: notifyManager unbatched
    notify = next((s for s in third_party if "notifyManager" in s["name"] or "notifyManager" in s["url"]), None)
    if notify and notify["count"] >= 4:
        insights.append({
            "severity": "warning",
            "title": f"TanStack Query notifyManager: {notify['count']} separate render cycles ({notify['total_ms']}ms)",
            "body": (
                f"<code>notifyManager</code> fired <strong>{notify['count']} times</strong> ({notify['total_ms']}ms, {notify['avg_ms']}ms avg), "
                f"each triggering a separate React commit. "
                f"Wire up React Native's batch function once at app startup: "
                f"<code>notifyManager.setBatchNotifyFunction(unstable_batchedUpdates)</code> — "
                f"this collapses all query updates in the same microtask into a single commit."
            ),
            "pills": [f"notifyManager: {notify['count']}×", f"{notify['total_ms']}ms total"],
        })

    # — HIGH: Unleash off() churn
    off_calls = next((s for s in third_party if s["name"] == "off" and "unleash" in s["module"].lower()), None)
    if not off_calls:
        off_calls = next((s for s in top20 if s["name"] == "off" and s["count"] > 3), None)
    if off_calls and off_calls["count"] > 3:
        insights.append({
            "severity": "warning",
            "title": f"Unleash off() called {off_calls['count']}× — subscription churn on every re-render",
            "body": (
                f"<code>off()</code> ran <strong>{off_calls['count']} times</strong> ({off_calls['total_ms']}ms, "
                f"{off_calls['avg_ms']}ms avg). Each call walks the full EventEmitter listener array. "
                f"This fires on every re-render because the cleanup <code>useEffect</code> has an unstable dep. "
                f"Fix: use a <code>useRef</code> stable handler with empty deps so <code>off()</code> only fires once on true unmount."
            ),
            "pills": [f"off(): {off_calls['count']}×", f"{off_calls['total_ms']}ms total"],
        })

    # — INFO: metroRequire lazy load
    metro_gap = next((g for g in gaps if g["after"] == "metroRequire"), None)
    if metro_gap:
        insights.append({
            "severity": "info",
            "title": f"metroRequire: {metro_gap['gap_ms']}ms lazy module load on navigation",
            "body": (
                f"A <code>metroRequire</code> gap of <strong>{metro_gap['gap_ms']}ms</strong> indicates a module is being "
                f"evaluated synchronously on the JS thread when this screen first opens. "
                f"Convert dynamic <code>require()</code> inside component bodies to static top-level imports, "
                f"or prefetch the import on <code>onPressIn</code> before navigation."
            ),
            "pills": [f"metroRequire gap: {metro_gap['gap_ms']}ms"],
        })

    # — INFO: GC pressure
    gc_ms = data["meta"]["gc_ms"]
    if gc_ms > 15:
        insights.append({
            "severity": "info",
            "title": f"GC Young Gen: {gc_ms:.0f}ms — short-lived object pressure",
            "body": (
                f"Garbage collection ran for <strong>{gc_ms:.0f}ms</strong> total, indicating short-lived heap allocations "
                f"that don't survive to old-gen. Typical causes: inline <code>style={'{{}}'}</code> objects, "
                f"inline callbacks in render, or large array allocations during data processing. "
                f"Stabilize object references with <code>useMemo</code> and <code>useCallback</code>."
            ),
            "pills": [f"GC: {gc_ms:.0f}ms total"],
        })

    # — INFO: commitRoot healthy
    commit_roots = data["meta"]["commit_roots"]
    insights.append({
        "severity": "info",
        "title": f"commitRoot ran {commit_roots}× — reconciler commit count is {'healthy' if commit_roots <= 6 else 'high'}",
        "body": (
            f"<code>commitRoot</code> executed <strong>{commit_roots} times</strong>. "
            + (
                f"The render count is low — the expensive reconciler cost is driven by <em>effect teardown cost per commit</em>, "
                f"not by too many commits. Fix the subscription churn issues above to reduce the cost per commit."
                if commit_roots <= 6
                else
                f"This is higher than expected. Each commit walks the full fiber tree running all effects. "
                f"Investigate what is triggering so many state updates and batch them."
            )
        ),
        "pills": [f"commitRoot: {commit_roots}×"],
    })

    return insights
