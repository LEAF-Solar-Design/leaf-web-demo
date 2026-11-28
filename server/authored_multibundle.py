"""Author minimum-total-distance cable bundle routes on a capacitated tray network."""
import re


def matches(description):
    prompt = description.casefold()
    return quota_review(prompt) or shared_trunks(prompt) or (bool(re.search(r"\bbundles?\b", prompt))
            and bool(re.search(r"\btrays?\b", prompt))
            and bool(re.search(r"\b(?:rout\w*|rerout\w*|allocat\w*)\b", prompt)))


def quota_review(prompt):
    return (bool(re.search(r"\b(?:routing|route|tray)\s+(?:quotas?|capacity)\b", prompt))
            and bool(re.search(r"\b(?:saved|shared)\s+(?:runs?|routes?|trays?)\b", prompt))
            and bool(re.search(r"\b(?:spare\s+inputs?|compatible\s+(?:equipment\s+)?terminals?)\b", prompt)))


def shared_trunks(prompt):
    return (bool(re.search(r"\b(?:cables?|bundles?|wires?|home[ -]?runs?)\b", prompt))
            and bool(re.search(r"\b(?:aisles?|trays?)\b", prompt))
            and bool(re.search(r"\btrunks?\b", prompt))
            and bool(re.search(r"\b(?:consolidat\w*|combin\w*|merg\w*)\b|\b(?:one|single)\s+trunk\b", prompt)))


def build_body(description):
    prompt = description.casefold()
    return (_BODY.replace("__QUOTA_REVIEW__", repr(quota_review(prompt)))
            .replace("__CONSOLIDATE__", repr(shared_trunks(prompt))))


_BODY = r"""
import math
import re


def network(intake, consolidate):
    # Tray terminals are joined at coincident plan-view endpoints. Interior
    # vertices describe bends. Crossing trays do not imply an electrical joint.
    graph, limits, bundles, geometry = {}, {}, {}, {}
    handles = set()
    for entity in intake.get("polylines", []):
        if entity.get("space") == "paper":
            continue
        layer = entity.get("layer", "").casefold()
        if re.search(r"\btrays?\b", layer) or (
                consolidate and re.search(r"\baisles?\b", layer) and re.search(r"\bcap(?:acity)?\b", layer)):
            kind, quantity = "tray", r"(?:cap|capacity)"
        elif re.search(r"\bbundles?\b", layer) or (
                consolidate and re.search(r"\b(?:cables?|wires?|home[ -]?runs?)\b", layer)
                and re.search(r"\b(?:load|demand)\b", layer)):
            kind, quantity = "bundle", r"(?:load|demand)"
        else:
            continue
        match = re.search(r"\b" + quantity + r"[\s:=]+(\d+)(?=$|\s)", layer)
        handle = entity.get("handle")
        if not match or int(match[1]) < (1 if kind == "bundle" else 0):
            raise ValueError(f"Specify tray capacity or positive bundle load on layer {layer}.")
        if not handle or handle in handles:
            raise ValueError("Trays and bundles need unique drawing handles.")
        handles.add(handle)
        points = [tuple(p[:2]) for p in entity["pts"]]
        if len(points) < 2 or entity.get("closed") or points[0] == points[-1]:
            raise ValueError(f"{kind} {handle} must have distinct terminals.")
        units = int(match[1])
        if kind == "bundle":
            bundles[handle] = (points[0], points[-1], units)
            continue
        if any(entity.get("bulges", [])):
            raise ValueError(f"Tray {handle} must have straight segments.")
        length = sum(math.dist(a, b) for a, b in zip(points, points[1:]))
        limits[handle] = units
        geometry[handle] = points
        graph.setdefault(points[0], []).append((handle, length, points))
        graph.setdefault(points[-1], []).append((handle, length, points[::-1]))
    if not bundles or not limits:
        raise ValueError("Draw tray centerlines on 'Tray cap N' and requests on 'Bundle load N'.")
    return graph, limits, bundles, geometry


def paths(graph, limits, start, end, demand, spend):
    pending = [(start, {start}, (), 0.0, [start])]
    while pending:
        spend()
        node, seen, trays, length, points = pending.pop()
        if node == end:
            yield (length, trays, points)
            continue
        for tray, distance, part in graph.get(node, []):
            other = part[-1]
            if other not in seen and demand <= limits[tray]:
                pending.append((other, seen | {other}, trays + (tray,),
                                length + distance, points + part[1:]))


def audit_inputs(intake, graph, limits, spend):
    saved_loads = dict.fromkeys(limits, 0)
    terminal_inputs = {}
    terminal_sites = set()
    saved_count = 0
    saved_length = 0.0
    for entity in intake.get("polylines", []):
        if entity.get("space") == "paper":
            continue
        layer = entity.get("layer", "").casefold()
        saved = re.fullmatch(r"saved run load\s+(\d+)", layer)
        terminal = re.fullmatch(r"equipment compatible\s+(\d+)\s+spare inputs?", layer)
        if not saved and not terminal:
            continue
        handle = entity.get("handle")
        points = [tuple(p[:2]) for p in entity["pts"]]
        if not handle or len(points) < 2 or entity.get("closed") or any(entity.get("bulges", [])):
            raise ValueError(f"Saved run or terminal {handle} must have open straight geometry.")
        if terminal:
            if points[0] not in graph or points[0] in terminal_sites or handle in terminal_inputs:
                raise ValueError(f"Terminal {handle} needs a unique tray endpoint and drawing handle.")
            terminal_sites.add(points[0])
            terminal_inputs[handle] = (points[0], int(terminal[1]))
            continue
        demand = int(saved[1])
        if demand < 1:
            raise ValueError(f"Saved run {handle} needs a positive load.")
        saved_count += 1
        path = saved_trays(handle, points, graph, spend)
        saved_length += sum(math.dist(a, b) for a, b in zip(points, points[1:]))
        for tray in path:
            saved_loads[tray] += demand
    if not saved_count:
        raise ValueError("Draw the saved centerlines on 'Saved run load N' layers.")
    return saved_loads, saved_length, terminal_inputs


def saved_trays(handle, points, graph, spend):
    # Geometry follows complete tray segments. Preserve ambiguity instead of
    # assigning load to a tray by drawing order when centerlines coincide.
    matches = {0: [()]}
    for index in range(len(points) - 1):
        if index not in matches:
            continue
        for tray, _, segment in graph.get(points[index], []):
            spend()
            end = index + len(segment) - 1
            if points[index:end + 1] == segment:
                target = matches.setdefault(end, [])
                target.extend((route + (tray,)) for route in matches[index][:2 - len(target)])
    found = matches.get(len(points) - 1, [])
    if len(found) != 1:
        raise ValueError(f"Saved run {handle} must follow one unambiguous sequence of complete tray centerlines.")
    return found[0]


def route_options(graph, limits, bundles, terminals, spend):
    options = {}
    for handle, (start, end, demand) in bundles.items():
        choices = [(distance, "", trays, points)
                   for distance, trays, points in paths(graph, limits, start, end, demand, spend)]
        for terminal, (site, inputs) in terminals.items():
            if inputs >= demand and site != end and site != start:
                choices.extend((distance, terminal, trays, points)
                               for distance, trays, points in paths(graph, limits, start, site, demand, spend))
        options[handle] = sorted(choices)
    return options


def assign_routes(limits, bundles, terminals, options, spend):
    # Branch first on the most constrained bundle. A positive-length cycle
    # only consumes capacity, so simple paths suffice for the global optimum.
    order = sorted(bundles, key=lambda h: len(options[h]))
    remaining = limits.copy()
    selected = {}
    spare = {handle: inputs for handle, (_, inputs) in terminals.items()}
    best, best_score = None, (math.inf, math.inf)

    def assign(index, length, changes):
        nonlocal best, best_score
        spend()
        if (length, changes) >= best_score:
            return
        if index == len(order):
            best, best_score = selected.copy(), (length, changes)
            return
        h = order[index]
        demand = bundles[h][2]
        for route in options[h]:
            spend()
            distance, terminal, trays, _ = route
            if length + distance > best_score[0]:
                break
            if (not terminal or spare[terminal] >= demand) and all(remaining[t] >= demand for t in trays):
                for t in trays:
                    remaining[t] -= demand
                if terminal:
                    spare[terminal] -= demand
                selected[h] = route
                assign(index + 1, length + distance, changes + bool(terminal))
                if terminal:
                    spare[terminal] += demand
                for t in trays:
                    remaining[t] += demand

    assign(0, 0.0, 0)
    return best, best_score[0]


def run(intake, params):
    review = __QUOTA_REVIEW__
    consolidate = __CONSOLIDATE__
    if review and len(intake.get("polylines", [])) > 2048:
        raise ValueError("Routing quota review exceeds the supported drawing size.")
    graph, limits, bundles, geometry = network(intake, consolidate)
    if consolidate:
        bundles = dict(sorted(bundles.items()))
    budget = 20000

    def spend():
        nonlocal budget
        if review:
            budget -= 1
            if budget < 0:
                raise ValueError("Routing quota review exceeds the search limit.")

    audit = {}
    terminals = {}
    if review:
        if len(bundles) > 128 or len(limits) > 512:
            raise ValueError("Routing quota review exceeds the supported drawing size.")
        saved_loads, saved_length, terminals = audit_inputs(intake, graph, limits, spend)
        audit = {"saved_tray_loads": saved_loads, "tray_capacities": limits,
                 "saved_total_length": saved_length, "units": "drawing_units",
                 "saved_overages": {h: saved_loads[h] - cap for h, cap in limits.items()
                                    if saved_loads[h] > cap}}
    options = route_options(graph, limits, bundles, terminals, spend)
    best, best_length = assign_routes(limits, bundles, terminals, options, spend)
    overlay = {"polylines": [], "highlight_handles": [], "markers": []}
    if review:
        overlay["highlight_handles"] = list(audit["saved_overages"])
    if best is None:
        report = {"status": "infeasible", "routes": {}, **audit}
        if consolidate:
            report["shared_trunks"] = {}
        return report, overlay
    loads = dict.fromkeys(limits, 0)
    members = {}
    result = {}
    for h, (length, terminal, trays, points) in best.items():
        for t in trays:
            loads[t] += bundles[h][2]
            if consolidate:
                members.setdefault(t, []).append(h)
        result[h] = {"length": length, "trays": list(trays), "points": [list(p) for p in points]}
        if terminal:
            result[h]["replacement_terminal"] = terminal
        if not consolidate:
            overlay["polylines"].append({"pts": result[h]["points"]})
    report = {"status": "optimal", "routes": result, "total_length": best_length,
              "units": "drawing_units", "tray_loads": loads, "tray_capacities": limits, **audit}
    if consolidate:
        trunks = {}
        for tray, runs in sorted(members.items()):
            points = [list(point) for point in geometry[tray]]
            overlay["polylines"].append({"pts": points})
            if len(runs) > 1:
                trunks[tray] = {"member_handles": sorted(runs), "points": points,
                                "redundant_route_copies": len(runs) - 1}
        report["shared_trunks"] = trunks
    return report, overlay
"""
