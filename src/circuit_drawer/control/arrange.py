"""Deterministic, explicit control-diagram placement (never a render side effect)."""
from __future__ import annotations

import json
import re
from collections import defaultdict

# Physical text clearance plus a routing lane, in table units. The existing
# checker performs the final scaled-page clearance test.
COLUMN_GAP = 0.9
LANE_GAP = 0.6
# A compact trial can keep fixed-size type legible on a double-column page.
LAYOUT_SPACING = (1.0, 0.8, 1.35, 1.8)
# Facing ports on parallel rows normally need at most one orthogonal offset.
PREFERRED_ARROW_BENDS = 2
# A crossing ranks above every other cost, so a line once went 14 cm round the whole drawing to miss two
# short inputs (logic blocks test, select after a shared outer command). Printed line beyond the shortest
# way between its ends is free up to DETOUR_FREE (loops back into a sum or a feedback port take 1 to 3 cm)
# and every further DETOUR_PER_CROSSING counts as one crossing, so a long way round loses to a crossing or
# two, as in a paper's figure.
DETOUR_FREE = 4.0           # cm
DETOUR_PER_CROSSING = 3.0   # cm


def place(blocks, structure, prof, spacing=1.0, *, fixed_ports=()):
    """Place a directed forest in columns; keep return/auxiliary paths in lanes.

    A non-west input is not a forward rank constraint. A subtracting west input
    still belongs to the forward signal chain.
    Remaining graph cycles are cut deterministically for geometry only; every
    logical edge is retained and routed by the normal compiler.
    """
    if structure.get("algorithm"):
        from .algorithm import place as place_algorithm
        place_algorithm(blocks, spacing)
        return
    from copy import deepcopy
    from .check import AUTO_ROUTE_MIN_RUN, BLOCK_CLEARANCE, SIDE_DIR, check, geometry, port_point
    from .ai_structure import REGION_PAD, endpoint
    from .model import parse
    by_id = {b['id']: b for b in blocks}
    adj = {bid: [] for bid in by_id}
    incoming_count = defaultdict(int)
    for edge in structure['links']:
        incoming_count[endpoint(edge['to'])[0]] += 1
    for edge in sorted(structure['links'], key=lambda e: (e['from'], e['to'])):
        src, dst = edge['from'].split('.', 1)[0], edge['to'].split('.', 1)[0]
        port = edge['to'].split('.', 1)[1][0]
        if port == 'w' or (incoming_count[dst] == 1 and endpoint(edge['from'])[1] == 'e'
                           and by_id[dst]['type'] == 'block' and port in ('n', 's')):
            adj[src].append(dst)
    # DFS back edges are removed from rank constraints, not from the document.
    colour, dag = {}, {bid: [] for bid in by_id}
    def visit(node):
        colour[node] = 1
        for nxt in sorted(set(adj[node])):
            if colour.get(nxt) == 1:
                continue
            if not colour.get(nxt):
                visit(nxt)
            dag[node].append(nxt)
        colour[node] = 2
    for node in sorted(by_id):
        if not colour.get(node):
            visit(node)
    parents = defaultdict(list)
    for node in dag:
        for nxt in dag[node]:
            parents[nxt].append(node)
    depth, span = {}, {}
    def rank(node):
        if node not in depth:
            depth[node] = max((rank(p) + 1 for p in parents[node]), default=0)
        return depth[node]
    def length(node):
        if node not in span:
            span[node] = 1 + max((length(n) for n in dag[node]), default=0)
        return span[node]
    for node in by_id:
        rank(node); length(node)
    roots = sorted((n for n in by_id if not parents[n]), key=lambda n: (-span[n], n))
    lanes = {}
    used = 0
    def assign(node, lane):
        nonlocal used
        if node in lanes:
            return
        lanes[node] = lane
        children = sorted(dag[node], key=lambda n: (-span[n], n))
        for i, nxt in enumerate(children):
            if i:
                used += 1
            assign(nxt, lane if i == 0 else used)
    for root in roots:
        if lanes:
            used += 1
        assign(root, used)
    # Place single-node side-input chains relative to their consumer. Iterate
    # from consumers outward; this also handles vertical two-stage sensors.
    auxiliary = {}
    side_chains = []
    for root in sorted(by_id):
        if dag[root]:
            continue
        targets = [(e['to'].split('.', 1)[0], e['to'].split('.', 1)[1][0])
                   for e in structure['links'] if e['from'].split('.', 1)[0] == root]
        if root in roots and len(targets) == 1 and targets[0][0] != root:
            auxiliary[root] = targets[0]
        elif len(targets) > 1 and len({(depth[dst], port) for dst, port in targets}) == 1 and targets[0][1] in ('n', 's'):
            # A shared side input belongs above/below its consumer column.
            # Leaving it among unrelated roots creates a return across the whole diagram.
            sign = 1 if targets[0][1] == 'n' else -1
            auxiliary[root] = min(targets, key=lambda target: (sign * lanes[target[0]], target[0]))
            chain, previous = [], root
            while len(parents[previous]) == 1:
                parent = parents[previous][0]
                if len(dag[parent]) != 1:
                    break
                chain.append(parent)
                previous = parent
            if chain:
                side_chains.append((root, chain, depth[root], lanes[root]))
    incoming = defaultdict(list)
    for edge in structure['links']:
        src, dst = edge['from'].split('.', 1)[0], edge['to'].split('.', 1)[0]
        incoming[dst].append(src)
    # A drawn return path can contain a plant and sensors. Anchor its two ends
    # to the forward chain, rather than stacking every block under the summing point.
    returns = []
    return_nodes = set()
    for node, (consumer, port) in sorted(auxiliary.items()):
        if consumer in auxiliary or port not in ('n', 's'):
            continue
        if sum(edge['from'].split('.', 1)[0] == node for edge in structure['links']) != 1:
            continue
        chain, source = [], node
        while source in auxiliary and source not in chain and len(incoming[source]) == 1:
            chain.append(source)
            source = incoming[source][0]
        if source in auxiliary or not chain or abs(depth[source] - depth[consumer]) < len(chain) - 1:
            continue
        returns.append((chain, source, consumer, port))
        return_nodes.update(chain)
    placed = set(return_nodes)
    def align(node, visiting):
        if node in placed or node not in auxiliary or node in visiting:
            return
        dst, port = auxiliary[node]
        align(dst, visiting | {node})
        depth[node] = depth[dst]
        lanes[node] = lanes[dst] + (-1 if port == 'n' else 1)
        placed.add(node)
    for node in sorted(auxiliary):
        align(node, set())
    for tip, chain, old_depth, old_lane in side_chains:
        for node in chain:
            depth[node] += depth[tip] - old_depth
            lanes[node] += lanes[tip] - old_lane
    for chain, source, consumer, port in returns:
        direction = -1 if port == 'n' else 1
        left, right = sorted((depth[source], depth[consumer]))
        occupied = [lanes[bid] for bid in by_id if bid not in return_nodes and left <= depth[bid] <= right]
        lane = (min(occupied) - 1) if direction < 0 else (max(occupied) + 1)
        for i, node in enumerate(chain):
            depth[node] = round(depth[consumer] + (depth[source] - depth[consumer]) * i / max(1, len(chain) - 1))
            lanes[node] = lane
    # A feed-forward preprocessing chain may drive several side ports on the
    # main path. Place the whole chain on the supply side, near its consumers.
    # Leave the opposite lane free for feedback when the receiving ports disagree.
    for block in blocks:
        if block['id'] not in fixed_ports:
            block.pop('port_sides', None)  # full placement recomputes the printed sides
    used_ports = defaultdict(set)
    for edge in structure['links']:
        for key in ('from','to'):
            bid, side, _ = endpoint(edge[key])
            used_ports[bid].add(side)
    for block in blocks:
        used_ports[block['id']].update(key[0] for key in block.get('port_labels', {}))
        used_ports[block['id']].update(key[0] for key in block.get('signs', {}))

    def face_port(bid, name, side):
        block = by_id[bid]
        if bid in fixed_ports or block['type'] in ('switch', 'compare') or name not in SIDE_DIR:
            return False
        mapping = block.get('port_sides', {})
        old = mapping.get(name, name)
        occupant = next(n for n in SIDE_DIR if mapping.get(n, n) == side)
        if old == side:
            return True
        if occupant in used_ports[bid]:
            return False
        # Exchanging with an unused side keeps the logical interface one-to-one.
        mapping = dict(mapping)
        mapping[name], mapping[occupant] = side, old
        block['port_sides'] = {n: v for n, v in mapping.items() if n != v}
        return True

    _place_feeders(by_id, structure, parents, dag, depth, lanes, face_port)
    # For a forward transfer or a feedback return on the same row, turn an
    # available port toward the route. Signs and transfer inputs keep their names.
    for edge in structure['links']:
        src, exit_side, _ = endpoint(edge['from'])
        dst, enter_side, _ = endpoint(edge['to'])
        if lanes[src] != lanes[dst]:
            continue
        if depth[src] < depth[dst] and exit_side == 'e' and incoming_count[dst] == 1 and enter_side in ('n','s'):
            face_port(dst, enter_side, 'w')
        if depth[src] > depth[dst] + 1 and enter_side in ('n','s') and exit_side == 'e':
            if sum(e['from'] == edge['from'] for e in structure['links']) == 1:
                face_port(src, exit_side, by_id[dst].get('port_sides', {}).get(enter_side, enter_side))
    # A readout already leaving a vertical port belongs directly above/below
    # that block. This keeps it out of the return path of a horizontal loop.
    for edge in structure['links']:
        src, source_port, _ = endpoint(edge['from'])
        dst, target_port, _ = endpoint(edge['to'])
        side = by_id[src].get('port_sides', {}).get(source_port, source_port)
        if (side in ('n', 's') and by_id[dst]['type'] == 'tag' and dst in structure.get('outputs', ())
                and incoming_count[dst] == 1 and len(used_ports[dst]) == 1):
            lane = lanes[src] + (-1 if side == 'n' else 1)
            if (all(n == dst or (depth[n], lanes[n]) != (depth[src], lane) for n in by_id)
                    and face_port(dst, target_port, 's' if side == 'n' else 'n')):
                depth[dst], lanes[dst] = depth[src], lane
    # Alignment of two independent side inputs can claim the same grid cell.
    # Reserve all original cells before moving duplicates to the nearest free lane.
    occupied = {(depth[node], lanes[node]) for node in by_id}
    claimed = set()
    for node in sorted(by_id, key=lambda bid: (bid in auxiliary, bid)):
        col, lane = depth[node], lanes[node]
        if (col, lane) in claimed:
            step = -1 if auxiliary.get(node, (None, None))[1] == 'n' else 1
            while (col, lane) in occupied:
                lane += step
            lanes[node] = lane
            occupied.add((col, lane))
        claimed.add((col, lane))
    # Disjoint named regions describe separate parts of the figure. A feedback
    # branch must not pull another controller or the external plant into its frame.
    groups = [frozenset(r['members']) for r in structure.get('regions', []) if r.get('members')]
    band_starts = _separate_region_bands(groups, by_id, depth, lanes)
    # Attach a single-input tag to its consumer after separating group bands.
    # A free cell outside the frame can put both ports on one unobstructed line.
    outputs = defaultdict(list)
    for edge in structure['links']:
        src, dst = endpoint(edge['from']), endpoint(edge['to'])
        outputs[src[0]].append((src, dst))
    occupied = {(depth[n], lanes[n]) for n in by_id}
    for tag, edges in sorted(outputs.items()):
        if by_id[tag]['type'] != 'tag' or incoming[tag] or len(edges) != 1 or tag in fixed_ports:
            continue
        (_, outlet, offset), (dst, inlet, other_offset) = edges[0]
        if offset or other_offset:
            continue
        side = by_id[dst].get('port_sides', {}).get(inlet, inlet)
        row, col = lanes[dst], depth[tag]
        if side in ('n','s') and col == depth[dst]:
            if (lanes[tag] - row) * (-1 if side == 'n' else 1) > 0:
                face_port(tag, outlet, 's' if side == 'n' else 'n')
        elif side in ('e','w') and col == depth[dst] + (1 if side == 'e' else -1):
            if row != lanes[tag]:
                if (col, row) in occupied or any(tag in g or
                        (min(depth[n] for n in g) <= col <= max(depth[n] for n in g) and
                         min(lanes[n] for n in g) <= row <= max(lanes[n] for n in g)) for g in groups):
                    continue
                occupied.discard((col, lanes[tag]))
                lanes[tag] = row
                occupied.add((col, row))
            face_port(tag, outlet, 'w' if side == 'e' else 'e')
    # Use the same body/label bounds as checking and rendering. Compact rows
    # need clearance around their own contents, not the tallest block in the diagram.
    shapes = deepcopy(blocks)
    for block in shapes:
        if block['type'] != 'switch':
            block.setdefault('at', [0, 0])
        else:
            block.setdefault('pole', [0, 0])
    geom = geometry(parse({'kind': 'control', 'name': 'placement', 'blocks': shapes, 'links': []}), 1.0, prof)
    extents = {bid: [box.x0, box.y0, box.x1, box.y1] for bid, box in geom.bodies.items()}
    for label in geom.labels:
        bid = label.owner.split()[0]
        if bid in extents:
            box, bounds = label.box, extents[bid]
            bounds[:] = [min(bounds[0], box.x0), min(bounds[1], box.y0), max(bounds[2], box.x1), max(bounds[3], box.y1)]
    widths, above, below = defaultdict(float), defaultdict(float), defaultdict(float)
    for bid, b in by_id.items():
        x, y = b.get('at', b.get('pole', [0, 0]))
        x0, y0, x1, y1 = extents[bid]
        widths[depth[bid]] = max(widths[depth[bid]], 2 * max(x - x0, x1 - x))
        above[lanes[bid]] = max(above[lanes[bid]], y1 - y)
        below[lanes[bid]] = max(below[lanes[bid]], y - y0)
    xs, x = {}, 0.0
    for col in range(min(depth.values(), default=0), max(depth.values(), default=0)+1):
        w = widths[col]
        xs[col] = x + w/2
        x += w + COLUMN_GAP*spacing
    ys, previous = {}, None
    for lane in sorted(above):
        # Both printed frames need their own padding and room for an outside title.
        gap = LANE_GAP + (2 * REGION_PAD + LANE_GAP if lane in band_starts else 0)
        ys[lane] = 0.0 if previous is None else ys[previous] - (below[previous] + gap + above[lane])*spacing
        previous = lane
    for bid, b in by_id.items():
        pos = [round(xs[depth[bid]], 6), round(ys[lanes[bid]], 6)]
        if b['type'] == 'switch':
            old = b.get('pole', [0, 0])
            b['throws'] = {k: [v[0]-old[0]+pos[0], v[1]-old[1]+pos[1]] for k,v in b['throws'].items()}
            b['pole'] = pos
        else:
            b['at'] = pos
    _align_fanouts(blocks, by_id, structure, groups, incoming, face_port, spacing)
    # Align the return run with the receiving port. A side-exit measurement box
    # sits beside that run, leaving a full readable segment before the single bend.
    positioned = {'kind': 'control', 'name': 'placement', 'blocks': blocks, 'links': []}
    scale = check(positioned, prof).geometry.s
    diagram = parse(positioned)
    lead = (AUTO_ROUTE_MIN_RUN + BLOCK_CLEARANCE / 2) / scale
    for chain, _, consumer, _ in returns:
        node = chain[0]
        edge = next(edge for edge in structure['links']
                    if endpoint(edge['from'])[0] == node and endpoint(edge['to'])[0] == consumer)
        _, side, offset = endpoint(edge['from'])
        _, target_side, target_offset = endpoint(edge['to'])
        if side not in ('w', 'e'):
            continue
        source = port_point(diagram.block(node), side, offset, scale)
        target = port_point(diagram.block(consumer), target_side, target_offset, scale)
        by_id[node]['at'][0] = round(by_id[node]['at'][0] + target[0] - source[0] - SIDE_DIR[side][0] * lead, 6)


def _place_feeders(by_id, structure, parents, dag, depth, lanes, face_port):
    from .ai_structure import endpoint
    edges = [(endpoint(e['from']), endpoint(e['to'])) for e in structure['links']]
    remaining = set(by_id)
    while remaining:
        component, stack = set(), [min(remaining)]
        while stack:
            node = stack.pop()
            if node in component:
                continue
            component.add(node)
            stack.extend(parents[node] + dag[node])
        remaining -= component
        if len(component) < 2:
            continue
        external = [(src, dst) for src, dst in edges if (src[0] in component) != (dst[0] in component)]
        if any(src[0] not in component or dst[1] not in ('n','s') for src, dst in external):
            continue
        taps = {dst[0] for _, dst in external}
        # Aligned consumers on one side already share the trunk placed above.
        if len(taps) < 2 or len({(depth[dst[0]], dst[1]) for _, dst in external}) == 1:
            continue
        sides = {dst[1] for _, dst in external}
        returns_to = [dst[1] for src, dst in edges if src[0] not in component and dst[0] not in component
                      and depth[src[0]] > depth[dst[0]]]
        above_main = sides == {'n'} or (len(sides) > 1 and returns_to.count('s') >= returns_to.count('n'))
        # Bring a side input to its source-facing edge. Its logical name, sum
        # sign and controller binding are unchanged. Do not displace another
        # vertical signal or a symbol with fixed physical contacts.
        for target in taps:
            sink_ports = {dst[1] for _, dst in external if dst[0] == target}
            used = {side for edge in edges for node, side, _ in edge if node == target and side in ('n', 's')}
            block = by_id[target]
            if len(sink_ports) == 1 and used == sink_ports and block['type'] not in ('switch', 'compare'):
                face_port(target, next(iter(sink_ports)), 'n' if above_main else 's')
        others = [lanes[n] for n in by_id.keys() - component]
        shift_y = (min(others) - 1 - max(lanes[n] for n in component) if above_main else
                   max(others) + 1 - min(lanes[n] for n in component))
        offsets = sorted(depth[dst[0]] - depth[src[0]] for src, dst in external)
        shift_x = offsets[len(offsets)//2]
        for node in component:
            depth[node] += shift_x
            lanes[node] += shift_y


def _separate_region_bands(groups, by_id, depth, lanes):
    band_starts = set()
    def pack_siblings(members):
        children = [group for group in dict.fromkeys(groups) if group < members and
                    not any(group < other < members for other in groups)]
        if not children or any(a & b for i, a in enumerate(children) for b in children[i + 1:]):
            return
        for child in children:
            pack_siblings(child)
        def bounds(group):
            return (min(depth[n] for n in group), min(lanes[n] for n in group),
                    max(depth[n] for n in group), max(lanes[n] for n in group))
        frames = [bounds(group) for group in children]
        occupied = any(x0 <= depth[n] <= x1 and y0 <= lanes[n] <= y1
                       for group, (x0,y0,x1,y1) in zip(children, frames) for n in members - group)
        intersect = any(max(a[0], b[0]) <= min(a[2], b[2]) and max(a[1], b[1]) <= min(a[3], b[3])
                        for i, a in enumerate(frames) for b in frames[i + 1:])
        if occupied or intersect:
            first = min(lanes[n] for n in members)
            for group in [*children, members.difference(*children)]:
                if not group:
                    continue
                old_rows = sorted({lanes[n] for n in group})
                # Keep any bands established inside a nested region.
                offset = first - old_rows[0]
                for n in group:
                    lanes[n] += offset
                first = old_rows[-1] + offset + 2
    if groups:
        pack_siblings(frozenset(by_id))
        # Keep space for both outlines and their outside titles between disjoint groups.
        for group in groups:
            first = min(lanes[n] for n in group)
            if any(other.isdisjoint(group) and max(lanes[n] for n in other) < first for other in groups):
                band_starts.add(first)
    return band_starts


def _align_fanouts(blocks, by_id, structure, groups, incoming, face_port, spacing):
    from .ai_structure import endpoint
    # A horizontal fan-out trunk can feed a side port with a single straight
    # drop. Leave the source to one side of the drop instead of centring a
    # block directly on top of its destination and forcing a boxed-in dogleg.
    links_by_source = defaultdict(list)
    for link in structure['links']:
        links_by_source[link['from']].append(endpoint(link['to']))
    for ref, destinations in links_by_source.items():
        source_id, face, _ = endpoint(ref)
        source = by_id[source_id]
        if face != 'e' or source['type'] not in ('tag','block') or incoming[source_id]:
            continue
        x, y = source['at']
        straight = [by_id[dst] for dst, side, _ in destinations if side == 'w' and
                    by_id[dst].get('at', [None, None])[1] == y and by_id[dst]['at'][0] > x]
        drops = [by_id[dst]['at'][0] + off for dst, side, off in destinations
                 if side in ('n','s') and by_id[dst].get('at', [None, None])[1] != y and 'at' in by_id[dst]]
        if not straight or not drops:
            continue
        right = min(b['at'][0] - b.get('size', [0])[0] / 2 for b in straight)
        targets = [t for t in drops if x <= t < right - COLUMN_GAP / 2]
        if targets:
            desired = min(targets) - source['size'][0] / 2 - COLUMN_GAP * spacing
            others = [b for b in blocks if b is not source and b.get('at', [None, None])[1] == y and b['at'][0] < x]
            floor = max((b['at'][0] + b.get('size', [0])[0]/2 + COLUMN_GAP + source['size'][0]/2
                         for b in others), default=desired)
            source['at'][0] = round(min(x, max(floor, desired)), 6)
    # A terminal readout branching off a through signal fits opposite its T.
    # Keeping it beneath the trunk removes the little elbow beside the tag.
    def groups_for(bid):
        return {i for i, group in enumerate(groups) if bid in group}
    for ref, destinations in links_by_source.items():
        src, face, off = endpoint(ref)
        source = by_id[src]
        if face != 'e' or len(destinations) < 2 or 'at' not in source:
            continue
        x, y = source['at']
        straight = [by_id[dst] for dst, side, _ in destinations if side == 'w' and
                    by_id[dst].get('at',[None,None])[1] == y and by_id[dst]['at'][0] > x]
        if not straight:
            continue
        left = x + source.get('size', (0,))[0] / 2
        right = min(b['at'][0] - b.get('size', (0,))[0]/2 for b in straight)
        mid = (left + right) / 2
        for dst, side, offset in destinations:
            tag = by_id[dst]
            if (tag['type'] != 'tag' or dst not in structure.get('outputs', ())
                    or tag['at'][1] == y or groups_for(src) != groups_for(dst)):
                continue
            row = tag['at'][1]
            if any(b is not tag and 'at' in b and b['at'][1] == row and
                   abs(b['at'][0] - mid) < (b.get('size', [0])[0] + tag['size'][0])/2 + LANE_GAP for b in blocks):
                continue
            if face_port(dst, side, 'n' if row < y else 's'):
                tag['at'][0] = round(mid - offset, 6)


def fit_nested_frames(table, prof):
    """Leave enough paper inside a parent for a child frame and its caption."""
    from ..geometry import region_label_box, region_rect
    from .ai_structure import REGION_PAD
    from .check import check
    from .model import parse
    regions = table['regions']
    members = [set(r.get('members', [])) for r in regions]
    order = sorted(range(len(regions)), key=lambda i: len(members[i]))
    scale = check(table, prof).geometry.scale
    for i in order:
        children = [j for j in order if members[j] and members[j] < members[i]]
        if not children:
            continue
        parsed = parse(table).regions
        for j in children:
            for box in (region_rect(parsed[j], scale), region_label_box(parsed[j], scale, prof)):
                if box is None:
                    continue
                a, b = regions[i]['from'], regions[i]['to']
                regions[i]['from'] = [min(a[0], (box.x0-REGION_PAD)/scale.x), min(a[1], (box.y0-REGION_PAD)/scale.y)]
                regions[i]['to'] = [max(b[0], (box.x1+REGION_PAD)/scale.x), max(b[1], (box.y1+REGION_PAD)/scale.y)]


FLIP_NS = {"n": "s", "s": "n", "w": "w", "e": "e"}
SUM_HALF = 0.16    # a sum circle's radius at full scale (check.SUM_R): above or below it counts as a side
COMMUTATIVE = ("and", "or", "min", "max")    # inputs that may trade ports: the function is the same


def _remap_inputs(block, fn, ports):
    """Match physical ports by side and offset, including equivalent decimal spellings."""
    def moved(name):
        match = PORT_OFFSET.fullmatch(name.strip()) if isinstance(name, str) else None
        return ports.get((match[1], float(match[2] or 0)), name) if match else name

    for key in ("port_labels", "signs"):
        if isinstance(block.get(key), dict):
            block[key] = {moved(k): v for k, v in block[key].items()}
    if isinstance(fn, dict) and isinstance(fn.get("in"), dict):
        fn["in"] = {role: moved(name) for role, name in fn["in"].items()}


def orient_inputs(table, links):
    """Turn the inputs of placed blocks toward the side their signals come from, before routing,
    so a line from above does not loop round a block to enter it from below and two lines into one
    block do not cross on the way in (as a flipped symbol in a paper).  Only a signal clearly above
    or below the block counts (``side``); lines from the same side keep their ports, since which
    of them crosses which depends on routes not yet drawn:

    1. a sum, multiplier or divider whose side input comes from the other side is flipped top for
       bottom (port_sides, as place's face_port turns ports: the logical sides and signs stay);
    2. a comparator's two inputs swap places when the upper one comes from lower down than the
       lower one (the + and - go with them); a two-way select is flipped top for bottom (its 1 and
       0 swap places and the select enters from the other side) when that leaves fewer inputs
       facing away from their signals; two labels standing beside those inputs trade heights with
       them, or each line would have to loop round the other label to reach its port;
    3. the inputs of an AND, OR, MIN or MAX are given to its ports top to bottom, those from above
       first, then those from level, then those from below (from above or below, the higher signal
       first; level ones in their present order);
    4. any other box whose top or bottom input comes from the other side (a latch's reset, a hold's
       track command) is flipped top for bottom as a sum is, its pin names going with the ports.

    A port that changes is renamed in ``links`` (the routes still to be drawn), in the block's
    port labels and signs and in its function, so the figure prints what is simulated; nothing
    else references an input port.  Returns {old "block.port": new "block.port"} of the renamed
    ports.  The signal graph, the netlist and the order of a sum's inputs do not change."""
    from .ai_structure import endpoint
    from .check import port_point
    from .model import CIRCLE_TYPES, parse
    blocks = {b["id"]: b for b in table.get("blocks") or []}
    try:
        diagram = parse({"kind": "control", "name": "orient", "blocks": list(blocks.values()), "links": []})
    except Exception:  # noqa: BLE001 - a table that does not parse is reported by the check after routing
        return {}
    shapes = {b.id: b for b in diagram.blocks}
    functions = table.get("functions") if isinstance(table.get("functions"), dict) else {}
    tol = 1e-6

    def side(ref, shape):
        """+1 when the signal of port ``ref`` leaves above ``shape``, -1 below it, 0 level with it."""
        bid, port, offset = endpoint(ref)
        try:
            y = port_point(shapes[bid], port, offset, 1.0)[1]
        except (KeyError, ValueError):
            return 0
        half = SUM_HALF if shape.type in CIRCLE_TYPES else shape.size[1] / 2
        return 1 if y > shape.at[1] + half + tol else -1 if y < shape.at[1] - half - tol else 0

    inputs, outputs, read = defaultdict(list), defaultdict(set), defaultdict(list)
    for link in links:
        if isinstance(link.get("to"), str) and isinstance(link.get("from"), str):
            bid, port, offset = endpoint(link["to"])
            if bid in blocks:
                inputs[bid].append((port, offset, link))
        if isinstance(link.get("from"), str):
            outputs[endpoint(link["from"])[0]].add(endpoint(link["from"])[1])
            read[endpoint(link["from"])[0]].append(link)
    renamed = {}

    def rename(bid, flat, order):
        # Keep the authored precision. Function port syntax also requires a digit before the decimal.
        targets = [link["to"].split(".", 1)[1].replace("+.", "+0.").replace("-.", "-0.")
                   for _, _, link in flat]
        ports = {}
        for target, source in zip(targets, order):
            offset, side, link = flat[source]
            ports[side, offset] = target
            old, new = link["to"], f"{bid}.{target}"
            if old != new:
                link["to"] = renamed[old] = new
        _remap_inputs(blocks[bid], functions.get(bid), ports)

    def trade_labels(flat):
        """The labels level with a two-way select stand at the heights of its inputs, one line each
        straight across.  Once the inputs have swapped places, the labels follow them."""
        ends = [endpoint(link["from"])[0] for _, _, link in flat]
        if (len(set(ends)) == 2 and all(blocks.get(end, {}).get("type") == "tag" for end in ends)
                and all(len(read[end]) == 1 and not inputs.get(end) for end in ends)
                and not any("via" in link for _, _, link in flat)):
            upper, lower = (blocks[end] for end in ends)
            (x0, y0), (x1, y1) = upper["at"], lower["at"]
            if y0 > y1 + tol:                     # as they stood before the inputs swapped
                upper["at"], lower["at"] = [x0, y1], [x1, y0]

    def flip(block):
        mapping = block.get("port_sides") or {}
        turned = {k: FLIP_NS[mapping.get(k, k)] for k in "nsew"}
        block["port_sides"] = {k: v for k, v in turned.items() if k != v}

    for bid, ins in inputs.items():
        block, shape = blocks[bid], shapes[bid]
        fn = functions.get(bid) if isinstance(functions.get(bid), dict) else {}
        if any(shape.port_side(port) in ("n", "s") for port in outputs[bid]):
            continue
        if block.get("type") in CIRCLE_TYPES:
            facing = [(shape.port_side(port), side(link["from"], shape)) for port, _, link in ins]
            wrong = sum(1 for printed, d in facing if printed in ("n", "s") and d and (d > 0) != (printed == "n"))
            right = sum(1 for printed, d in facing if printed in ("n", "s") and d and (d > 0) == (printed == "n"))
            if wrong > right:
                flip(block)
            continue
        if block.get("type") == "block" and not block.get("port_sides") and fn.get("fn") != "select":
            # a box read from above or below (a latch's reset, a hold's track command) is flipped as a
            # sum is, its pin names going with the ports (12-08 trial run: a NOT above the second
            # latch reset it from below, the line going down past the latch and across its output)
            facing = [(shape.port_side(port), side(link["from"], shape)) for port, _, link in ins if port in ("n", "s")]
            wrong = sum(1 for printed, d in facing if d and (d > 0) != (printed == "n"))
            right = sum(1 for printed, d in facing if d and (d > 0) == (printed == "n"))
            if wrong > right:
                flip(block)
        flat = sorted(((offset, port, link) for port, offset, link in ins if port in ("w", "e")),
                      key=lambda t: -t[0])          # top port first
        if len(flat) < 2 or len({port for _, port, _ in flat}) != 1 or block.get("port_sides"):
            continue
        dirs = [side(link["from"], shape) for _, _, link in flat]
        if block.get("type") == "compare" and len(flat) == 2:
            if dirs[0] < dirs[1]:
                rename(bid, flat, (1, 0))
            continue
        if block.get("type") != "block":
            continue
        if fn.get("fn") == "select" and len(flat) == 2:
            sel = [(p, link) for p, _, link in ins if p in ("n", "s")]
            if len(sel) != 1:
                continue
            d = side(sel[0][1]["from"], shape)
            facing = "n" if sel[0][0] == "n" else "s"
            keep = (dirs[0] < dirs[1]) + (d != 0 and (d > 0) != (facing == "n"))
            turned = (dirs[1] < dirs[0]) + (d != 0 and (d > 0) == (facing == "n"))
            if turned < keep:
                rename(bid, flat, (1, 0))
                flip(block)
                if dirs[0] == dirs[1] == 0:
                    trade_labels(flat)
            continue
        if fn.get("fn") in COMMUTATIVE:
            # from one side, the higher signal takes the higher port (lines rise or drop past each other)
            heights = [_source_height(link["from"], shapes) if dirs[i] else 0.0 for i, (_, _, link) in enumerate(flat)]
            order = sorted(range(len(flat)), key=lambda i: (-dirs[i], -heights[i], i))
            if order != list(range(len(flat))):
                rename(bid, flat, order)
    return renamed


def _source_height(ref, shapes):
    """Height of the port a signal leaves (orient_inputs), 0 when it cannot be read."""
    from .ai_structure import endpoint
    from .check import port_point
    bid, port, offset = endpoint(ref)
    try:
        return port_point(shapes[bid], port, offset, 1.0)[1]
    except (KeyError, ValueError):
        return 0.0


def tight_runs(paths, s, pitch):
    """Pairs of parallel segments (of any two lines, or one line's own) that run side by side
    closer than ``pitch`` cm on paper: printed 1 mm apart, two lines read as one thick line."""
    from .check import EPS, axis_runs
    count = 0
    for runs in axis_runs(paths):
        tracks = sorted((track, lo, hi) for _, _, lo, hi, track in runs)
        for k, (track, lo, hi) in enumerate(tracks):
            for j in range(k + 1, len(tracks)):
                other, start, end = tracks[j]
                if (other - track) * s >= pitch - 1e-4:
                    break
                if other - track > EPS and min(hi, end) - max(lo, start) > EPS:
                    count += 1
    return count


def detours(geom):
    """Crossings a drawing's long ways round count as (DETOUR_FREE, DETOUR_PER_CROSSING)."""
    count = 0
    for path in geom.paths:
        if not path or len(path) < 2:
            continue
        run = sum(abs(a[0]-b[0]) + abs(a[1]-b[1]) for a, b in zip(path, path[1:]))
        direct = abs(path[0][0]-path[-1][0]) + abs(path[0][1]-path[-1][1])
        count += int(max(0.0, (run - direct) * geom.s - DETOUR_FREE) // DETOUR_PER_CROSSING)
    return count


def route_quality(table, prof, *, per_link=False, report=None, count_detours=True):
    """Rank complete routes by validity, interior crossings (a long way round counts as some, detours;
    two signals' lines so close that they read as joined count as one, close_wires), lines run closer
    than a block's clearance (tight_runs), then bends and length."""
    from ..modules import _segs
    from .check import axis_runs, check, wire_crossings, wire_pitch
    if report is None:
        report = check(table, prof)
    paths = [_segs(path) for path in report.geometry.paths if path]
    crossings = sum(i != j for i, _, j, _, _ in wire_crossings(axis_runs(paths)))
    length = sum(abs(a[0]-b[0]) + abs(a[1]-b[1]) for path in paths for a,b in path)
    crossings += len(report.geometry.close)
    if count_detours:
        crossings += detours(report.geometry)
    # Link labels are fitted after routing. Electrical, port and geometry errors
    # take precedence at this stage; the final check includes all labels.
    errors = sum(not error.startswith('text ') for error in report.errors)
    bends = [len(path)-1 for path in paths]
    score = (errors, crossings, tight_runs(paths, report.geometry.s, wire_pitch(prof)))
    if per_link:
        score += (sum(max(0, n-PREFERRED_ARROW_BENDS) for n in bends),)
    return (*score, sum(bends), length)


def place_link_labels(table, prof, only=None):
    """Keep labels on their generated signal paths and clear of blocks and other labels.  ``only``: the numbers of the lines
    whose labels may move; the others stay and are kept clear of."""
    from ..geometry import font_of, region_label_box
    from itertools import product
    from .check import beside, check, point_along, text_box_size
    from .model import MAX_LABEL_GAP
    report = check(table, prof)
    geom, diagram = report.geometry, report.diagram
    labels = {link.name for i, link in enumerate(diagram.links) if only is None or i in only}
    occupied = [label.box for label in geom.labels if label.owner not in labels]
    occupied.extend(box for region in diagram.regions
                    if (box := region_label_box(region, geom.scale, prof)) is not None)
    obstacles = list(geom.bodies.values())
    strokes = [((x * geom.s, y * geom.s), (u * geom.s, v * geom.s))
               for path in geom.paths if path for (x,y), (u,v) in zip(path, path[1:])]
    def free(box):
        return (not any(box.overlaps(other, .04) for other in obstacles + occupied)
                and not any(box.hits_segment(a, b) for a, b in strokes))
    for raw, link, path in zip(table['links'], diagram.links, geom.paths):
        if not link.label or not path or link.name not in labels:
            continue
        w, h = text_box_size(link.label, font_of(link.font, prof), link.font_weight)
        def placement(at, side, gap):
            (x, y), _ = point_along(path, at)
            return beside((x * geom.s, y * geom.s), side, w, h, gap)
        # Prefer the requested position whenever it fits. If no clear option
        # exists, preserve it so the normal checker reports the unresolved issue.
        box = placement(link.label_at, link.label_pos, link.label_gap)
        if not free(box):
            # Search along the wire first, then raise the text by a line height.
            gaps = dict.fromkeys(min(MAX_LABEL_GAP, link.label_gap + i*h) for i in range(4))
            sides = dict.fromkeys((link.label_pos, 'above', 'below', 'left', 'right'))
            for gap, at, side in product(gaps, (link.label_at, .35, .65, .2, .8, .1, .9), sides):
                trial = placement(at, side, gap)
                if free(trial):
                    raw.update(label_at=at, label_pos=side)
                    if gap != link.label_gap:
                        raw['label_gap'] = round(gap, 5)
                    box = trial
                    break
        occupied.append(box)


def wire_gap_issues(report, prof):
    from ..geometry import Box
    from ..figure_style import paper_profile
    from .check import on_boundary, wire_clearance
    prof = paper_profile(prof, report.diagram.raw)
    issues = []
    geometry = report.geometry
    for bid, body in geometry.bodies.items():
        block = report.diagram.block(bid)
        gap = wire_clearance(block, prof)
        outside = Box(body.x0-gap, body.y0-gap, body.x1+gap, body.y1+gap)
        for link, path in zip(report.diagram.links, geometry.paths):
            if not path:
                continue
            for i, (a,b) in enumerate(zip(path, path[1:])):
                # Only the segment that actually meets this port is exempt.
                if i == 0 and (link.start.block == bid or
                               link.start.block is None and on_boundary(block, a, geometry.s)):
                    continue
                if i == len(path)-2 and (link.end.block == bid or
                                        link.end.block is None and on_boundary(block, b, geometry.s)):
                    continue
                p, q = [(x * geometry.s, y * geometry.s) for x,y in (a,b)]
                if outside.hits_segment(p,q):
                    issues.append(f"{link.name}: less than 2 mm of clearance to block {bid}")
                    break
    return issues


def layout_issues(report, prof, automatic=True):
    """Automatic full layout must keep independent frames and text apart."""
    prefixes = ('texts ', 'independent regions ') if automatic else ('texts ',)
    issues = list(report.errors) + [warning for warning in report.warnings
                                    if warning.startswith(prefixes) and warning.endswith(' overlap')]
    return issues or (wire_gap_issues(report, prof) if automatic else [])


def _shorten_tag_leads(table, prof, report=None):
    """Place a single-use input label beside its port when a straight lead fits.

    Only an explicit placement calls this. The signal chains and all other links stay in place.
    """
    from collections import Counter
    from .check import AUTO_ROUTE_MIN_RUN, MIN_ARROW_RUN, OPPOSITE, SIDE_DIR, _on_path, check, on_boundary

    tags = {b['id']: b for b in table['blocks'] if b['type'] == 'tag'}
    links = table['links']
    uses = Counter(ref.split('.', 1)[0] for link in links for ref in (link['from'], link['to'])
                   if isinstance(ref, str))
    leads = [(i, tags[bid]) for i, link in enumerate(links) if link.get('via')
             and isinstance(link['from'], str) and isinstance(link['to'], str)
             and (bid := link['from'].split('.', 1)[0]) in tags and uses[bid] == 1]
    if not leads or table.get('algorithm'):
        return table
    report = report or check(table, prof)
    keys = _link_keys(table, prof.name, report)
    quality = route_quality(table, prof, report=report)
    taps = [end.point for link in report.diagram.links for end in (link.start, link.end) if end.point is not None]

    def has_tap(state, index, source_id):
        block = state.diagram.block(source_id)
        return any(_on_path(point, state.geometry.paths[index]) or on_boundary(block, point, state.geometry.s)
                   for point in taps)

    left = list(leads)      # a tag the next one's line still blocked gets a second turn
    for turn, (i, tag) in ((turn, lead) for turn in (0, 1) for lead in leads):
        if turn and (len(left) == len(leads) or (i, tag) not in left):
            continue
        link = report.diagram.links[i]
        source, sink = report.diagram.block(link.start.block), report.diagram.block(link.end.block)
        side = sink.port_side(link.end.port)
        path = report.geometry.paths[i]
        if side not in SIDE_DIR or source.port_side(link.start.port) != OPPOSITE[side] or not path:
            continue
        if any((source.id in (r.get('members') or ())) != (sink.id in (r.get('members') or ()))
               for r in table.get('regions') or []):
            continue
        if has_tap(report, i, source.id):
            continue  # A coordinate-defined branch or open lead also uses this conductor.
        old_at, via = tag['at'], links[i].pop('via')
        # Allow a shorter printable arrow in the space between adjacent main signal rows.
        for length in (AUTO_ROUTE_MIN_RUN, MIN_ARROW_RUN + GAP_MARGIN, *_past_neighbours(report.geometry, source.id,
                                                                                       path, side)):
            gap = length / report.geometry.s
            tag['at'] = [round(at + finish - start + direction * gap, 6)
                         for at, start, finish, direction in zip(old_at, path[0], path[-1], SIDE_DIR[side])]
            trial = check(table, prof)
            if layout_issues(trial, prof) or has_tap(trial, i, source.id):
                continue
            score = route_quality(table, prof, report=trial)
            # (the length does not count: outside a neighbour a straight lead may be the longer one)
            if (all(a <= b for a, b in zip(score[:4], quality)) and score[3] < quality[3]
                    and _link_keys(table, prof.name, trial) == keys):
                report, quality = trial, score
                left.remove((i, tag))
                break
        else:
            tag['at'], links[i]['via'] = old_at, via
    return table


def _past_neighbours(geom, tag, path, side):
    """Printed lead lengths (shortest first, SHORTEN_TRIALS at most) that put a side input's tag level
    with its port just outside a block in its way, for two ports of one side closer than two tags are
    tall: the second tag stands beside the first instead of under it, and both leads are straight
    (the 12-23 SEPIC select switch's "0" under its "I_max", its line round four corners)."""
    from .check import AUTO_ROUTE_MIN_RUN, BLOCK_CLEARANCE
    if side not in ('w', 'e') or tag not in geom.bodies:
        return []
    s, room = geom.s, BLOCK_CLEARANCE + GAP_MARGIN
    (_, y), (x, level) = (path[0][0] * s, path[0][1] * s), (path[-1][0] * s, path[-1][1] * s)
    body = geom.bodies[tag]
    low, high = level + body.y0 - y - room, level + body.y1 - y + room
    gaps = {round(x - box.x0 if side == 'w' else box.x1 - x, 4) + room for bid, box in geom.bodies.items()
            if bid != tag and box.y0 < high and box.y1 > low and (box.x1 < x if side == 'w' else box.x0 > x)}
    return sorted(gap for gap in gaps if gap > AUTO_ROUTE_MIN_RUN)[:SHORTEN_TRIALS]


SHORTEN_TRIALS = 2  # tags or blocks beside a side port an input's tag may stand outside of
SWAP_TRIALS = 16    # most whole-branch swaps rerouted per drawing (each reroutes two lines)
BRANCH_BLOCKS = 4   # a side branch moved as a whole: a tag, a gain or filter, a sensor chain


def _branch_units(table, keys, diagram):
    """Side branches that hang on the rest of the drawing by one line: [(line index, block ids)].

    A line is such a bridge when cutting it splits the signal graph in two. The part it leaves
    from (a feed-forward tag and its gain, a sensor and its filter, at most BRANCH_BLOCKS blocks)
    can move as a whole while every other line stays where it is, when the line enters the rest
    from above or below: a line into a west port carries a forward row, which stays level.
    Parts in a frame, and lines that share a source with another line (their route may be
    another line's trunk), are left alone."""
    from .ai_structure import endpoint
    framed = {bid for region in table.get('regions') or [] for bid in region.get('members') or ()}
    ids = [b['id'] for b in table['blocks']]
    edges = [(k[0].split('.', 1)[0], k[1].split('.', 1)[0], i) for i, k in enumerate(keys) if k]
    sources = defaultdict(int)
    for i, k in enumerate(keys):
        if k:
            sources[k[0]] += 1
    units = []
    for a, b, i in edges:
        if a == b or sources[keys[i][0]] > 1:
            continue
        near = defaultdict(set)
        for x, y, j in edges:
            if j != i:
                near[x].add(y)
                near[y].add(x)
        seen, todo = {a}, [a]
        while todo:
            for nxt in near[todo.pop()] - seen:
                seen.add(nxt)
                todo.append(nxt)
        if b in seen or len(seen) > BRANCH_BLOCKS or seen & framed:
            continue
        bid, port, _ = endpoint(keys[i][1])
        if diagram.block(bid).port_side(port) not in ('n', 's'):
            continue
        units.append((i, frozenset(seen)))
    return units


def _swapped(table, first, second, keys, report, prof):
    """The drawing with two side branches trading rows (each keeps its columns); only the two
    lines that hang them on the rest are rerouted. None when that does not route."""
    blocks = {b['id']: b for b in table['blocks']}
    anchor = {}
    for i, part in (first, second):
        end = next(ref for ref in keys[i] if ref.split('.', 1)[0] in part).split('.', 1)[0]
        anchor[i] = blocks[end]['at'][1]
    (i, part), (j, other) = first, second
    return _moved(table, {i: (part, 0.0, anchor[j] - anchor[i]), j: (other, 0.0, anchor[i] - anchor[j])},
                  keys, report, prof)


def _moved(table, moves, keys, report, prof):
    """The drawing with side branches moved: ``moves`` {bridge line index: (block ids, dx, dy)};
    only the lines that hang them on the rest are rerouted. None when that does not route."""
    from copy import deepcopy
    from .ai_structure import StructureError, _route_links
    from .check import AUTO_ROUTE_MIN_RUN, _on_path
    out = deepcopy(table)
    blocks = {b['id']: b for b in out['blocks']}
    paths = report.geometry.paths
    bridges = set(moves)
    if any('at' not in blocks[bid] for blocks_in, _, _ in moves.values() for bid in blocks_in):
        return None

    def owner(k):
        """The branch a line belongs to: both ends in it, or an open stub leaving it."""
        refs = [ref for ref in (table['links'][k].get('from'), table['links'][k].get('to'))
                if isinstance(ref, str)]
        if refs:
            hit = {m for m, (blocks_in, _, _) in moves.items()
                   if all(ref.split('.', 1)[0] in blocks_in for ref in refs)}
            return hit.pop() if len(hit) == 1 and (keys[k] or len(refs) == 1) else None
        start = paths[k][0] if paths[k] else None
        found = {m for m, (blocks_in, _, _) in moves.items() for n, key in enumerate(keys)
                 if key and n not in bridges and start is not None and _on_path(start, paths[n])
                 and all(ref.split('.', 1)[0] in blocks_in for ref in key)}
        return found.pop() if len(found) == 1 else None

    for k, link in enumerate(out['links']):
        if k in bridges:
            continue
        m = owner(k)
        if m is None:
            if any(paths[k] and paths[n] and _on_path(paths[k][0], paths[n]) for n in bridges):
                return None    # a line branches off a bridge that is about to move
            continue
        _, dx, dy = moves[m]
        for key in ('from', 'to'):
            if isinstance(link.get(key), list):
                link[key] = [round(link[key][0] + dx, 6), round(link[key][1] + dy, 6)]
        if link.get('via'):
            link['via'] = [[round(x + dx, 6), round(y + dy, 6)] for x, y in link['via']]
    for blocks_in, dx, dy in moves.values():
        for bid in blocks_in:
            at = blocks[bid]['at']
            blocks[bid]['at'] = [round(at[0] + dx, 6), round(at[1] + dy, 6)]
    kept = [link for k, link in enumerate(out['links']) if k not in bridges]
    pending = [{**{key: v for key, v in out['links'][k].items() if key not in ('from', 'to', 'via')},
                'from': keys[k][0], 'to': keys[k][1]} for k in sorted(bridges)]
    try:
        _route_links(out, kept, pending, prof, min_run=AUTO_ROUTE_MIN_RUN)
    except StructureError:
        return None
    # Back in the table's order: a sum adds its inputs in link order (_keep_link_order).
    routed = {link['to']: link for link in out['links'][len(kept):]}
    rest = iter(kept)
    out['links'] = [routed[keys[k][1]] if k in bridges else next(rest) for k in range(len(table['links']))]
    if any(out['links'][k].get('label') for k in bridges):
        place_link_labels(out, prof)
    return out


def _swap_branches(table, prof):
    """Trade the rows of two side branches where that removes a crossing.

    The forward rows are placed by the length of each chain, then by block name, so two equally
    long branches can come out in the order that makes one cross the other (weekly call 101: kU_x
    under its consumer's column, u_F's return line running up through it). For each crossing left,
    every branch that one of its two lines belongs to is tried in the row of another branch above
    or below it; a swap is kept when it leaves fewer crossings with no closer parallel runs, the
    same connections, and a drawing that checks. Only the two lines that hang the branches on the
    rest are rerouted, at most SWAP_TRIALS times a drawing."""
    from .check import axis_runs, check, wire_crossings
    from ..modules import _segs
    if table.get('algorithm'):
        return table
    report = check(table, prof)
    quality = route_quality(table, prof, report=report)
    if report.errors or not quality[1]:
        return table
    keys = _link_keys(table, prof.name, report)
    units = _branch_units(table, keys, report.diagram)
    if len(units) < 2:
        return table
    tried, failed = 0, set()
    while tried < SWAP_TRIALS:
        paths = [_segs(path) if path else [] for path in report.geometry.paths]
        crossed = {k for i, _, j, _, _ in wire_crossings(axis_runs(paths)) if i != j for k in (i, j)}
        blocks = {b['id']: b for b in table['blocks']}

        def span(part):
            xs = [blocks[bid]['at'][0] + sign * blocks[bid].get('size', [0, 0])[0] / 2
                  for bid in part for sign in (-1, 1)]
            return min(xs), max(xs)

        def lines(unit):
            i, part = unit
            return {i} | {k for k, key in enumerate(keys)
                          if key and all(ref.split('.', 1)[0] in part for ref in key)}

        pairs = []
        for unit in units:
            if not lines(unit) & crossed:
                continue
            lo, hi = span(unit[1])
            for other in units:
                if other is unit or other[1] & unit[1] or (unit[0], other[0]) in failed:
                    continue
                olo, ohi = span(other[1])
                if min(hi, ohi) <= max(lo, olo):
                    continue    # side by side: trading rows would put one on top of the other
                pairs.append((-len((lines(unit) | lines(other)) & crossed), unit, other))
        if not pairs:
            break
        better = None
        for _, unit, other in sorted(pairs, key=lambda p: (p[0], p[1][0], p[2][0])):
            if tried >= SWAP_TRIALS:
                break
            tried += 1
            failed.update({(unit[0], other[0]), (other[0], unit[0])})
            trial = _swapped(table, unit, other, keys, report, prof)
            if trial is None:
                continue
            state = check(trial, prof)
            if state.errors or layout_issues(state, prof):
                continue
            score = route_quality(trial, prof, report=state)
            if (score[1] < quality[1] and score[2] <= quality[2]
                    and _link_keys(trial, prof.name, state) == keys):
                better = trial, state, score
                break
        if better is None:
            break
        table, report, quality = better
        failed.clear()
        if not quality[1]:
            break
    return table


HOOK = 0.05     # printed cm a line may run back before it turns into a top or bottom port


def _hooks(geom, keys):
    """{line index: path} of the lines that run past the top or bottom port they end in and turn
    back into it (a gain straight under the junction it feeds: right, up, back left, up)."""
    hooked = {}
    for k, path in enumerate(geom.paths):
        if not keys[k] or not path or len(path) < 4 or abs(path[-1][0] - path[-2][0]) > 1e-3:
            continue        # not ending in a vertical run (via points are rounded): not a top or bottom port
        run = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in zip(path, path[1:]))
        direct = abs(path[0][0] - path[-1][0]) + abs(path[0][1] - path[-1][1])
        if (run - direct) * geom.s > HOOK:
            hooked[k] = path
    return hooked


UNHOOK_CLEAR = 0.3   # printed cm a slid branch keeps from other blocks and their text
UNHOOK_DROP = 2.0    # printed cm a slid branch may also step away from the port it feeds


def _drop(geom, part, dx, down):
    """How far (units) a branch slid ``dx`` along its row must also step away from the port it
    feeds (``down``: it hangs under a bottom port) to clear every other block and its text by
    UNHOOK_CLEAR: 0 when it already does, None past UNHOOK_DROP."""
    from ..geometry import Box
    from .check import footprint
    s = geom.s

    def boxes(ids):
        return ([footprint(geom, bid) for bid in ids if bid in geom.bodies]
                + [label.box for label in geom.labels if label.owner.split()[0] in ids])
    mine = boxes(part)
    top, bottom = max(b.y1 for b in mine), min(b.y0 for b in mine)
    # what stands wholly on the port's side of the branch (the junction it feeds) only gets farther
    others = [o for o in boxes(set(geom.bodies) - set(part)) if (o.y0 < top if down else o.y1 > bottom)]
    dy = 0.0
    while abs(dy) <= UNHOOK_DROP:
        moved = [Box(b.x0 + dx * s, b.y0 + dy, b.x1 + dx * s, b.y1 + dy) for b in mine]
        hit = [o for o in others if any(m.overlaps(o, UNHOOK_CLEAR) for m in moved)]
        if not hit:
            return dy / s
        step = (min(o.y0 for o in hit) - UNHOOK_CLEAR - top) if down else (max(o.y1 for o in hit) + UNHOOK_CLEAR - bottom)
        if (step >= dy) if down else (step <= dy):
            return None
        dy = step
    return None


def _hooked(table, prof):
    from .check import check
    report = check(table, prof)
    return bool(_hooks(report.geometry, _link_keys(table, prof.name, report)))


def _unhook(table, prof):
    """Slide a side branch along its row where its line runs past the top or bottom port it
    feeds and turns back into it.

    A feedback gain that stands straight under its junction (layered_place puts a feeder of a top
    or bottom port in that port's column, so a sensor line drops straight in) leaves from its right
    side: its line runs right, up, back left and up into the port (a 12-08 figure, weekly calls
    101-127's -0.06 and 10^-6 gains).  The branch (a tag and its gain, _branch_units) moves left
    until its line leaves a lead before the port and turns once, and down (up, over a top port) as
    far as the blocks it would reach on its row need (_drop); only that line is rerouted.  Kept
    when the drawing checks, with no more crossings, detours or close runs, and the same
    connections."""
    from .check import AUTO_ROUTE_MIN_RUN, BLOCK_CLEARANCE, check
    if table.get('algorithm'):
        return table
    report = check(table, prof)
    if report.errors:
        return table
    keys = _link_keys(table, prof.name, report)
    hooked = _hooks(report.geometry, keys)
    if not hooked:
        return table
    quality = route_quality(table, prof, report=report)
    for i, part in _branch_units(table, keys, report.diagram):
        path = _hooks(report.geometry, keys).get(i)
        if path is None:
            continue
        out = (path[1][0] > path[0][0]) - (path[1][0] < path[0][0])     # +1: leaves to the right
        lead = (AUTO_ROUTE_MIN_RUN + BLOCK_CLEARANCE / 2) / report.geometry.s
        dx = path[-1][0] - path[0][0] - out * lead
        if not out or dx * out >= 0:
            continue        # runs back for another reason than standing past the port
        dy = _drop(report.geometry, part, dx, path[-1][1] > path[-2][1])
        if dy is None:
            continue
        trial = _moved(table, {i: (part, dx, dy)}, keys, report, prof)
        if trial is None:
            continue
        state = check(trial, prof)
        if state.errors or layout_issues(state, prof) or _caption_hits(state):
            continue
        score = route_quality(trial, prof, report=state)
        if score[:3] <= quality[:3] and score < quality and _link_keys(trial, prof.name, state) == keys:
            table, report, quality = trial, state, score
    return table


FANOUT_STUB = 0.5   # printed cm of line a signal leaves with when its name stands for the wire
FANOUT_LEAD = 0.4   # printed cm of line between a net label tag and the side port it feeds


def _label_fanouts(table, prof):
    """Draw one signal that goes into the side ports of several blocks as a net label where its
    wires cross other lines.

    An enable or a clock fed from above or below into blocks in different rows runs a trunk across
    every forward row between them (owner 2026-12-07: EN into three PWM blocks, weekly call 101's
    e_b down to two PWM blocks). A paper names such a signal once where it leaves and again at
    each block it enters: here a short stub carrying the line's own label leaves the source, and a
    tag with that name, reading the source (``reads``, as cut_at_net_labels draws it), sits right
    above or below each side port, or beside it with one bend where a block is in the way. Kept
    when the drawing checks, the crossings drop, lines do not run closer, and every port still
    reads the same source."""
    from .check import _on_path, check
    if table.get('algorithm'):
        return table
    report = check(table, prof)
    quality = route_quality(table, prof, report=report, count_detours=False)
    if report.errors or not quality[1]:
        return table
    keys = _link_keys(table, prof.name, report)
    geom, dia = report.geometry, report.diagram
    original_ids = {b.id for b in dia.blocks}
    sources_by_name = defaultdict(set)
    for b in table['blocks']:
        if b.get('reads') and b.get('text'):
            sources_by_name[b['text']].add(b['reads'])
    groups = defaultdict(list)
    for i, key in enumerate(keys):
        link = table['links'][i]
        if link.get('label'):
            start = key[0] if key else link['from']
            sources_by_name[link['label']].add(start if isinstance(start, str) else None)
        if key and key[1] and not table['links'][i].get('open'):
            bid, port, _ = _end(key[1])
            if dia.block(bid).port_side(port) in ('n', 's'):
                groups[key[0]].append(i)
    for source, side in sorted(groups.items(), key=lambda g: (-len(g[1]), g[0])):
        names = {table['links'][i]['label'] for i in side if table['links'][i].get('label')}
        paths = geom.paths
        if (len(side) < 2 or len(names) != 1 or '.' not in source
                or not all(paths[i] and len(paths[i]) > 1 for i in side)):
            continue
        name, = names
        if sources_by_name[name] != {source}:
            continue
        gone = set(side)
        # a line that stays but starts on a removed wire would hang in the air
        if any(i not in gone and paths[i] and any(_on_path(paths[i][0], paths[j]) for j in gone)
               and not any(_on_path(paths[i][0], paths[j]) for j in range(len(paths))
                           if j not in gone and j != i and paths[j]) for i in range(len(paths))):
            continue
        # where the removed wires start: a port, or a point on a wire that stays
        roots = {}
        for i in side:
            if any(j != i and _on_path(paths[i][0], paths[j]) for j in gone):
                continue
            (x, y), (u, v) = paths[i][0], paths[i][1]
            start = table['links'][i]['from']
            roots.setdefault(tuple(start) if isinstance(start, list) else start,
                             (x, y, ((u > x) - (u < x), (v > y) - (v < y))))
        if not roots:
            continue
        spot = dict.fromkeys(side, 0)
        for _ in range(2 * len(side) + 1):
            trial = _netted(table, side, source, name, roots, geom, dia, prof, spot)
            state = check(trial, prof)
            # a tag on a block or a line: put it beside the port, right, then left
            stuck = [i for i in side if spot[i] < 2 and any(f"{_net_id(trial, i)}" in e for e in state.errors)]
            if not stuck:
                break
            spot[stuck[0]] += 1
        if state.errors or layout_issues(state, prof):
            continue
        score = route_quality(trial, prof, report=state, count_detours=False)
        # Only replace tags created here. Existing tags are already endpoints in keys.
        reads = {b['id']: b['reads'] for b in trial['blocks'] if b['id'] not in original_ids}
        after = [(reads.get(k[0].split('.', 1)[0], k[0]), k[1]) if k else k
                 for k in _link_keys(trial, prof.name, state)[:len(keys)]]
        if score[1] < quality[1] and score[2] <= quality[2] and after == keys:
            table, report, quality = trial, state, score
            geom, dia = report.geometry, report.diagram
            if not quality[1]:
                break
    return table


def _end(ref):
    from .ai_structure import endpoint
    return endpoint(ref)


def _net_id(table, i):
    """The tag feeding link i (made by _netted)."""
    start = table['links'][i]['from']
    return start.split('.', 1)[0] if isinstance(start, str) else None


def _netted(table, side, source, name, roots, geom, dia, prof, spot):
    """The drawing with the lines ``side`` replaced by tags named ``name`` reading ``source`` and a
    stub leaving each root; spot[i] places link i's tag above (or below) its port, 1 right of it,
    2 left of it."""
    from copy import deepcopy
    from ..geometry import font_of
    from .check import AUTO_ROUTE_MIN_RUN, TEXT_PAD, TEXT_PAD_Y, text_box_size
    scale = geom.s
    w, h = text_box_size(name, font_of(None, prof), None)
    # a little over what the text needs: the tags may shrink the drawing a little
    size = [round(max(_net_width(name), 1.05 * (w + 2 * TEXT_PAD) / scale), 2),
            round(max(0.6, 1.05 * (h + 2 * TEXT_PAD_Y) / scale), 2)]
    lead = max(FANOUT_LEAD, AUTO_ROUTE_MIN_RUN + 0.05) / scale
    trial = deepcopy(table)
    links = trial['links']
    ids = {b['id'] for b in trial['blocks']}
    for i in side:
        (px, py), dst = geom.paths[i][-1], links[i]['to']
        bid, port, _ = _end(dst)
        sign = 1 if dia.block(bid).port_side(port) == 'n' else -1
        tid, k = f"{bid}_net", 1
        while tid in ids:
            k += 1
            tid = f"{bid}_net{k}"
        ids.add(tid)
        if spot[i] == 0:
            at, out, via = [px, py + sign * (lead + size[1] / 2)], 's' if sign > 0 else 'n', None
        else:
            right = 1 if spot[i] == 1 else -1
            y = py + sign * max(lead, size[1] / 2 + 0.1 / scale)
            at, out, via = [px + right * (lead + size[0] / 2), y], 'w' if right > 0 else 'e', [[round(px, 6), round(y, 6)]]
        trial['blocks'].append({'id': tid, 'type': 'tag', 'text': name, 'style': 'plain', 'reads': source,
                                'size': size, 'at': [round(at[0], 6), round(at[1], 6)]})
        # Keep the receiving link's name, arrow, signal width and other attributes.
        link = links[i]
        link['from'] = f"{tid}.{out}"
        for field in ('via', 'label', 'label_at', 'label_pos', 'label_gap'):
            link.pop(field, None)
        if via:
            link['via'] = via
    stub = FANOUT_STUB / scale
    for k, (start, (x, y, (dx, dy))) in enumerate(roots.items()):
        links.append({'from': list(start) if isinstance(start, tuple) else start,
                      'to': [round(x + dx * stub, 6), round(y + dy * stub, 6)], 'open': True,
                      **({'label': name, 'label_at': 0.6, 'label_pos': 'right' if dx == 0 else 'above'}
                         if k == 0 else {})})
    place_link_labels(trial, prof)
    return trial


def candidate(raw, profile='double', mode='layout'):
    """Return a checked candidate, without saving or mutating the source table."""
    from copy import deepcopy
    from .ai_structure import compile_structure, to_structure, StructureError
    from .check import check
    from ..profiles import get_profile
    if mode not in ('layout', 'routes'):
        raise ValueError('整理方式须为 layout 或 routes')
    if not raw.get('blocks'):
        raise ValueError('当前没有可整理的方块')
    structure = to_structure(raw, profile)
    failures = []
    for spacing in (LAYOUT_SPACING if mode == 'layout' else (1.0,)):
        try:
            result = compile_structure(structure, deepcopy(raw), profile,
                                       arrange=mode == 'layout', reroute=True, spacing=spacing)
            if 'control_ai' not in raw:
                result.pop('control_ai', None)
            else:
                result['control_ai'] = deepcopy(raw['control_ai'])
            prof = get_profile(profile)
            rep = check(result, prof)
            issues = layout_issues(rep, prof) if mode == 'layout' else list(rep.errors) + wire_gap_issues(rep, prof)
            if issues:
                failures = list(issues)
                continue
            before, after = to_structure(raw, profile), to_structure(result, profile)
            def signature(s):
                s = deepcopy(s)
                s['blocks'] = sorted(s['blocks'], key=lambda b: b['id'])
                for link in s['links']:
                    link.pop('label_pos', None)
                    link.pop('label_gap', None)
                s['links'] = sorted(s['links'], key=lambda l: (l['from'], l['to']))
                return s
            if signature(before) != signature(after):
                raise ValueError('整理结果改变了控制语义；当前图保持原样')
            return _shorten_tag_leads(result, prof, rep) if mode == 'layout' else result
        except StructureError as exc:
            failures = [str(exc)]
    raise ValueError('无法完成整理；当前图保持原样：' + '; '.join(failures))


def _on_polyline(point, corners):
    """True when point is a corner of, or lies on, the axis-parallel polyline."""
    px, py = point
    for (x0, y0), (x1, y1) in zip(corners, corners[1:]):
        if min(x0, x1) - 1e-6 <= px <= max(x0, x1) + 1e-6 and min(y0, y1) - 1e-6 <= py <= max(y0, y1) + 1e-6 \
                and abs((x1 - x0) * (py - y0) - (y1 - y0) * (px - x0)) < 1e-6:
            return True
    return any(abs(px - x) < 1e-6 and abs(py - y) < 1e-6 for x, y in corners)


def loose_structure(raw):
    """The signal graph of a control table whose drawing does not check.

    Coordinates are ignored: each link names its ports (block.side), a branch may start
    at a corner of another link, and an open stub may end at a bare point.  Returns
    (structure, output labels {block: link fields}, problems)."""
    from copy import deepcopy
    from .ai_structure import BLOCK_FIELDS, REF
    from .model import LINK_MEANING
    blocks = raw.get('blocks') or []
    kinds = {b.get('id'): b.get('type') for b in blocks if isinstance(b, dict)}
    links = [l for l in raw.get('links') or [] if isinstance(l, dict)]
    problems = []

    def port(value):
        match = REF.fullmatch(value) if isinstance(value, str) else None
        return value if match and match[1] in kinds else None

    def end_run(ref, corner, point, leaving):
        """point on the straight run between a port (block.side) and its nearest corner:
        a line leaving east runs from the port to a corner further east, and so on."""
        if not isinstance(corner, list) or len(corner) != 2:
            return False
        match = REF.fullmatch(ref)
        # Named switch contacts have no fixed side. Their actual wire was checked by drawn().
        if kinds[match[1]] == 'switch':
            return False
        side = match[2]
        (px, py), (cx, cy) = point, corner
        # Direction from the corner back toward the port.
        toward = {'e': (-1, 0), 'w': (1, 0), 'n': (0, -1), 's': (0, 1)}.get(side)
        if toward is None:
            return False
        if not leaving:
            toward = (-toward[0], -toward[1])
        if toward[0]:
            return abs(py - cy) < 1e-6 and (px - cx) * toward[0] > 0
        return abs(px - cx) < 1e-6 and (py - cy) * toward[1] > 0

    paths = None

    def drawn(j, point):
        """Fallback: the checked geometry, when that link itself is drawn correctly."""
        nonlocal paths
        if paths is None:
            try:
                from .check import _on_path, check
                from ..profiles import get_profile
                paths = (check(raw, get_profile(raw.get('profile') or 'ieee-double')).geometry.paths, _on_path)
            except Exception:  # noqa: BLE001 - an unreadable drawing just has no geometry to offer
                paths = ([], None)
        found, on_path = paths
        return j < len(found) and bool(found[j]) and on_path(tuple(point), found[j])

    def source(i, seen):
        link = links[i]
        if port(link.get('from')):
            return link['from']
        start = link.get('from')
        if not (isinstance(start, list) and len(start) == 2):
            return None
        for j, other in enumerate(links):
            if j in seen or j == i:
                continue
            via = [p for p in other.get('via') or [] if isinstance(p, list) and len(p) == 2]
            corners = [p for p in [other.get('from'), *via, other.get('to')] if isinstance(p, list) and len(p) == 2]
            first = (via or [other.get('to')])[0]
            last = (via or [other.get('from')])[-1]
            # The run from a port to an open stub's end is short; a far point on that line
            # belongs to some other link.
            near = not (other.get('open') and first is other.get('to')) or \
                abs(start[0] - first[0]) + abs(start[1] - first[1]) <= 2.0
            if (_on_polyline(start, corners) or drawn(j, start)
                    or (near and port(other.get('from')) and end_run(other['from'], first, start, True))
                    or (port(other.get('to')) and end_run(other['to'], last, start, False))):
                found = source(j, seen | {i})
                if found:
                    return found
        return None

    result, stubs = [], {}
    for i, link in enumerate(links):
        src, dst = source(i, set()), port(link.get('to'))
        fields = {k: deepcopy(link[k]) for k in ('label', 'color', 'dash', *LINK_MEANING) if k in link}
        if src and dst:
            result.append({'from': src, 'to': dst, **fields})
        elif src and link.get('open'):
            stubs.setdefault(src, {k: deepcopy(link[k]) for k in ('label', 'label_at', 'label_pos', *LINK_MEANING)
                                   if k in link})
        else:
            what = f"links[{i}]（{link.get('from')!r} → {link.get('to')!r}）"
            problems.append(what + ("：终点不是 方块.端口" if src else
                                    "：起点不是 方块.端口，也不在另一条连线的拐点或线段上"))
    incoming = {l['to'].split('.')[0] for l in result}
    outgoing = {l['from'].split('.')[0] for l in result}
    loop = raw.get('loop') if isinstance(raw.get('loop'), dict) else {}
    items = []
    for block in blocks:
        item = {k: deepcopy(v) for k, v in block.items() if k in BLOCK_FIELDS}
        if block.get('type') == 'switch':
            item['throws'] = list(block.get('throws', {}))
        if block.get('id') in loop.get('tf', {}):
            item['tf'] = deepcopy(loop['tf'][block['id']])
        items.append(item)
    structure = {
        'name': raw.get('name', 'control'), 'title': raw.get('title', ''), 'blocks': items, 'texts': [],
        'links': result, 'regions': [],
        'inputs': sorted(b for b in kinds if b not in incoming and b in outgoing),
        # Output stubs are drawn by rearrange from the ports they leave; listing their blocks
        # as outputs would add a second, unlabelled stub.
        'outputs': sorted(b for b in kinds if b in incoming and b not in outgoing
                          and not any(ref.split('.')[0] == b for ref in stubs)),
        'stateful': [], 'dynamic_links': [],
        **{key: deepcopy(raw[key]) for key in ('loop', 'code', 'circuit') if key in raw}}
    stubbed = {ref.split('.')[0] for ref in stubs}
    unlinked = sorted(b for b in kinds if b not in incoming and b not in outgoing and b not in stubbed)
    if unlinked:
        problems.append('没有任何连线的方块：' + '、'.join(unlinked))
    return structure, stubs, problems


def _link_keys(table, profile, report=None):
    """(source, destination) of each link of a drawing that checks; None for a stub."""
    from .ai_structure import REF
    from .check import _on_path, check, on_boundary
    from ..profiles import get_profile
    if report is None:
        report = check(table, get_profile(profile))
    dia, geom = report.diagram, report.geometry

    def ref(end, point):
        if end.block is not None:
            return end.block + '.' + end.port + (f'{end.offset:+g}' if end.offset else '')
        for block in dia.blocks:
            side = on_boundary(block, point, geom.s)
            if side:
                return block.id + '.' + side
        return None

    def source(i, seen):
        path = geom.paths[i]
        if not path:
            return None
        direct = ref(dia.links[i].start, path[0])
        if direct:
            return direct
        for j, other in enumerate(geom.paths):
            if j != i and j not in seen and other and _on_path(path[0], other):
                found = source(j, seen | {i})
                if found:
                    return found
        return None

    keys = []
    for i, (link, path) in enumerate(zip(dia.links, geom.paths)):
        dst = ref(link.end, path[-1]) if path else None
        src = source(i, set())
        keys.append((src, dst) if src and dst and REF.fullmatch(dst) else None)
    return keys


def _keep_link_order(out, order, profile):
    """Order links as the source table did: a sum adds its inputs in link order, so the
    simulated expression stays word for word the same."""
    from .ai_structure import endpoint

    def port(ref):
        bid, side, offset = endpoint(ref)
        return bid + '.' + side + (f'{offset:+g}' if offset else '')

    rank = {tuple(map(port, key)) if key else None: i for i, key in reversed(list(enumerate(order)))}
    keys = _link_keys(out, profile)
    indexed = sorted(range(len(out['links'])),
                     key=lambda i: (rank.get(keys[i], len(order)), i))
    out['links'] = [out['links'][i] for i in indexed]
    return out


def rearrange(raw, profile='ieee-double'):
    """Place every block and route every link of a control table automatically.

    The signal graph is read from the links' port names (loose_structure), so authored
    geometry may be broken (links through blocks, overlapping blocks, diagonal links),
    and laid out from scratch: rows and columns by layered_place, or the editor's
    placement when that does not check.  A branch that only the drawn geometry can
    resolve falls back to the editor's tidy of the drawing (candidate).
    Simulation fields (functions, code, loop, circuit) are kept as they are.
    Returns (table, how): how is "rebuilt" or "tidy"."""
    from copy import deepcopy
    from .ai_structure import StructureError, compile_structure, endpoint
    from .check import check
    from ..profiles import get_profile
    structure, stubs, problems = loose_structure(raw)
    renamed = _widen_tag_ports(structure, raw) if not problems else {}
    if not problems:
        _face_tags(structure, raw)
    order = [(link['from'], link['to']) for link in structure['links']]
    if problems:
        try:
            order = _link_keys(raw, profile)
            return _keep_link_order(candidate(raw, profile, 'layout'), order, profile), 'tidy'
        except (ValueError, KeyError, TypeError, IndexError):
            pass
        raise ValueError('自动排布需要每条连线都写成 方块.端口 → 方块.端口（分支可以从同一个端口再连一条），'
                         '当前图有：' + '；'.join(problems))
    blocks = []
    for block in raw.get('blocks') or []:
        block = deepcopy(block)
        # Room on each side for the authored port offsets, e.g. two inputs on one MIN.
        size = list(block.get('size') or [])
        for link in structure['links']:
            for ref in (link['from'], link['to']):
                bid, side, offset = endpoint(ref)
                if bid == block.get('id') and offset and len(size) == 2:
                    axis = 1 if side in ('w', 'e') else 0
                    size[axis] = max(size[axis], 2 * abs(offset) + 0.3)
        if size:
            block['size'] = size
        block.setdefault('at', [0, 0])
        blocks.append(block)
    base = {k: deepcopy(v) for k, v in raw.items() if k not in ('blocks', 'links', 'regions', 'texts', 'control_ai')}
    if renamed:
        widened = defaultdict(dict)
        for old, new in renamed.items():
            bid, side, offset = endpoint(old)
            widened[bid][side, offset] = new.split('.', 1)[1]
        for block in structure['blocks']:
            bid = block['id']
            if bid in widened:
                _remap_inputs(block, (base.get('functions') or {}).get(bid), widened[bid])
    base.update(kind='control', blocks=blocks, links=[], regions=[], texts=[])
    failures, passed, passed_spacing = [], [], None
    prof = get_profile(profile)
    trials = [(spacing, None) for spacing in LAYOUT_SPACING]
    if not any(b.get('type') == 'switch' for b in blocks):
        # Feeders straight above/below the port they feed, or one column before it.
        trials = [(spacing, straight) for spacing in LAYOUT_SPACING for straight in (True, False)] + trials
    too_wide = {}       # layered variant -> the smallest spacing whose drawing was too wide
    rescued = []        # placements that checked once a line moved out of a block's 2 mm
    crowded = []        # the last layered drawing failed only where a block's text reaches its neighbour or its port
    led = [bid for bid, side, _ in map(endpoint, stubs) if side == 'e']
    drawn = set()       # layered placements already routed: no feeder over or under a port, the two are one

    def attempts():
        """(spacing, layered variant, apart) in turn; ``apart`` (layered_place) only for a layered
        drawing that fails on nothing but the text under or over a block reaching its neighbour, or
        once the best drawing without it still crosses, detours or runs lines too close, or runs a line
        back into a top or bottom port that sliding its branch (_unhook) does not straighten."""
        done = set()
        for spacing, layered in trials:
            if passed and (layered is None or spacing != passed_spacing):
                break   # both layered variants tried at the first spacing that checks
            crowded.clear()
            yield spacing, layered, None
            if crowded:
                # The columns move apart at the same spacing.  Without this one wide caption (a rate
                # limit's "+1900/s, -10^6/s") turned every layered drawing down, and the figure fell
                # back to place(), its side chains on the far left (12-23 SEPIC)
                done.add((spacing, layered))
                yield spacing, layered, []
        if passed_spacing is not None and any(layered is not None for _, layered in trials):
            best = min(passed + rescued, key=lambda table: route_quality(table, prof))
            if route_quality(best, prof)[:3] != (0, 0, 0) or _hooked(_unhook(best, prof), prof):
                for layered in (True, False):
                    if (passed_spacing, layered) not in done:
                        yield passed_spacing, layered, []
    for spacing, layered, apart in attempts():
        if spacing >= too_wide.get(layered, float('inf')) - 1e-9:
            continue    # wider gaps only make a drawing that was too wide wider
        try:
            # inputs turned toward their signals (orient_inputs): the source table's link order by new names
            turned = {}
            # each placement gives AND/OR/MIN/MAX and select inputs to ports by its own rows (_turn_feeder, _turn_selects)
            traded = {}

            def moved_port(ref, traded=traded, turned=turned):
                """A port of the source table by its name in this trial (_turn_feeder, then orient_inputs)."""
                ref = traded.get(ref, ref)
                return turned.get(ref, ref)
            if layered is not None:
                placed = deepcopy(structure)
                rows = {**base, 'blocks': _layered_blocks(base, placed, prof, spacing, layered, traded, apart, led)}
                if apart == []:
                    continue    # no text reaches a neighbour: the same drawing as without
                placement = json.dumps([spacing, rows['blocks'], placed['links'], traded], sort_keys=True, default=str)
                if placement in drawn:
                    continue    # straight or not places every block alike: the same drawing again
                drawn.add(placement)
                if traded:
                    rows['functions'] = deepcopy(base.get('functions') or {})
                    _follow_trades(rows['blocks'], rows['functions'], traded)
                    _follow_trades(placed['blocks'], {}, traded)      # the pin names compile_structure prints
                out = compile_structure(placed, rows, profile, reroute=True, spacing=spacing, orient=turned)
            else:
                out = compile_structure(structure, base, profile, arrange=True, reroute=True, spacing=spacing,
                                        orient=turned)
            out.pop('control_ai', None)
            _add_stubs(out, stubs, prof)
            if any(link.get('label') for link in out['links']):
                place_link_labels(out, prof)
        except (StructureError, ValueError, KeyError) as exc:
            failures = [str(exc)]
            if getattr(exc, 'code', None) == 'control-layout' and '超过当前栏宽' in str(exc):
                too_wide[layered] = min(spacing, too_wide.get(layered, float('inf')))
            if layered is not None and apart is None and getattr(exc, 'blocked_text', False):
                crowded.append(spacing)
            continue
        report = check(out, prof)
        issues = layout_issues(report, prof)
        if all(CLEARANCE.fullmatch(str(issue)) for issue in issues) and (issues or _caption_hits(report)):
            # a line a little too close beside a block, or through the text under one (printed
            # larger than the router saw it), moves out of its 2 mm (out of the text), as for a
            # figure printed a few per cent smaller
            nudged = deepcopy(out)
            if _nudge_gaps(nudged, prof, texts=True):
                if issues:
                    if not layout_issues(check(nudged, prof), prof):
                        ordered = _keep_link_order(nudged, [(moved_port(a), moved_port(b)) for a, b in order],
                                                   profile)
                        tagged = _label_fanouts(ordered, prof)
                        state = check(tagged, prof)
                        # A corrected, fully clear drawing qualifies at this spacing just like
                        # an initially clear one. Still compare both orientations at this spacing.
                        if (not layout_issues(state, prof) and not _caption_hits(state)
                                and route_quality(tagged, prof, report=state)[:3] == (0, 0, 0)):
                            passed.append(tagged)
                            passed_spacing = spacing
                        else:
                            rescued.append(ordered)
                    failures = list(issues)
                    continue
                out = nudged
        if issues:
            failures = list(issues)
            if any(_too_wide(issue) for issue in issues):
                too_wide[layered] = min(spacing, too_wide.get(layered, float('inf')))
            elif layered is not None and apart is None and all(CROWDED.fullmatch(str(issue)) for issue in issues):
                crowded.append(spacing)
            continue
        passed.append(_keep_link_order(out, [(moved_port(a), moved_port(b)) for a, b in order], profile))
        passed_spacing = spacing
    passed += rescued
    if passed:
        # Fewest crossings and bends among the spacings that check.
        best = min(passed, key=lambda table: route_quality(table, prof))
        best = _shorten_tag_leads(_label_fanouts(_unhook(_swap_branches(best, prof), prof), prof), prof)
        # What still turns back or steps after that is straightened line by line (line_review.tidy): _unhook slides
        # only a branch that hangs on one line, and a selector or a latch under the port it feeds hangs on several.
        from .line_review import tidy
        return tidy(best, prof)[0], 'rebuilt'
    raise ValueError('自动排布没有通过检查；当前图保持原样：' + '; '.join(map(str, failures[:5])))


CLEARANCE = re.compile(r'links\[(\d+)\]: less than 2 mm of clearance to block (\S+)')
# text under or over a block reaching the next block or its text (check._overlaps)
CROWDED = re.compile(r'text .* \(\S+ label\) overlaps block \S+|texts .* and .* overlap', re.DOTALL)


def _too_wide(issue):
    return str(issue).startswith('too wide for ') or (str(issue).startswith('figure is ')
                                                        and 'wider than the' in str(issue))


TAG_PORT_PITCH = 0.9    # two tags fed level into one side need this much between ports


def _widen_tag_ports(structure, raw):
    """Space the ports of one side that two or more tags feed (the inputs of a MIN) far
    enough apart for the tags to stand level with them, so their lines run straight.
    Port offsets are drawing only; the signal graph and the netlist do not change."""
    from .ai_structure import endpoint
    kinds = {b.get('id'): b.get('type') for b in raw.get('blocks') or []}
    sides, renamed = defaultdict(list), {}
    for i, link in enumerate(structure['links']):
        src, (dst, side, offset) = endpoint(link['from'])[0], endpoint(link['to'])
        if kinds.get(src) == 'tag' and side in ('w', 'e') and kinds.get(dst) not in ('sum', 'switch', 'compare'):
            sides[(dst, side)].append((offset, i))
    for (dst, side), members in sides.items():
        offsets = sorted(offset for offset, _ in members)
        gaps = [b - a for a, b in zip(offsets, offsets[1:])]
        if len(members) < 2 or not gaps or min(gaps) <= 0 or min(gaps) >= TAG_PORT_PITCH:
            continue
        factor = TAG_PORT_PITCH / min(gaps)
        middle = (offsets[0] + offsets[-1]) / 2
        for offset, i in members:
            new = round(middle + (offset - middle) * factor, 4)
            old = structure['links'][i]['to']
            structure['links'][i]['to'] = renamed[old] = f"{dst}.{side}{new:+g}" if new else f"{dst}.{side}"
    return renamed


def _face_tags(structure, raw):
    """Let a tag that feeds one top or bottom port leave from the side that faces it.

    Such a tag stands straight over or under its port (layered_place), and most say so (a
    feedback leaves from its top, up into the junction).  The second and third current of a sum
    left from their right side: that line ran right, down and back into the port, and where the
    rows stood close it had no way in at all, so the whole layered drawing failed (12-23 SEPIC).
    Where a tag's line leaves is drawing only, like the port offsets above."""
    from .ai_structure import endpoint
    tags = {b.get('id') for b in raw.get('blocks') or [] if b.get('type') == 'tag'}
    uses = defaultdict(int)
    for link in structure['links']:
        for ref in (link['from'], link['to']):
            uses[endpoint(ref)[0]] += 1
    for link in structure['links']:
        (src, side, _), (_, port, _) = endpoint(link['from']), endpoint(link['to'])
        if src in tags and uses[src] == 1 and side in ('w', 'e') and port in ('n', 's'):
            link['from'] = f"{src}.{'s' if port == 'n' else 'n'}"


def _open_reach(start, face, reach, least, lines, pitch):
    """How far (units) an open lead leaves ``start`` along ``face``: ``reach``, or less where it would run
    into another signal's line (``lines``: paths): it ends ``pitch`` before it, as an open end on a line
    reads as a joint.  Never less than ``least``: a crossing is then the lesser evil, and is counted."""
    along = 0 if face[0] else 1
    for path in lines:
        for a, b in zip(path, path[1:]):
            if abs(a[along] - b[along]) > 1e-6:
                continue        # runs alongside, not across
            ahead = (a[along] - start[along]) * face[along]
            low, high = sorted((a[1 - along], b[1 - along]))
            if ahead > 1e-6 and low - pitch < start[1 - along] < high + pitch and least <= ahead - pitch < reach:
                reach = ahead - pitch
    return reach


def _add_stubs(table, stubs, prof):
    """Draw each output stub from the port it leaves, straight out, with its own label."""
    from .ai_structure import BLOCK_GAP, endpoint
    from .check import SIDE_DIR, check, port_point, wire_pitch
    from .model import parse
    if not stubs:
        return
    wired = {**table, 'links': [l for l in table['links'] if not l.get('open')]}
    report = check(wired, prof)
    scale = report.geometry.s
    # (without its open lead a piece may not check: a junction no line leaves; its lines are known all the same)
    signals = [(key, path) for key, path in zip(_link_keys(wired, prof.name, report), report.geometry.paths)
               if key and path]
    diagram = parse(table)
    for ref, fields in stubs.items():
        bid, side, offset = endpoint(ref)
        x, y = port_point(diagram.block(bid), side, offset, scale)
        block = next(b for b in table['blocks'] if b['id'] == bid)
        dx, dy = SIDE_DIR[block.get('port_sides', {}).get(side, side)]
        reach, turned = BLOCK_GAP, 0.0
        others = [path for key, path in signals if key[0] != ref]
        # Other signals leaving the same port branch off the stub where they turn.
        for link in table['links']:
            via = link.get('via') or []
            if link.get('from') != ref or not via:
                continue
            cx, cy = via[0]
            run = (cx - x) * dx + (cy - y) * dy
            if run > 0 and abs((cx - x) * dy - (cy - y) * dx) < 1e-6:
                link['from'], link['via'] = [cx, cy], via[1:]
                if not link['via']:
                    link.pop('via')
                reach, turned = max(reach, run + BLOCK_GAP * .6), max(turned, run)
        straight = [l['to'] for l in table['links'] if l.get('from') == ref and not l.get('via')
                    and not l.get('open')]
        if straight:
            # The port also feeds a block straight ahead (a logic level that switches a contactor
            # and starts a timer): the stub branches off that line and turns up, so the two do not
            # run on top of each other.  In a compact drawing (LAYOUT_SPACING 0.8) it leaves half way,
            # not next to the block ahead.
            out = BLOCK_GAP * .4
            for to in straight:
                if isinstance(to, str):
                    ahead, port, at = endpoint(to)
                    tx, ty = port_point(diagram.block(ahead), port, at, scale)
                    out = min(out, (abs(tx - x) + abs(ty - y)) / 2)
            bx, by = x + dx * out, y + dy * out
            nx, ny = (0., 1.) if dx else (1., 0.)
            out = _open_reach((bx, by), (nx, ny), BLOCK_GAP * .9, BLOCK_GAP * .5, others, wire_pitch(prof) / scale)
            table['links'].append({'from': [round(bx, 6), round(by, 6)],
                                   'to': [round(bx + nx * out, 6), round(by + ny * out, 6)],
                                   'open': True, **fields})
            continue
        reach = _open_reach((x, y), (dx, dy), reach, turned + BLOCK_GAP * .5, others, wire_pitch(prof) / scale)
        table['links'].append({'from': ref, 'to': [round(x + dx * reach, 6), round(y + dy * reach, 6)],
                               'open': True, **fields})


def _fit_text(blocks, prof, scale=1.0):
    """Grow boxes whose text does not fit at the page scale; placement keeps sizes as they are."""
    from ..geometry import font_of
    from .check import TEXT_PAD, TEXT_PAD_Y, text_box_size
    from .model import BOX_TYPES
    grown = False
    for block in blocks:
        if block.get('type', 'block') not in BOX_TYPES or not block.get('text'):
            continue
        w, h = text_box_size(block['text'], font_of(block.get('size_pt'), prof), block.get('font_weight', 'normal'))
        size = list(block.get('size') or [0, 0])
        need = [(w + 2 * TEXT_PAD) / scale + .1, (h + 2 * TEXT_PAD_Y) / scale + .1]
        if need[0] > size[0] + 1e-4 or need[1] > size[1] + 1e-4:
            block['size'] = [round(max(size[0], need[0]), 3), round(max(size[1], need[1]), 3)]
            grown = True
    return grown


def _layered_blocks(base, structure, prof, spacing, straight=True, moved=None, apart=None, leads=()):
    """Base blocks placed by layered_place, with boxes grown until their text fits at the page scale.
    ``apart``: as for layered_place, the blocks the last placement moved clear of text; ``leads``: as
    for layered_place."""
    from copy import deepcopy
    from .check import check
    blocks = deepcopy(base['blocks'])
    _fit_text(blocks, prof)
    # a grown box widens the drawing, which lowers the page scale, which grows the text: a wide box
    # (a timer's "接通 5 ms／关断 1 ms") takes a few more rounds to settle
    placed_at = None
    moved = {} if moved is None else moved
    authored = deepcopy(structure['links'])
    sides = {block['id']: block.get('port_sides') for block in blocks}

    def as_authored():
        """Every placement decides which inputs trade ports and which selects flip from the start."""
        structure['links'] = deepcopy(authored)
        moved.clear()
        for block in blocks:
            block.pop('port_sides', None)
            if sides[block['id']]:
                block['port_sides'] = dict(sides[block['id']])

    for _ in range(8):
        # each placement gives the inputs of an AND, OR, MIN or MAX to ports by its own rows: from
        # the authored ports every time, the last placement's ports left in structure
        as_authored()
        if apart is not None:
            apart.clear()
        layered_place(blocks, structure, prof, spacing, straight, scale=placed_at, functions=base.get('functions'),
                      moved=moved, apart=apart, leads=leads)
        scale = check({'kind': 'control', 'name': 'placement', 'blocks': blocks, 'links': []}, prof).geometry.s
        grown = _fit_text(blocks, prof, scale * .97)
        # text under a block that a fanned tag clears is as large as the page scale prints it
        if not grown and placed_at is not None and abs(placed_at / scale - 1) < .03:
            break
        placed_at = scale
        if not grown and apart is None and not _clears_text(blocks, structure):
            break       # columns that make room for text (apart) go by the size it prints at as well
    else:
        as_authored()
        if apart is not None:
            apart.clear()
        layered_place(blocks, structure, prof, spacing, straight, scale=placed_at, functions=base.get('functions'),
                      moved=moved, apart=apart, leads=leads)   # the last growth placed too
    return blocks


def _clears_text(blocks, structure):
    """Whether some block with text under or over it feeds the same block as a tag beside it
    (layered_place: the tag stands clear of that block and its text)."""
    from .ai_structure import endpoint
    labelled = {b['id'] for b in blocks if b.get('label')}
    tags = {b['id'] for b in blocks if b.get('type') == 'tag'}
    fed = defaultdict(set)
    for link in structure['links']:
        fed[endpoint(link['to'])[0]].add(endpoint(link['from'])[0])
    return any(sources & labelled and sources & tags for sources in fed.values())


def layered_place(blocks, structure, prof, spacing=1.0, straight=True, scale=None, functions=None, moved=None,
                  apart=None, leads=()):
    """Rows and columns for a signal graph read from port names (rearrange).

    The longest forward path is the main row.  Every other chain sits on the side its
    side port faces (a feeder into a bottom port below, a branch into a top port above),
    as close as it can without its connector running through another chain; chains
    that feed further to the left get the nearer rows.  A tag with a single top or
    bottom consumer sits directly above or below that port.  Columns are as late as
    their consumers allow, so a feeder ends just before the block it feeds.  ``scale``: the
    page scale the drawing last printed at, for the text a tag beside a block must clear.
    ``functions``: the table's, to tell an AND, OR, MIN or MAX, whose inputs may trade ports
    (_turn_feeder); the ports it moves are renamed in ``structure`` and listed in ``moved``.
    ``apart``: a list, to move columns clear of text wider than the gap before the next block of
    its row; the blocks moved for it are added to the list.  ``leads``: the blocks an open output
    lead leaves to the right, in the gap before the next block (_add_stubs)."""
    from copy import deepcopy
    from .ai_structure import endpoint
    from .check import geometry
    from .model import parse
    by_id = {b['id']: b for b in blocks}
    edges = [(endpoint(l['from']), endpoint(l['to'])) for l in structure['links']]
    succ, pred = defaultdict(list), defaultdict(list)
    for (src, _, _), (dst, port, offset) in edges:
        if src != dst:
            succ[src].append((dst, port, offset))
            pred[dst].append((src, port, offset))
    attached = {bid: succ[bid][0] for bid, b in by_id.items()
                if b['type'] == 'tag' and not pred[bid] and len(succ[bid]) == 1 and succ[bid][0][1] in ('n', 's')}
    # Tags feeding one side of a block at an offset (two inputs of a MIN) stand just left
    # of their port, at the port's own height.
    lone = {bid: succ[bid][0] for bid, b in by_id.items()
            if b['type'] == 'tag' and not pred[bid] and len(succ[bid]) == 1 and succ[bid][0][1] in ('w', 'e')}
    shared = defaultdict(int)
    for consumer, port, _ in lone.values():
        shared[(consumer, port)] += 1
    fanned = {bid: target for bid, target in lone.items() if target[2] or shared[target[:2]] > 1}
    attached.update(fanned)
    core = sorted(bid for bid in by_id if bid not in attached)
    # A line into the top or bottom of a block that reads two or more lines on its left (the
    # angle into a Park block, from the end of the phase-locked loop) does not set columns
    # either: that block stands in its own chain, and the angle line drops into it from
    # wherever the loop ends, as a feedback line does.
    west_in = defaultdict(int)
    for (src, _, _), (dst, port, _) in edges:
        if port == 'w' and src != dst and src not in attached:
            west_in[dst] += 1
    dropped = {(src, dst) for (src, _, _), (dst, port, _) in edges
               if port in ('n', 's') and src not in attached and west_in[dst] >= 2}
    # Feedback edges (DFS back edges) do not constrain columns.
    dag, state = defaultdict(list), {}

    def visit(node):
        state[node] = 1
        for nxt, _, _ in sorted(succ[node]):
            if nxt in attached or state.get(nxt) == 1 or (node, nxt) in dropped:
                continue
            if not state.get(nxt):
                visit(nxt)
            if nxt not in dag[node]:
                dag[node].append(nxt)
        state[node] = 2
    starts = [n for n in core if not any(p in by_id and p not in attached for p, _, _ in pred[n])]
    for node in starts + core:
        if not state.get(node):
            visit(node)
    parents = defaultdict(list)
    for node, children in dag.items():
        for child in children:
            parents[child].append(node)
    order, seen = [], set()

    def topo(node):
        if node in seen:
            return
        seen.add(node)
        for parent in parents[node]:
            topo(parent)
        order.append(node)
    for node in core:
        topo(node)
    column = {}
    for node in order:
        column[node] = max((column[p] + 1 for p in parents[node]), default=0)
    # As late as the consumers allow; a block feeding a top or bottom port stands right
    # above or below it, so its line drops straight in.
    vertical = {(src, dst) for (src, _, _), (dst, port, _) in edges if port in ('n', 's')}
    for node in reversed(order):
        if dag[node]:
            column[node] = min(column[c] - (0 if straight and (node, c) in vertical else 1) for c in dag[node])
    shift = min(column.values(), default=0)
    column = {n: c - shift for n, c in column.items()}
    # Chains: the longest remaining path along west/east ports, repeatedly.  A link into
    # a top or bottom port changes row, so it does not continue a chain.
    along = {(src, dst) for (src, _, _), (dst, port, _) in edges if port == 'w'}
    position = {bid: i for i, bid in enumerate(by_id)}
    chains, free = [], set(core)
    while free:
        best = {}
        for node in reversed(order):
            if node in free:
                nxt = [c for c in dag[node] if c in free and (node, c) in along]
                tail = max((best[c] for c in nxt), key=len, default=[])
                best[node] = [node] + tail
        # Equal chains keep the authored order (module 1 above module 2 ...).
        chain = max(best.values(), key=lambda c: (len(c), [-column[n] for n in c], -position[c[0]]))
        chains.append(chain)
        free -= set(chain)
    row = {}
    occupied = defaultdict(list)   # row -> [(c0, c1)], for the part being placed

    def fits(r, c0, c1):
        return all(c1 < a or c0 > b for a, b in occupied.get(r, ()))

    def claim(nodes, r):
        cols = [column[n] for n in nodes]
        occupied[r].append((min(cols), max(cols)))
        for n in nodes:
            row[n] = r

    def reserve(anchor, r, step, connectors):
        """The vertical lines from a placed chain to its anchor row keep their cells."""
        for between in range(anchor + step, r, step):
            for c in connectors:
                occupied[between].append((c, c))

    beside = {}     # fanned tag -> the block in its cell, which it clears above or below
    clear = {}      # such a block -> its extent with its own text

    def attach(node):
        for tag, (consumer, port, _) in sorted(attached.items()):
            if consumer != node or tag in row:
                continue
            if tag in fanned:
                column[tag] = column[consumer] + (-1 if port == 'w' else 1)
                row[tag] = row[consumer]
                occupied[row[tag]].append((column[tag], column[tag]))
                # the cell beside the port may hold a block of the consumer's own row (the
                # hysteresis feeding the middle input of an AND): the tag stands above or below it
                held = [n for n in row if n != tag and n not in attached and row[n] == row[tag]
                        and column[n] == column[tag]]
                if held:
                    beside[tag] = held[0]
                continue
            column[tag] = column[consumer]
            step = 1 if port == 's' else -1
            r = row[consumer] + step
            while not fits(r, column[tag], column[tag]):
                r += step
            claim([tag], r)
            reserve(row[consumer], r, step, [column[tag]])

    def side_of(chain):
        """(anchor row, step, connector columns) from the chain's links to placed blocks; the
        first top or bottom port decides the side."""
        members = set(chain)
        found, links_out = None, []
        for sides in (('n', 's'), ('w', 'e')):
            for node in chain:
                for dst, port, offset in succ[node]:
                    if dst in row and dst not in members:
                        if port in ('n', 's'):
                            links_out.append(column[dst])
                        if found is None and port in sides:
                            found = (row[dst], 1 if port == 's' or (port in 'we' and offset <= 0) else -1)
                for src, port, offset in pred[node]:
                    if src in row and src not in members:
                        if port in ('n', 's'):
                            links_out.append(column[node])
                        if found is None and port in sides:
                            found = (row[src], -1 if port == 's' or (port in 'we' and offset > 0) else 1)
        if found is None:
            return None
        # a chain feeding the bottom (top) ports of blocks in several rows (a Park block's d and q
        # into the d- and q-axis loops) cannot reach them all without crossing a row: it sits
        # below the lowest (above the highest) of them, its lines rising across the rows between,
        # instead of on the far side where every line would loop round its block
        rows_fed = {}
        for node in chain:
            for dst, port, _ in succ[node]:
                if dst in row and dst not in members and port in ('n', 's'):
                    rows_fed.setdefault(port, set()).add(row[dst])
        for port, rows_in in rows_fed.items():
            if len(rows_in) > 1 and len(rows_fed) == 1:
                found = (max(rows_in), 1) if port == 's' else (min(rows_in), -1)
        return found[0], found[1], sorted(set(links_out))

    def feeds_at(chain):
        """The leftmost placed column the chain feeds (or is fed from) through any port: a chain
        into the second of two MIN blocks in series feeds further right than one into the first,
        so it takes the farther row and its line rises past the nearer chain instead of across it."""
        members = set(chain)
        cols = [column[dst] for node in chain for dst, _, _ in succ[node] if dst in row and dst not in members]
        cols += [column[node] for node in chain for src, _, _ in pred[node] if src in row and src not in members]
        return min(cols, default=column[chain[0]])

    def target_row(anchor, step, connectors, c0, c1, need=()):
        """Nearest row on the port's side whose span is free and whose connectors cross no
        chain; else the same on the other side; else the nearest free row on the port's side.
        need: (row offset, column) cells the chain's own top and bottom tags take next to it."""
        far = len(by_id) + 2
        for direction in (step, -step):
            rows_out = [anchor + direction * k for k in range(1, far)]
            clear = [r for r in rows_out if fits(r, c0, c1) and all(
                fits(between, c, c) for between in range(anchor + direction, r, direction) for c in connectors)
                and all(fits(r + dr, c, c) for dr, c in need)]
            if clear:
                return clear[0]
        return next(r for r in (anchor + step * k for k in range(1, far)) if fits(r, c0, c1))

    # Connected parts (two controllers in one table) are laid out one by one and stacked.
    neighbours = defaultdict(set)
    for (src, _, _), (dst, _, _) in edges:
        neighbours[src].add(dst)
        neighbours[dst].add(src)
    part, remaining = {}, list(by_id)
    for start in [n for chain in chains for n in chain] + remaining:
        if start in part:
            continue
        stack = [start]
        while stack:
            node = stack.pop()
            if node not in part:
                part[node] = start
                stack.extend(neighbours[node])
    ends = {c[-1] for c in chains}
    broadcasts = {}
    for chain in chains:
        members = set(chain)
        targets = [(dst, port) for node in chain for dst, port, _ in succ[node] if dst not in members]
        if (len({dst for dst, _ in targets}) >= 2 and all(port in ('n', 's') and dst in ends for dst, port in targets)
                and len({port for _, port in targets}) == 1):
            broadcasts[tuple(chain)] = {dst for dst, _ in targets}
    bottom = None
    for key in dict.fromkeys(part[chain[0]] for chain in chains):
        occupied.clear()
        mine = [chain for chain in chains if part[chain[0]] == key]
        claim(mine[0], 0)
        for node in mine[0]:
            attach(node)
        pending = mine[1:]
        while pending:
            # a chain that feeds the top (bottom) ports of the last blocks of several chains (one
            # enable into the PWM block of each phase or module) waits until all of them are placed,
            # then stands above (below) them all: the parallel chains keep their authored order
            waiting = [c for c in pending if any(dst not in row for dst in broadcasts.get(tuple(c), ()))]
            ready = [(side_of(c), c) for c in pending if c not in waiting and side_of(c) is not None]
            if not ready:   # not linked to the placed blocks through any port: below them
                rest = [c for c in pending if c not in waiting] or pending
                lowest = max((r for r, spans in occupied.items() if spans), default=0)
                ready = [((lowest, 1, []), rest[0])]
            (anchor, step, connectors), chain = min(
                ready, key=lambda item: (min(item[0][2] or [feeds_at(item[1])]), -len(item[1])))
            pending.remove(chain)
            cols = [column[n] for n in chain] + connectors
            # a set value above a summing junction needs its cell in the row above the chain: a chain
            # dropped right under another one would push that tag over the other chain, its line
            # running down through it
            need = [(-1 if port == 'n' else 1, column[node]) for tag, (node, port, _) in attached.items()
                    if node in chain and tag not in fanned and port in ('n', 's')]
            # the tags fanned into a side port take the cell beside it (a select's 1 and 0): a row where
            # another chain's tag holds that cell puts the two on top of each other, and no line gets
            # out of either (12-23 SEPIC: the reference tag under the first sum, the current limit's
            # select one column to its right in the row below)
            need += [(0, column[node] + (-1 if port == 'w' else 1)) for tag, (node, port, _) in fanned.items()
                     if node in chain]
            r = target_row(anchor, step, connectors, min(cols), max(cols), need)
            claim(chain, r)
            reserve(anchor, r, 1 if r > anchor else -1, connectors)
            for node in chain:
                attach(node)
        members = [n for n in row if part.get(n) == key or (n in attached and part.get(attached[n][0]) == key)]
        top = min(row[n] for n in members)
        offset = 0 if bottom is None else bottom + 1 - top
        for n in members:
            row[n] += offset
        bottom = max(row[n] for n in members)
    for tag in attached:
        if tag not in row:   # consumer was itself a tag; keep it near
            consumer = attached[tag][0]
            column[tag], row[tag] = column.get(consumer, 0), row.get(consumer, 0) + 1
    moved = moved if moved is not None else {}
    _turn_feeder(structure, functions or {}, fanned, attached, row, moved)
    turned = _turn_selects(by_id, structure, functions or {}, fanned, attached, row, moved)
    shift = min(column.values(), default=0)
    column = {n: c - shift for n, c in column.items()}
    # Printed extents, as in place(): columns as wide as their widest body, rows as tall as theirs.
    shapes = deepcopy(blocks)
    for block in shapes:
        block['pole' if block['type'] == 'switch' else 'at'] = [0, 0]
    # A drawing whose text needs room (``apart``) measures the tags, too, as they print: a tag is as
    # large as its text, so at 70 % of the page it takes 1.4 times the room, and its row stood on
    # the next one.
    size = scale if scale and apart is not None else 1.0
    geom = geometry(parse({'kind': 'control', 'name': 'placement', 'blocks': shapes, 'links': []}), size, prof)
    extents = {bid: [v / size for v in (box.x0, box.y0, box.x1, box.y1)] for bid, box in geom.bodies.items()}
    # the text under or over a block (a hysteresis' "0.1425 / -0.1425", a delay's "↑2 ms"), as
    # large as it prints at the page scale
    k = scale or 1.0
    captions, signs = {}, {}
    printed = geometry(parse({'kind': 'control', 'name': 'placement', 'blocks': shapes, 'links': []}), k,
                       prof) if beside or apart is not None else None
    for label in printed.labels if printed else ():
        bid = label.owner[:-len(' label')] if label.owner.endswith(' label') else None
        if bid in by_id:
            box = captions.get(bid, [float('inf'), float('inf'), -float('inf'), -float('inf')])
            captions[bid] = [min(box[0], label.box.x0 / k), min(box[1], label.box.y0 / k),
                             max(box[2], label.box.x1 / k), max(box[3], label.box.y1 / k)]
        elif label.owner.endswith(' sign'):
            # the + and - beside a junction's ports reach out past it: a caption stops short of them
            box = signs.get(label.owner[:-len(' sign')], (0.0, 0.0))
            signs[label.owner[:-len(' sign')]] = (min(box[0], label.box.x0 / k), max(box[1], label.box.x1 / k))
    for held in set(beside.values()):
        box = extents.get(held, [-.3, -.3, .3, .3])
        if held in captions:
            box = [min(a, b) if i < 2 else max(a, b) for i, (a, b) in enumerate(zip(box, captions[held]))]
        clear[held] = box
    widths, above, below = defaultdict(float), defaultdict(float), defaultdict(float)
    for bid in by_id:
        x0, y0, x1, y1 = extents.get(bid, [-.3, -.3, .3, .3])
        widths[column[bid]] = max(widths[column[bid]], 2 * max(-x0, x1))
        above[row[bid]] = max(above[row[bid]], y1)
        below[row[bid]] = max(below[row[bid]], -y0)
    # Tags fanned into one side are spread apart when their ports are closer than a tag;
    # their lines then jog once, which needs a wider gap after their column.
    groups, spreads = defaultdict(list), {}
    feeds = {(endpoint(l['from'])[0], endpoint(l['to'])[0], endpoint(l['to'])[1]): endpoint(l['to'])[2]
             for l in structure['links']}
    for tag, (consumer, port, offset) in fanned.items():
        groups[(consumer, port)].append((offset, tag))
    jog = set()
    for key, members in groups.items():
        members.sort()
        tallest = max(extents[t][3] - extents[t][1] for _, t in members) + .2
        gaps = [b[0] - a[0] for a, b in zip(members, members[1:])]
        spread = max([1.0] + [tallest / g for g in gaps if g > 0])
        spreads[key] = spread if spread > 1.03 else 1.0   # level lines unless really too close
        if spreads[key] > 1:
            jog.update(column[t] for _, t in members)
        # the spread tags belong to their consumer's row: the next row starts below them
        # (three inputs of a Clarke block reach well past the block itself)
        r = row[key[0]]
        # the block a tag clears ends level with the port it feeds (moved below, or its consumer is)
        rise = lambda n, key=key: feeds.get((n, *key), 0.0)
        spread_at = _spread(members, spreads[key], extents, k)
        for t, y in _fanned_heights(key, members, spread_at, beside, {**extents, **clear}, feeds, rise).items():
            above[r] = max(above[r], y + extents[t][3])
            below[r] = max(below[r], -(y + extents[t][1]))
            if abs(y - spread_at[t]) > 1e-6:
                jog.add(column[t])      # moved clear of the block beside it: its line jogs to the port
    ys, previous = {}, None
    for r in range(min(row.values(), default=0), max(row.values(), default=0) + 1):
        ys[r] = 0.0 if previous is None else ys[previous] - (below[previous] + LANE_GAP * spacing + above[r])
        previous = r
    for bid, block in by_id.items():
        block['at'] = [0.0, round(ys[row[bid]], 6)]
    outgoing = defaultdict(list)
    for link in structure['links']:
        (a, a_side, a_off), (b, b_side, b_off) = endpoint(link['from']), endpoint(link['to'])
        outgoing[a].append((b, b_side, b_off))
    # A feeder that also feeds other blocks (an outer loop's command, branched to every
    # module) cannot move to the offset side port it feeds; when it stands in the cell
    # where the port's fanned tags go (the other input of a select switch), the consumer
    # moves instead, so that port is level with the feeder and the tag clears it.  The
    # consumer's chain follows it by the rule below.
    for link in structure['links']:
        (a, a_side, a_off), (b, b_side, b_off) = endpoint(link['from']), endpoint(link['to'])
        if (a in attached or b in attached or b not in row or a_side not in ('e', 'w') or b_side not in ('e', 'w')
                or not b_off or row.get(a) != row[b] or len(outgoing[a]) == 1 or (b, b_side) not in groups
                or column[a] != column[b] + (-1 if b_side == 'w' else 1)):
            continue
        shift = (by_id[a]['at'][1] + a_off) - (by_id[b]['at'][1] + b_off)
        if abs(shift) <= 0.02:
            continue
        for member in [b] + [t for t, target in attached.items() if t not in fanned and target[0] == b]:
            by_id[member]['at'][1] = round(by_id[member]['at'][1] + shift, 6)
        # the rows on the side it moved to keep their gap to it (the line into its top or bottom port)
        for other, r in row.items():
            if (r > row[b] if shift < 0 else r < row[b]) and other not in fanned:
                by_id[other]['at'][1] = round(by_id[other]['at'][1] + shift, 6)
    # A block whose one side input comes from an offset port on the same row moves to
    # that port's height (the d-axis path after a Park block), so its line is straight;
    # its top/bottom tags move with it.
    inputs = defaultdict(list)
    for link in structure['links']:
        (a, a_side, a_off), (b, b_side, b_off) = endpoint(link['from']), endpoint(link['to'])
        if b_side in ('e', 'w'):
            inputs[b].append((a, a_side, a_off, b_off))
    for bid in sorted(by_id, key=lambda k: column[k]):
        if bid in attached or len(inputs[bid]) != 1:
            continue
        a, a_side, a_off, b_off = inputs[bid][0]
        if a in attached or a_side not in ('e', 'w') or row.get(a) != row[bid]:
            continue
        shift = (by_id[a]['at'][1] + a_off) - (by_id[bid]['at'][1] + b_off)
        if 0.02 < abs(shift) <= 0.5:
            for member in [bid] + [t for t, target in attached.items() if t not in fanned and target[0] == bid]:
                by_id[member]['at'][1] = round(by_id[member]['at'][1] + shift, 6)
    # A block on the consumer's row that feeds an offset side port (one input of a
    # comparator or MIN, the other being a tag beside it) moves to that port's height,
    # with the chain that feeds it along the row, so neither it nor the tag overlaps.
    for link in structure['links']:
        (a, a_side, a_off), (b, b_side, b_off) = endpoint(link['from']), endpoint(link['to'])
        if (a in attached or b not in row or a_side not in ('e', 'w') or b_side not in ('e', 'w') or not b_off
                or row.get(a) != row[b] or len(outgoing[a]) != 1 or (b, b_side) not in groups):
            continue
        shift = (by_id[b]['at'][1] + b_off) - (by_id[a]['at'][1] + a_off)
        node = a
        while node is not None and abs(shift) > 0.02:
            for member in [node] + [t for t, target in attached.items() if t not in fanned and target[0] == node]:
                by_id[member]['at'][1] = round(by_id[member]['at'][1] + shift, 6)
            ins = [(src, s_side) for src, s_side, _, _ in inputs[node]]
            node = (ins[0][0] if len(ins) == 1 and ins[0][1] in ('e', 'w') and row.get(ins[0][0]) == row[b]
                    and len(outgoing[ins[0][0]]) == 1 else None)
    _level_rows(by_id, structure, attached, fanned, row, column, extents)
    for (consumer, port), members in groups.items():
        centre = by_id[consumer]['at'][1]
        heights = _fanned_heights((consumer, port), members, _spread(members, spreads[(consumer, port)], extents, k),
                                  beside, {**extents, **clear}, feeds,
                                  lambda n, centre=centre: by_id[n]['at'][1] - centre)
        for t, y in heights.items():
            by_id[t]['at'][1] = round(centre + y, 6)
    _part_rows(by_id, row, column, extents)
    # A side-to-side link between neighbouring columns whose two ports are not level
    # jogs once; give it room for the jog, or it loops back on itself.  Judged at the heights the
    # blocks end at: a line made level above needs no such room.
    for link in structure['links']:
        (a, a_side, a_off), (b, b_side, b_off) = endpoint(link['from']), endpoint(link['to'])
        if a in fanned or b in fanned or a not in column or b not in column:
            continue
        if a_side in ('e', 'w') and b_side in ('e', 'w') and abs(column[a] - column[b]) == 1:
            if abs((by_id[a]['at'][1] + a_off) - (by_id[b]['at'][1] + b_off)) > 0.02:
                jog.add(min(column[a], column[b]))
    xs, x = {}, 0.0
    for col in range(0, max(column.values(), default=0) + 1):
        xs[col] = x + widths[col] / 2
        gap = COLUMN_GAP * spacing + (COLUMN_GAP if col in jog else 0)
        # an open lead turns up in this gap, 2 mm from the block on either side: a compact drawing
        # (LAYOUT_SPACING 0.8) keeps the normal gap there
        x += widths[col] + (max(gap, COLUMN_GAP) if col in {column[bid] for bid in leads if bid in column} else gap)
    # ``apart``: the text under or over a block (a hysteresis' "0.1425 / -0.1425") may be wider than
    # the gap beside it.  Where it would reach the next block of its own row, the columns from that
    # block on move right until it clears that block (12-08 trial run: a hysteresis' thresholds ran
    # under the summing junction before it and closed the way up into its bottom port, so the gain
    # feeding that port was put right under the junction and its line went round the whole feedback
    # row).  Only those gaps widen: a caption over an empty neighbouring cell costs no width.  Asked
    # for only after a drawing without it still crosses (rearrange): a wider drawing prints smaller,
    # its text grows in layout units, and a gap elsewhere may close.
    if captions and apart is not None:
        by_row = defaultdict(list)
        for bid in by_id:
            if bid not in fanned:
                by_row[row[bid]].append(bid)
        pairs = []
        for members in by_row.values():
            members.sort(key=lambda n: column[n])
            pairs += [(a, b) for a, b in zip(members, members[1:]) if column[a] < column[b]
                      and (a in captions or b in captions)]
        right = lambda n: max(extents.get(n, [0, 0, .3, 0])[2], captions.get(n, [0, 0, -1e9, 0])[2])
        left = lambda n: min(extents.get(n, [-.3, 0, 0, 0])[0], captions.get(n, [1e9, 0, 0, 0])[0])
        for a, b in sorted(pairs, key=lambda p: column[p[1]]):
            reach = max(right(a), signs.get(a, (0, 0))[1] if b in captions else 0)
            start = min(left(b), signs.get(b, (0, 0))[0] if a in captions else 0)
            need = reach - start + CAPTION_MARGIN
            have = xs[column[b]] - xs[column[a]]
            if need > have + 1e-9:
                apart.append(b)
                for col in xs:
                    if col >= column[b]:
                        xs[col] += need - have
    for bid, block in by_id.items():
        block['at'][0] = round(xs[column[bid]], 6)
    for bid in turned:
        by_id[bid]['port_sides'] = {'n': 's', 's': 'n'}
    return blocks


LEVEL_STEP = 1.0    # layout units a part of a row moves at most to stand level with the port it feeds: two
                    # ports of one side are TAG_PORT_PITCH (0.9) apart, a longer step is a line's own turn
ROW_KEEP = 0.3      # layout units two rows keep where a part of one moved towards the other (half a LANE_GAP)


def _part_rows(by_id, row, column, extents):
    """Move the rows on down where a part that moved to the height of its port (layered_place) stands
    on the row below: every line of a row keeps its shape, the rows end ROW_KEEP apart.  The chain into
    a comparator's lower input sinks half a unit, and where the next row held a block in one of its
    columns, the two were drawn within 1 mm and the whole layered drawing was refused (12-23 SEPIC:
    a soft-start select over its delay)."""
    span = {bid: (block['at'][1] + extents.get(bid, [0, -.3, 0, .3])[1],
                  block['at'][1] + extents.get(bid, [0, -.3, 0, .3])[3]) for bid, block in by_id.items()}
    down = 0.0
    for r in sorted(set(row.values())):
        # the rows down to here have moved already; what they need of this one
        here = [bid for bid in by_id if row[bid] == r]
        short = max((ROW_KEEP - (span[u][0] - (span[b][1] - down)) for b in here for u in by_id
                     if row[u] < r and column[u] == column[b]), default=0.0)
        down += max(short, 0.0)
        for bid in here:
            span[bid] = (span[bid][0] - down, span[bid][1] - down)
            if down > 1e-6:
                by_id[bid]['at'][1] = round(by_id[bid]['at'][1] - down, 6)


def _level_rows(by_id, structure, attached, fanned, row, column, extents):
    """Make the lines along each row straight where a port's offset leaves them a step apart
    (layered_place, once the rows' heights are known).

    A chain into one input of a MIN, a select or a comparator is as high as the block's middle,
    not as the port it feeds, and the rules before this one move a block to the port of a
    neighbour on one side only: the 12-23 SEPIC limiter ended 1 mm above the MIN input it feeds,
    too little for a step (AUTO_ROUTE_MIN_JOG), and its line went down, along, back up and in.
    Where cutting such a line parts the row in two, one part moves as a whole, with the tags over
    and under its blocks, until the two ports are level; every other line of the row keeps its
    shape.  The part that keeps ROW_KEEP to the other rows goes, else the one the line leaves, and
    those rows move on (_part_rows)."""
    from .ai_structure import endpoint
    lines = []
    for link in structure['links']:
        (a, a_side, a_off), (b, b_side, b_off) = endpoint(link['from']), endpoint(link['to'])
        if (a in attached or b in attached or a == b or a not in row or row[a] != row.get(b)
                or a_side != 'e' or b_side != 'w' or column[a] >= column[b]):
            continue
        lines.append((a, a_off, b, b_off))
    height = lambda bid: by_id[bid]['at'][1]

    def part(start, cut):
        """The blocks of the row that hang together with ``start`` once line ``cut`` is gone."""
        found, todo = {start}, [start]
        while todo:
            node = todo.pop()
            for k, (a, _, b, _) in enumerate(lines):
                if k != cut and node in (a, b):
                    other = b if node == a else a
                    if other not in found:
                        found.add(other)
                        todo.append(other)
        return found

    def with_tags(blocks):
        return blocks | {t for t, target in attached.items() if t not in fanned and target[0] in blocks}

    def crowds(moving, dy):
        """Whether ``moving`` shifted by ``dy`` comes closer to a block it does not take along, in
        its own columns, than ROW_KEEP."""
        for m in moving:
            mx = extents.get(m, [-.3, -.3, .3, .3])
            for o in by_id:
                if o in moving or o in fanned or column[o] != column[m]:
                    continue
                ox = extents.get(o, [-.3, -.3, .3, .3])
                space = (height(o) + ox[1] - height(m) - mx[3] if dy > 0 else height(m) + mx[1] - height(o) - ox[3])
                if -1e-6 <= space and space - abs(dy) < ROW_KEEP - 1e-6:
                    return True
        return False
    for k in sorted(range(len(lines)), key=lambda k: (row[lines[k][0]], column[lines[k][2]], lines[k][0])):
        a, a_off, b, b_off = lines[k]
        step = (height(b) + b_off) - (height(a) + a_off)
        if not 0.02 < abs(step) <= LEVEL_STEP:
            continue
        before, after = part(a, k), part(b, k)
        if b in before:
            continue        # joined another way round as well: moving one end bends the other line
        options = [(with_tags(before), step), (with_tags(after), -step)]
        moving, dy = next((o for o in options if not crowds(*o)), options[0])
        for m in moving:
            by_id[m]['at'][1] = round(height(m) + dy, 6)


FAN_CLEAR = 0.2     # layout units between a fanned tag and the block it stands above or below
CAPTION_MARGIN = 0.3    # layout units between the text under a block and the next block of its row


def _turn_feeder(structure, functions, fanned, attached, row, moved):
    """The inputs of an AND, OR, MIN or MAX given to its ports by where their signals come from,
    once the rows are known (layered_place), so its inputs stand symmetric about its middle and
    no line crosses another on the way in: signals from rows above take the top ports, signals
    from rows below the bottom ones, the block of its own row (the chain it ends) the port
    nearest the middle, and the tags fanned beside it the ports either side of that block.
    When that block's signal also branches to rows below (above), the tags stand above (below)
    it, so the branch leaves the row where no tag stands (weekly 101: the comparator into the
    precharge AND and on down to the bypass AND crossed the precharge AND's other input).
    Renames the ports in ``structure`` (and ``fanned``) and records old -> new "block.port" in
    ``moved``; rearrange moves the function's inputs and pin labels after their signals
    (_follow_trades), so each input keeps reading its signal and the netlist does not change."""
    from .ai_structure import endpoint
    links = structure['links']
    into = defaultdict(list)
    for i, link in enumerate(links):
        bid, side, _ = endpoint(link['to'])
        if side in ('w', 'e') and (functions.get(bid) or {}).get('fn') in COMMUTATIVE:
            into[(bid, side)].append(i)
    for (consumer, side), members in sorted(into.items()):
        if len(members) < 2 or consumer not in row:
            continue
        order = sorted(members, key=lambda i: -endpoint(links[i]['to'])[2])    # top port first
        src = {i: endpoint(links[i]['from'])[0] for i in order}
        if any(src[i] not in row for i in order):
            continue
        # within the rows above (below), the higher row takes the higher port, so the lines rise (drop)
        # past each other instead of across (12-08 trial run: the third row's comparator into the
        # middle input of an AND and the second row's into its bottom one); one row keeps its order
        above = sorted((i for i in order if src[i] not in fanned and row[src[i]] < row[consumer]),
                       key=lambda i: row[src[i]])
        below = sorted((i for i in order if src[i] not in fanned and row[src[i]] > row[consumer]),
                       key=lambda i: row[src[i]])
        level = [i for i in order if src[i] not in fanned and row[src[i]] == row[consumer]]
        tags = [i for i in order if src[i] in fanned]
        if len(level) > 1:
            continue
        if not level:
            new = above + tags + below
        else:
            others = {row.get(endpoint(l['to'])[0]) for l in links
                      if endpoint(l['from'])[0] == src[level[0]] and endpoint(l['to'])[0] != consumer}
            others.discard(None)
            if others and min(others) > row[consumer]:
                up = len(tags)              # its signal branches down: the tags above it
            elif others and max(others) < row[consumer]:
                up = 0
            else:                           # nearest the middle port, the tags either side
                middle = (len(order) - 1) / 2
                authored = sum(1 for i in tags if order.index(i) < order.index(level[0]))
                # of two equally near the middle (two inputs), the one written keeps its ports
                up = min(range(len(tags) + 1), key=lambda u: (abs(len(above) + u - middle), u != authored))
            new = above + tags[:up] + level + tags[up:] + below
        if new == order:
            continue
        ports = [links[i]['to'] for i in order]
        for i, ref in zip(new, ports):
            if links[i]['to'] != ref:
                moved[links[i]['to']] = ref
                links[i]['to'] = ref
                if src[i] in fanned:
                    fanned[src[i]] = attached[src[i]] = endpoint(ref)


def _turn_selects(by_id, structure, functions, fanned, attached, row, moved):
    """The two-way selects to flip top for bottom, by the rows their signals come from, before any
    height is set.  orient_inputs flips a select whose select signal comes from the other side
    once the blocks stand; the block or the label level with its upper input then feeds the lower
    one, and its line loops round the other input to get there.  Decided here, the two inputs swap
    ports first (as in _turn_feeder: renamed in ``structure``, listed in ``moved``) and what feeds
    them is placed level with the ports it ends at.  Returns the ids of the blocks to flip, by the
    rule of orient_inputs."""
    from .ai_structure import endpoint
    links, turned = structure['links'], []
    into = defaultdict(list)
    for i, link in enumerate(links):
        into[endpoint(link['to'])[0]].append(i)
    for bid, members in sorted(into.items()):
        if (functions.get(bid) or {}).get('fn') != 'select' or bid not in row or by_id[bid].get('port_sides'):
            continue

        def towards(i, bid=bid):
            """+1 when the signal comes from a row above, -1 from one below, 0 from the select's own."""
            src = endpoint(links[i]['from'])[0]
            if src in fanned or src not in row:
                return 0
            return (row[src] < row[bid]) - (row[src] > row[bid])

        ends = {i: endpoint(links[i]['to']) for i in members}
        flat = sorted((i for i in members if ends[i][1] in ('w', 'e')), key=lambda i: -ends[i][2])   # top port first
        pick = [i for i in members if ends[i][1] in ('n', 's')]
        if (len(flat) != 2 or ends[flat[0]][1] != ends[flat[1]][1] or len(pick) != 1 or len(members) != 3
                or any(endpoint(link['from'])[0] == bid and endpoint(link['from'])[1] in ('n', 's') for link in links)):
            continue
        upper, lower, select = towards(flat[0]), towards(flat[1]), towards(pick[0])
        faces = 1 if ends[pick[0]][1] == 'n' else -1
        if (lower < upper) + (select == faces) >= (upper < lower) + (select == -faces):
            continue
        ports = [links[i]['to'] for i in flat]
        for i, ref in zip(flat, reversed(ports)):
            moved[links[i]['to']] = ref
            links[i]['to'] = ref
            src = endpoint(links[i]['from'])[0]
            if src in fanned:
                fanned[src] = attached[src] = endpoint(ref)
        turned.append(bid)
    return turned


def _follow_trades(blocks, functions, moved):
    """The function inputs, pin labels and signs of the blocks whose signals traded ports
    (_turn_feeder, _turn_selects: old -> new "block.port" in ``moved``) moved after their signals, as
    orient_inputs moves them."""
    from .ai_structure import endpoint
    ports = defaultdict(dict)
    for old, new in moved.items():
        bid, side, offset = endpoint(old)
        # function port syntax wants a digit before the decimal point
        ports[bid][side, offset] = new.split('.', 1)[1].replace('+.', '+0.').replace('-.', '-0.')
    for block in blocks:
        if block['id'] in ports:
            _remap_inputs(block, functions.get(block['id']), ports[block['id']])


def _spread(members, spread, extents, scale):
    """Heights {tag: height from the block's centre} of tags fanned into one side of it, by their
    ports' offsets: level with the ports, or ``spread`` apart where the ports are closer than two
    tags are tall.  A tag a little off its port has no legible step to it (AUTO_ROUTE_MIN_JOG) and
    its line went round four corners (the 12-23 SEPIC select switch): then the middle tag stays level
    and the others stand a full step off."""
    from .check import AUTO_ROUTE_MIN_JOG
    heights = {t: offset * spread for offset, t in members}
    step = AUTO_ROUTE_MIN_JOG / scale + 0.02
    if spread == 1 or all(abs(heights[t] - offset) <= 0.02 or abs(heights[t] - offset) >= step for offset, t in members):
        return heights
    ordered = sorted(members)
    middle = len(ordered) // 2      # of two, the upper one: the lower one steps down
    heights = {ordered[middle][1]: ordered[middle][0]}
    for side in (1, -1):
        for (_, near), (offset, t) in zip(ordered[middle::side], ordered[middle + side::side] if middle + side >= 0 else []):
            room = (extents[near][3 if side > 0 else 1] - extents[t][1 if side > 0 else 3]) * side + FAN_CLEAR
            least = (heights[near] - offset) * side + room      # how far off its port it has to stand
            heights[t] = offset + side * (0.0 if least <= 0 else max(least, step))
    return heights


def _fanned_heights(key, members, heights, beside, extents, feeds, rise):
    """Heights (from the consumer's centre) of the tags fanned into one side of a block
    (layered_place): each as spread (_spread), and one whose cell holds a
    block of the consumer's row (beside: the block in the cell, rise: that block's height from
    the consumer's centre) clear of it, on the side its port lies from that block's line, the
    tags further out keeping a tag's height between them."""
    consumer, port = key
    heights = dict(heights)
    held = {beside[t] for _, t in members if t in beside}
    for block in held:
        y0, y1 = rise(block) + extents[block][1], rise(block) + extents[block][3]
        level = feeds.get((block, consumer, port), 0.0)
        below = sorted((t for o, t in members if o < level), key=lambda t: -heights[t])
        above = sorted((t for o, t in members if o >= level), key=lambda t: heights[t])
        edge = y0 - FAN_CLEAR
        for t in below:
            heights[t] = min(heights[t], edge - extents[t][3])
            edge = heights[t] + extents[t][1] - FAN_CLEAR
        edge = y1 + FAN_CLEAR
        for t in above:
            heights[t] = max(heights[t], edge - extents[t][1])
            edge = heights[t] + extents[t][3] + FAN_CLEAR
    return heights


STACK_GAP = 0.6    # between the loops and a protection chain stacked under them


def rearrange_apart(raw, parts, profile='ieee-double', same_scale=0, panels=True):
    """Lay out the controller without the blocks of ``parts`` (protection chains, each
    linked to nothing outside itself), then each part on its own, stacked below in
    order with their left edges on the loops' left edge.  Laid out together, the
    chains took the rows between the main row and the feedback chains, and every
    feedback line ran up through them.  Falls back to rearrange(raw) when a part is not
    self-contained or the stacked drawing does not check.  The first ``same_scale`` parts
    (whole controllers, generic)
    are blown up to print as they did alone, so their arrowheads and text keep their size in
    the stacked figure."""
    from copy import deepcopy
    from .check import check
    from ..profiles import get_profile
    prof = get_profile(profile)
    owner = {bid: i for i, ids in enumerate(parts) for bid in ids}

    def block_of(ref):
        return ref.split('.', 1)[0] if isinstance(ref, str) else None

    def side(link):
        ends = {owner.get(block_of(link.get(k)), -1) for k in ('from', 'to') if block_of(link.get(k))}
        return ends.pop() if len(ends) == 1 else None
    links = raw.get('links') or []
    if not parts or any(side(link) is None for link in links):
        return _whole(raw, profile, prof, panels)
    main = {**deepcopy(raw), 'blocks': [b for b in raw['blocks'] if b['id'] not in owner],
            'links': [link for link in links if side(link) == -1]}
    if (main.get('code') or {}).get('external'):
        main['code']['external'] = [bid for bid in main['code']['external'] if bid not in owner]
    # a part may be a whole controller (generic: a PFC and an inverter): what names its blocks
    # leaves the main table while it is laid out, and comes back with them
    if isinstance(main.get('loop'), dict) and isinstance(main['loop'].get('tf'), dict):
        main['loop']['tf'] = {k: v for k, v in main['loop']['tf'].items() if k not in owner}
    if isinstance(main.get('functions'), dict):
        main['functions'] = {k: v for k, v in main['functions'].items() if k not in owner}
    if isinstance(main.get('code'), dict):
        code = main['code']
        if isinstance(code.get('outputs'), list):
            code['outputs'] = [o for o in code['outputs'] if block_of(o) not in owner]
        if isinstance(code.get('blocks'), dict):
            code['blocks'] = {k: v for k, v in code['blocks'].items() if k not in owner}
    first, how = rearrange(main, profile)
    for key in ('code', 'loop', 'functions'):
        if key in raw:
            laid_out = first.get(key)
            first[key] = deepcopy(raw[key])
            if key == 'functions' and isinstance(laid_out, dict):
                # the layout may have renamed ports of a block that tags feed (_widen_tag_ports)
                first[key].update(laid_out)
    pieces = []
    functions = raw.get('functions') if isinstance(raw.get('functions'), dict) else {}
    for i, ids in enumerate(parts):
        piece = {'kind': 'control', 'name': f'part{i}', 'blocks': [b for b in raw['blocks'] if b['id'] in ids],
                 'links': [link for link in links if side(link) == i]}
        # a function block's ports go with it: laid out alone, the ports tags feed may be renamed
        own = {k: deepcopy(v) for k, v in functions.items() if k in ids}
        if own:
            piece['functions'] = own
        pieces.append(rearrange(piece, profile)[0])
    # a protection chain is stacked as laid out alone; when the stack prints smaller than the
    # chain did alone (a wide controller of three peak-current modules) its text no longer fits
    # its boxes and a level tag runs into the filter beside it: then it is blown up as the
    # controller parts are, so it prints as it did alone
    for keep in dict.fromkeys((same_scale, len(parts))):
        out = _stack(first, pieces, prof, keep)
        report = check(out, prof)
        if not layout_issues(report, prof):
            return _panelled(out, main, parts, same_scale, prof, panels), how
    out = _first_as_alone(first, pieces, prof, report.geometry.s)
    if out is not None:
        return _panelled(out, main, parts, same_scale, prof, panels), how
    return _whole(raw, profile, prof, panels)


def _whole(raw, profile, prof, panels):
    """rearrange(raw), each part not linked to the others (a loop, a protection chain) on its
    own panel (panel_groups), top to bottom as rearrange placed them."""
    out, how = rearrange(raw, profile)
    if not panels:
        return out, how
    structure, _, problems = loose_structure(out)
    if problems:
        return out, how
    parent = {b['id']: b['id'] for b in out['blocks']}

    def find(bid):
        while parent[bid] != bid:
            parent[bid] = parent[parent[bid]]
            bid = parent[bid]
        return bid
    for link in structure['links']:
        a, b = (find(link[k].split('.', 1)[0]) for k in ('from', 'to'))
        parent[a] = b
    # a signal drawn as net labels (_label_fanouts) still ties its source to the blocks it feeds
    for block in out['blocks']:
        if isinstance(block.get('reads'), str) and block['reads'].split('.', 1)[0] in parent:
            parent[find(block['id'])] = find(block['reads'].split('.', 1)[0])
    groups = {}
    for block in out['blocks']:
        groups.setdefault(find(block['id']), []).append(block['id'])
    at = {b['id']: b.get('at', b.get('pole')) for b in out['blocks']}
    order = sorted(groups.values(), key=lambda ids: (-max(at[bid][1] for bid in ids), min(at[bid][0] for bid in ids)))
    return (panel_groups(out, order, prof) if len(order) > 1 else None) or out, how


def _panelled(table, main, parts, same_scale, prof, panels):
    """``table`` with each stacked group on a panel (panel_groups): the loops, each later whole
    controller, and the protection chains together; ``table`` itself when panels do not fit."""
    if not panels:
        return table
    groups = [[b['id'] for b in main['blocks']], *[list(p) for p in parts[:same_scale]]]
    if parts[same_scale:]:
        groups.append([bid for p in parts[same_scale:] for bid in p])
    groups = [g for g in groups if g]
    return panel_groups(table, groups, prof) or table


def _first_as_alone(first, pieces, prof, stack_scale):
    """The stack (rearrange_apart) with ``first`` blown up to print as it did alone, or None
    when that does not check either.  A part wider than the loops (a second whole controller
    under them) makes the stack print smaller than the loops did alone; text and arrowheads are
    fixed in cm, so the loops' shortest arrow segments, their line labels and their text no
    longer fit (2026-12-03 weekly run: the supercap loops over the four-switch controller).
    The parts are already blown up this way; the loops were not, and the whole table was laid
    out again instead (minutes), or drawn with net labels when that failed too."""
    from copy import deepcopy
    from .check import check
    alone = check(first, prof).geometry.s
    big, grown = deepcopy(first), 1.0
    for _ in range(3):
        if stack_scale * grown >= alone * 0.999:
            return None     # it prints as it did alone: what does not fit is something else
        k = alone / (stack_scale * grown)
        _scale_table(big, k, big.get('functions'))
        grown *= k
        out = _stack(big, pieces, prof, len(pieces))
        report = check(out, prof)
        if not layout_issues(report, prof):
            return out
        stack_scale = report.geometry.s
    return None


def _stack(first, pieces, prof, same_scale):
    """``first`` with each laid-out piece stacked below it (rearrange_apart); the first
    ``same_scale`` pieces blown up to print as they did alone."""
    from copy import deepcopy
    from .check import check
    out = deepcopy(first)
    for i, laid in enumerate(pieces):
        laid = deepcopy(laid)
        if isinstance(laid.get('functions'), dict):
            # the piece's function ports as its layout named them; scaled below with the piece
            out.setdefault('functions', {}).update(laid.pop('functions'))
        if i < same_scale:
            # laid out alone it prints larger than the stack will: blow its geometry up by the ratio
            # so it prints exactly as it did alone (text and arrowheads are fixed in cm)
            s_main, s_part = check(out, prof).geometry.s, check(laid, prof).geometry.s
            if s_part > s_main * 1.001:
                _scale_table(laid, s_part / s_main, out.get('functions'))
        (left, _, bottom, _), (p_left, _, _, p_top) = _extent(out), _extent(laid)
        dx = left - p_left
        if i < same_scale:
            # text that reaches left of a part's first block (a tag's) must not widen the stack
            s = check(out, prof).geometry.s
            dx = max(dx, _printed_left(out, prof, s) - _printed_left(laid, prof, s))
        _shift(laid, dx, bottom - STACK_GAP - p_top)
        out['blocks'] += laid['blocks']
        out['links'] += laid['links']
    return out


PORT_OFFSET = re.compile(r"^([A-Za-z0-9_]+?)([+-][0-9]*\.?[0-9]+)?$")


def _scaled_port(port, k):
    """A port name with its offset multiplied by k: "w+0.25" -> "w+0.35" for k = 1.4."""
    m = PORT_OFFSET.fullmatch(port) if isinstance(port, str) else None
    return f"{m[1]}{float(m[2]) * k:+.6g}" if m and m[2] else port


def _map_points(table, transform):
    """Move every block terminal and explicit wire coordinate together."""
    for block in table['blocks']:
        if block['type'] == 'switch':
            block['pole'] = transform(block['pole'])
            block['throws'] = {name: transform(point) for name, point in block['throws'].items()}
        else:
            block['at'] = transform(block['at'])
    for link in table['links']:
        if link.get('via'):
            link['via'] = [transform(point) for point in link['via']]
        for end in ('from', 'to'):
            if isinstance(link.get(end), list):
                link[end] = transform(link[end])


def _scale_table(table, k, functions=None):
    """Multiply a laid-out table's geometry by k: block positions and sizes, link corners and
    ends, port offsets.  Printed at a scale k times smaller it looks the same.  Every other
    name of an offset port moves with the links: a block's port_labels and signs keys, and the
    ports its entry in ``functions`` (the whole table's, given apart) names as inputs and
    outputs, so a two-input logic gate or a Park block still finds its lines."""
    from .ai_structure import REF

    def scaled(ref):
        m = REF.fullmatch(ref)
        return f"{m[1]}.{m[2]}{float(m[3]) * k:+.6g}" if m and m[3] else ref

    _map_points(table, lambda point: [round(v * k, 6) for v in point])
    local = {b['id'] for b in table['blocks']}
    for b in table['blocks']:
        if b.get('size'):
            b['size'] = [round(v * k, 6) for v in b['size']]
        if b.get('reads') and b['reads'].partition('.')[0] in local:
            b['reads'] = scaled(b['reads'])
        for key in ('port_labels', 'signs'):
            if isinstance(b.get(key), dict):
                b[key] = {_scaled_port(port, k): value for port, value in b[key].items()}
        entry = (functions or {}).get(b['id'])
        if isinstance(entry, dict):
            for side in ('in', 'out'):
                if isinstance(entry.get(side), dict):
                    entry[side] = {name: _scaled_port(port, k) for name, port in entry[side].items()}
    for link in table['links']:
        for key in ('from', 'to'):
            if isinstance(link.get(key), str):
                link[key] = scaled(link[key])


def _printed_left(table, prof, s):
    """Left edge, in layout units, of everything a table prints at scale s (text included)."""
    from .check import extent, geometry, parse_lenient
    dia = parse_lenient(table)[0]
    box = extent(dia, geometry(dia, s, prof), prof)
    return box.x0 / s if box is not None else _extent(table)[0]


def _extent(table):
    """(left, right, bottom, top) of a laid-out table: its blocks, the corners of its links
    and their open ends, with room above a line for its label."""
    xs, ys = [], []
    for b in table['blocks']:
        if b['type'] == 'switch':
            for x, y in (b['pole'], *b['throws'].values()):
                xs.append(x)
                ys.append(y)
            continue
        w, h = (b.get('size') or [0, 0])[:2]
        xs += [b['at'][0] - w / 2, b['at'][0] + w / 2]
        ys += [b['at'][1] - h / 2, b['at'][1] + h / 2]
    for link in table['links']:
        points = [*(link.get('via') or []), *[link[k] for k in ('from', 'to') if isinstance(link.get(k), list)]]
        for x, y in points:
            xs.append(x)
            ys += [y, y + (0.5 if link.get('label') else 0)]
    return min(xs), max(xs), min(ys), max(ys)


def _shift(table, dx, dy):
    _map_points(table, lambda p: [round(p[0] + dx, 6), round(p[1] + dy, 6)])


# ---- when the routed drawing does not fit: net labels, then a draft --------------------------
NET_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ"


def _net_width(text):
    """A tag wide enough for its printed text (layout units ~ cm at print size)."""
    plain = re.sub(r"\\[A-Za-z]+|[{}$^_]", "", text)
    wide = sum(1.0 if ord(ch) > 0x2e80 else 0.55 for ch in plain)
    return round(max(0.8, 0.25 + 0.26 * wide), 2)


def cut_at_net_labels(raw, cuts):
    """A copy of an unrouted control table (links written port to port) with each link of
    ``cuts`` (indices) drawn as a net label, as papers draw a signal that would cross the
    figure (i*, S1, EN): an output stub carrying the signal's name leaves the port, and a tag
    with that name, reading the port (``reads``), feeds the port the line fed.  What the
    controller computes stays the same: the tag carries the port's signal.  Returns
    (table, [{"from", "to", "label"}])."""
    from copy import deepcopy
    from .ai_structure import endpoint
    out = deepcopy(raw)
    links = out.get('links') or []
    ids = {b['id'] for b in out.get('blocks') or []}
    stubbed = {l['from'] for l in links if l.get('open') and isinstance(l.get('from'), str)}
    used = {l.get('label') for l in links if l.get('label')}
    letters = iter(f"${c}$" for c in NET_LETTERS if f"${c}$" not in used)
    name_of, kept, made = {}, [], []
    # a signal is named as its port already prints it (a labelled open stub), else by any of its
    # cut lines that carries a name, else by a free letter
    for i, link in enumerate(links):
        if link.get('open') and link.get('label') and i not in cuts and isinstance(link.get('from'), str):
            name_of.setdefault(link['from'], link['label'])
    for i in sorted(cuts):
        if links[i].get('label'):
            name_of.setdefault(links[i]['from'], links[i]['label'])
    for i in sorted(cuts):
        src = links[i]['from']
        if src not in name_of:
            name_of[src] = next(letters, None) or f"${src.split('.')[0]}$"
    # two signals must not share a name (the PFC's EN and the inverter's EN): number them
    cut_src = list(dict.fromkeys(links[i]['from'] for i in sorted(cuts)))
    by_text = {}
    for src in cut_src:
        by_text.setdefault(name_of[src], []).append(src)
    renamed, first_name = {}, dict(name_of)
    for text, same in by_text.items():
        if len(same) > 1:
            for k, src in enumerate(same, 1):
                renamed[src] = name_of[src] = _numbered(text, k)
    for i, link in enumerate(links):
        if i not in cuts and link.get('open') and link.get('from') in renamed:
            link['label'] = renamed[link['from']]
    for i, link in enumerate(links):
        if i not in cuts:
            # a line kept from a signal that is cut elsewhere (join_small_pieces): its name is
            # printed on the source's stub, not a second time on the line
            if not link.get('open') and link.get('from') in cut_src \
                    and link.get('label') in (name_of[link['from']], first_name[link['from']]):
                link.pop('label')
            kept.append(link)
            continue
        src, dst = link['from'], link['to']
        text = name_of[src]
        base = f"{dst.split('.')[0]}_n"
        tid, k = base, 1
        while tid in ids:
            k += 1
            tid = f"{base}{k}"
        ids.add(tid)
        side = endpoint(dst)[1]
        port = {'s': 'n', 'n': 's'}.get(side, 'e')
        out['blocks'].append({'id': tid, 'type': 'tag', 'text': text, 'style': 'plain', 'reads': src,
                              'size': [_net_width(text), 0.6]})
        kept.append({'from': f'{tid}.{port}', 'to': dst})
        if src not in stubbed:
            kept.append({'from': src, 'to': [0, 0], 'open': True, 'label': text, 'label_at': 0.6})
            stubbed.add(src)
        made.append({'from': src, 'to': dst, 'label': text, 'tag': tid})
    out['links'] = kept
    return out, made


def _numbered(text, k):
    """A signal name with a subscript number: EN -> EN$_{1}$, $u^{*}$ -> $u^{*}_{1}$."""
    if len(text) > 1 and text.startswith('$') and text.endswith('$'):
        inner = text[1:-1]
        return f"${{{inner}}}_{{{k}}}$" if '_' in inner else f"${inner}_{{{k}}}$"
    return f"{text}$_{{{k}}}$"


def join_small_pieces(raw, cuts, parts=(), most=1):
    """``cuts`` (link indices of an unrouted table, as rearrange_cut takes them) without the
    lines that would leave a piece of ``most`` boxes or fewer on a panel of its own.

    Cutting every named line between the items of a generic controller (a supercap
    run, 2026-12-09) drew each item on its own panel: a gain renaming u_s as ku_s, a −1 turning
    u_L into −u_L, a delay turning S_pre into EN, each alone in a full-height panel.  A paper
    draws such a box right after the signal it acts on.  So a small piece keeps its lines from
    the piece it reads (the smallest, when it reads several), else, reading none, its lines into
    the piece it feeds when it feeds one only (a soft-start ramp into its loop); a source feeding
    several pieces (one enable into three modulators) keeps its net labels.  Repeated until no
    small piece can join another.  A join that would leave no line cut is not made: the whole
    drawing is what did not fit.  Protection chains (``parts``) are left as they are.  Returns a
    new set of indices."""
    links = raw.get('links') or []
    skip = {bid for part in parts for bid in part}
    kind = {b['id']: b.get('type') for b in raw.get('blocks') or []}
    left = set(cuts)

    def block(v):
        return v.split('.', 1)[0] if isinstance(v, str) else None
    while True:
        kept = {**raw, 'links': [lk for i, lk in enumerate(links) if i not in left]}
        pieces = _components(kept, skip)
        piece_of = {bid: n for n, ids in enumerate(pieces) for bid in ids}
        boxes = [sum(kind.get(bid) != 'tag' for bid in ids) for ids in pieces]
        joined = False
        for n, ids in enumerate(pieces):
            if boxes[n] > most:
                continue
            reads, feeds = {}, {}
            for i in sorted(left):
                a, c = (piece_of.get(block(links[i].get(k))) for k in ('from', 'to'))
                if a is None or c is None or a == c:
                    continue
                if c == n:
                    reads.setdefault(a, []).append(i)
                elif a == n:
                    feeds.setdefault(c, []).append(i)
            if reads:
                lines = min((boxes[p], p, ls) for p, ls in reads.items())[2]
            elif len(feeds) == 1:
                lines = next(iter(feeds.values()))
            else:
                continue
            if not left - set(lines):
                continue
            left -= set(lines)
            joined = True
            break
        if not joined:
            return left


def _components(table, skip):
    """Block ids of each connected piece of a table (links port to port), in table order;
    blocks of ``skip`` left out."""
    order = [b['id'] for b in table['blocks'] if b['id'] not in skip]
    parent = {i: i for i in order}

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for link in table['links']:
        ends = [v.split('.', 1)[0] for v in (link.get('from'), link.get('to')) if isinstance(v, str)]
        ends = [e for e in ends if e in parent]
        if len(ends) == 2:
            parent[find(ends[0])] = find(ends[1])
    groups = {}
    for i in order:
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def rearrange_cut(raw, cuts, parts=(), profile='ieee-double'):
    """Lay out a controller whose routed drawing does not fit with the links of ``cuts``
    drawn as net labels (cut_at_net_labels): each piece the cuts leave is laid out on its own,
    the largest on top and the others stacked under it in table order (signal flow), then the
    parts (protection chains) as rearrange_apart stacks them.  Returns (table, made) or raises
    ValueError."""
    from copy import deepcopy
    from .check import check
    from ..profiles import get_profile
    table, made = cut_at_net_labels(raw, cuts)
    skip = {bid for part in parts for bid in part}
    pieces = _components(table, skip)
    # the largest piece (the loops that drive the switches, as a rule) on top, setting the scale; the
    # smaller ones below it in signal order, each blown up to print as it does alone
    main = max(pieces, key=len)
    pieces = [main] + [p for p in pieces if p is not main]
    # layout reads lines only: a tag reading a block of another piece would not check alone
    reads = {b['id']: b.pop('reads') for b in table['blocks'] if 'reads' in b}
    functions = deepcopy(table.get('functions') or {})
    laid, _ = rearrange_apart(table, pieces[1:] + [list(p) for p in parts], profile, same_scale=len(pieces) - 1,
                              panels=False)
    _restore_reads(laid, reads, functions)
    prof = get_profile(profile)
    # the largest piece set the scale; read top to bottom, each signal is drawn before the piece
    # that reads it by name (the DC-link loop, then the current loop that reads its i*)
    groups = pieces + [list(p) for p in parts]
    at = {b['id']: n for n, b in enumerate(table['blocks'])}
    order = _signal_order(pieces, reads, lambda i: min(at[bid] for bid in pieces[i]))
    order += list(range(len(pieces), len(groups)))
    if order != list(range(len(groups))):
        moved = _restack(laid, groups, order)
        if moved is not None and not layout_issues(check(moved, prof), prof):
            laid = moved
        else:
            order = list(range(len(groups)))
    # a box left alone in its piece goes on the panel of the first piece that reads it
    guests = _guests(pieces, reads, order, {b['id'] for b in table['blocks'] if b['type'] != 'tag'})
    if guests:
        hosted = [i for i in order if i not in guests]
        hosted = [k for i in hosted for k in [*(g for g in order if guests.get(g) == i), i]]
        moved = _restack(laid, groups, hosted) if hosted != order else laid
        if moved is not None and not layout_issues(check(moved, prof), prof):
            laid, order = moved, hosted
        else:
            guests = {}
    # each piece on its own panel (its guests with it), the protection chains on one (panel_groups)
    shown = [[bid for g in order if guests.get(g) == i for bid in groups[g]] + list(groups[i])
             for i in order if i < len(pieces) and i not in guests]
    if parts:
        shown.append([bid for p in parts for bid in p])
    laid = panel_groups(laid, shown, prof) or laid
    _table_order(laid, raw, skip)
    rep = check(laid, prof)
    if layout_issues(rep, prof) or rep.errors:
        raise ValueError('拆成网络标签后仍未通过检查：' + '; '.join((rep.errors or ['排版'])[:3]))
    return laid, made


def _table_order(laid, raw, skip):
    """Put the blocks of a table drawn with net labels back in the order of ``raw`` (the
    protection chains ``skip`` last), as the routed drawing keeps them, each net label tag just
    before the block it feeds.  The netlist lists the controller's statements in block order,
    and a switching run split into segments rounds the states it hands on differently when that
    order changes: the same controller drawn with a soft-start ramp joined to its loop
    (join_small_pieces) read 10 mV apart after 3 ms of a 36 V boost."""
    rank = {b['id']: (b['id'] in skip, n) for n, b in enumerate(raw.get('blocks') or [])}
    feeds = {}
    for link in laid['links']:
        a, c = (link.get(k) for k in ('from', 'to'))
        if isinstance(a, str) and isinstance(c, str):
            feeds.setdefault(a.split('.', 1)[0], c.split('.', 1)[0])
    end = (True, len(rank))

    def key(block):
        bid = block['id']
        if bid in rank:
            return (*rank[bid], 1)
        return (*rank.get(feeds.get(bid), end), 0)
    laid['blocks'].sort(key=key)


def _guests(pieces, reads, order, boxes, most=1):
    """{piece index: index of the piece whose panel it shares} for each piece of ``most``
    boxes or fewer that the cuts left alone (a source whose net label could not be joined back
    by join_small_pieces: an enable read by three modulators, or the one join that would have
    left no line cut).  On a panel of its own such a box fills a panel as long as the figure is
    wide with a single block; it goes instead on the panel of the first piece in ``order`` that
    reads it by name, stacked right above that piece.  A piece nothing reads, or read only by
    pieces as small, keeps its own panel."""
    piece_of = {bid: n for n, ids in enumerate(pieces) for bid in ids}
    size = [sum(bid in boxes for bid in ids) for ids in pieces]
    rank = {i: n for n, i in enumerate(order)}
    out = {}
    for k, ids in enumerate(pieces):
        if size[k] > most:
            continue
        readers = {piece_of[tag] for tag, ref in reads.items()
                   if tag in piece_of and piece_of.get(ref.split('.', 1)[0]) == k and piece_of[tag] != k}
        readers = [r for r in readers if size[r] > most]
        if readers:
            out[k] = min(readers, key=rank.get)
    return out


def _signal_order(pieces, reads, rank):
    """Indices of ``pieces`` (block id lists) in reading order: each piece after the pieces
    whose signals it reads by name, and among the pieces free to come next the one first in the
    table (``rank``: piece index -> table position).  A loop of reads between pieces is cut at
    the piece first in the table."""
    piece_of = {bid: i for i, ids in enumerate(pieces) for bid in ids}
    needs = {i: set() for i in range(len(pieces))}
    for tag, ref in reads.items():
        a, b = piece_of.get(tag), piece_of.get(ref.split('.', 1)[0])
        if a is not None and b is not None and a != b:
            needs[a].add(b)
    order, left = [], set(range(len(pieces)))
    while left:
        free = [i for i in left if not needs[i] & left] or list(left)
        nxt = min(free, key=rank)
        order.append(nxt)
        left.discard(nxt)
    return order


def _restack(table, groups, order):
    """A copy of a stacked table (rearrange_apart: ``groups`` of block ids, top to bottom) with
    the groups stacked in ``order`` instead, same gaps, left edges kept.  None when a block or
    line belongs to no group."""
    from copy import deepcopy
    out = deepcopy(table)
    owner = {bid: g for g, ids in enumerate(groups) for bid in ids}

    def group(link):
        for key in ('from', 'to'):
            v = link.get(key)
            if isinstance(v, str) and v.split('.', 1)[0] in owner:
                return owner[v.split('.', 1)[0]]
        return None
    if any(b['id'] not in owner for b in out['blocks']):
        return None
    sub = [{'blocks': [b for b in out['blocks'] if owner[b['id']] == g],
            'links': [l for l in out['links'] if group(l) == g]} for g in range(len(groups))]
    if any(not piece['blocks'] for piece in sub):
        return None
    boxes = [_extent(piece) for piece in sub]
    for link in out['links']:
        if group(link) is None:      # a line from a branch point: the piece drawn around the point
            x, y = link['from'] if isinstance(link.get('from'), list) else (None, None)
            near = [g for g, (left, right, bottom, top) in enumerate(boxes)
                    if x is not None and left - 1e-6 <= x <= right + 1e-6 and bottom - 1e-6 <= y <= top + 1e-6]
            if len(near) != 1:
                return None
            sub[near[0]]['links'].append(link)
    y = _extent(sub[0])[3]
    for g in order:
        _, _, bottom, top = _extent(sub[g])
        _shift(sub[g], 0, y - top)       # the sub tables hold out's own blocks and lines
        y -= top - bottom + STACK_GAP
    return out


PANEL_PAD = 0.4     # layout units between a panel's edge and what it holds (ai_structure.REGION_PAD)
PANEL_GAP = 0.35    # layout units of paper between two panels
GAP_MARGIN = 0.01   # cm a nudged run keeps beyond a block's clearance, as the router does (_route_order)


def _split(table, groups):
    """The blocks and lines of each group (block ids) of a laid-out table, as sub tables holding
    the table's own dicts (``_shift`` on one moves it in the table); None when a block or line
    belongs to no group.  A line from a branch point goes with the group drawn around the point."""
    owner = {bid: g for g, ids in enumerate(groups) for bid in ids}
    # a net label tag added after the groups were taken (_label_fanouts) goes with the block it feeds
    tags = {blk['id'] for blk in table['blocks'] if blk.get('reads') and blk['id'] not in owner}
    for link in table['links']:
        a, b = (link.get(k) for k in ('from', 'to'))
        if isinstance(a, str) and isinstance(b, str) and a.split('.', 1)[0] in tags and b.split('.', 1)[0] in owner:
            owner.setdefault(a.split('.', 1)[0], owner[b.split('.', 1)[0]])

    def group(link):
        for key in ('from', 'to'):
            v = link.get(key)
            if isinstance(v, str) and v.split('.', 1)[0] in owner:
                return owner[v.split('.', 1)[0]]
        return None
    if any(b['id'] not in owner for b in table['blocks']):
        return None
    sub = [{'blocks': [b for b in table['blocks'] if owner[b['id']] == g],
            'links': [l for l in table['links'] if group(l) == g]} for g in range(len(groups))]
    if any(not piece['blocks'] for piece in sub):
        return None
    boxes = [_extent(piece) for piece in sub]
    for link in table['links']:
        if group(link) is None:
            x, y = link['from'] if isinstance(link.get('from'), list) else (None, None)
            near = [g for g, (left, right, bottom, top) in enumerate(boxes)
                    if x is not None and left - 1e-6 <= x <= right + 1e-6 and bottom - 1e-6 <= y <= top + 1e-6]
            if len(near) != 1:
                return None
            sub[near[0]]['links'].append(link)
    return sub


def _inked(table, sub, prof):
    """(left, right, bottom, top) in layout units of everything printed for each sub table:
    block bodies, their text and labels, line corners and line labels."""
    from .check import check
    report = check(table, prof)
    g, s = report.geometry, report.geometry.s
    index = {id(link): i for i, link in enumerate(table['links'])}
    names = {lk.name: i for i, lk in enumerate(report.diagram.links)}
    out = []
    for piece in sub:
        ids = {b['id'] for b in piece['blocks']}
        mine = {index[id(link)] for link in piece['links']}
        boxes = [g.bodies[bid] for bid in ids if bid in g.bodies]
        boxes += [lb.box for lb in g.labels
                  if lb.owner.split()[0] in ids or names.get(lb.owner.split()[0]) in mine]
        xs = [v for b in boxes for v in (b.x0 / s, b.x1 / s)]
        ys = [v for b in boxes for v in (b.y0 / s, b.y1 / s)]
        for i in mine:
            for x, y in g.paths[i] or []:
                xs.append(x)
                ys.append(y)
        out.append((min(xs), max(xs), min(ys), max(ys)))
    return out


def panel_groups(table, groups, prof):
    """Put each group of a stacked controller (rearrange_apart, rearrange_cut: a controller, a
    piece cut at net labels, the protection chains) on its own pale panel, as papers frame the
    parts of a control figure, every row of panels as long as the figure is wide (owner
    2026-12-07: "每一块整体要加一个色块区分，色块尽量要等长，可以不等宽").

    Groups are kept in their order.  A group narrow enough to stand beside the one before it in
    the row goes there instead of under it, so a short piece fills a row rather than leaving most
    of a full-length panel empty; the panels of a row share its height, and each is lengthened by
    the same amount so the row ends where the longest row does.  Rows keep PANEL_GAP of paper
    between panels.  The panels' margins widen the figure a little, so a page-wide figure prints
    a few per cent smaller: a line then brought inside a block's 2 mm clearance has its middle
    run moved out (_nudge_gaps), and when that cannot be done the margins are halved once.
    Returns the new table, or None when the groups cannot be told apart or the panelled figure
    does not check (the stacked figure is then kept as it is)."""
    if len(groups) < 2:
        return None
    for pad in (PANEL_PAD, PANEL_PAD / 2):
        out = _panelled_rows(table, groups, prof, pad)
        if out is not None:
            return out
    return None


def _panelled_rows(table, groups, prof, pad):
    """panel_groups with ``pad`` between a panel's edge and what it holds."""
    from copy import deepcopy
    from .check import check
    out = deepcopy(table)
    sub = _split(out, groups)
    if sub is None:
        return None
    try:
        ink = _inked(out, sub, prof)
    except (KeyError, ValueError, IndexError):
        return None
    widths = [right - left for left, right, _, _ in ink]
    full = max(widths)
    rows = [[0]]
    for g in range(1, len(groups)):
        used = sum(widths[k] for k in rows[-1]) + (len(rows[-1]) + 1) * (2 * pad + PANEL_GAP) - PANEL_GAP
        if used + widths[g] + 2 * pad <= full + 2 * pad + 1e-6:
            rows[-1].append(g)
        else:
            rows.append([g])
    left = min(l for l, _, _, _ in ink)
    top = max(t for _, _, _, t in ink)
    out['regions'] = list(out.get('regions') or [])
    y = top + pad
    for row in rows:
        height = max(ink[g][3] - ink[g][2] for g in row)
        content = sum(widths[g] for g in row) + (len(row) - 1) * (2 * pad + PANEL_GAP)
        extra = (full - content) / len(row)
        x = left - pad
        for g in row:
            l, r, b, t = ink[g]
            # whole thousandths: a shift finer than the table's six decimals would round each point
            # its own way and move a line onto a block's clearance limit
            _shift(sub[g], round(x + pad - l, 3), round(y - pad - t, 3))
            length = widths[g] + extra + 2 * pad
            out['regions'].append({'from': [round(x, 6), round(y - height - 2 * pad, 6)],
                                   'to': [round(x + length, 6), round(y, 6)],
                                   'members': [b['id'] for b in sub[g]['blocks']]})
            x += length + PANEL_GAP
        y -= height + 2 * pad + PANEL_GAP
    if not _nudge_gaps(out, prof):
        return None
    report = check(out, prof)
    if report.errors or layout_issues(report, prof):
        return None
    before = check(table, prof)
    if _link_keys(out, prof.name, report) != _link_keys(table, prof.name, before):
        return None
    if route_quality(out, prof, report=report)[1] > route_quality(table, prof, report=before)[1]:
        return None
    return out


CAPTION_GAP = 0.05  # cm a nudged run keeps from the text under or over a block (_nudge_gaps)
CAPTION_ON = re.compile(r"text .* \((\S+) label\) sits on links\[(\d+)\]")


def _caption_hits(report):
    """(link index, caption box) of each line that runs through the text under or over a block."""
    boxes = {label.owner[:-len(' label')]: label.box for label in report.geometry.labels
             if label.owner.endswith(' label')}
    hits = []
    for warning in report.warnings:
        hit = CAPTION_ON.fullmatch(warning)
        if hit and hit.group(1) in boxes:
            hits.append((int(hit.group(2)), boxes[hit.group(1)]))
    return hits


def _nudge_gaps(table, prof, rounds=3, texts=False):
    """Move each middle run of a line that passes closer than its 2 mm clearance to a block
    (wire_gap_issues) straight out to the clearance the router keeps, its neighbouring runs
    lengthening or shortening to follow; a run from a port stays, the first run of a branch moves
    when its start can slide along the line it leaves.  A branch leaving the run moves with it
    when it leaves sideways (its first run only lengthens or shortens).  For a
    figure that a few per cent smaller print brought inside the limit (panel_groups).  ``texts``:
    a run through the text under or over a block (its caption, printed larger than the router
    saw it once stubs and labels widened the figure: weekly 101's "0.035 / 0.23" beside the
    rise into the AND) moves out of it the same way (rearrange).  Returns True when no line is
    left inside either and nothing else broke."""
    from ..figure_style import paper_profile
    from .check import check, wire_clearance

    def on(point, a, b):
        return (min(a[0], b[0]) - 1e-6 <= point[0] <= max(a[0], b[0]) + 1e-6
                and min(a[1], b[1]) - 1e-6 <= point[1] <= max(a[1], b[1]) + 1e-6)
    report = check(table, prof)
    initial_errors = set(report.errors)
    for _ in range(rounds):
        issues = wire_gap_issues(report, prof)
        captions = _caption_hits(report) if texts else []
        if not issues and not captions:
            return set(report.errors) <= initial_errors
        g, s = report.geometry, report.geometry.s
        pp = paper_profile(prof, report.diagram.raw)
        moved = False
        found = []
        for issue in issues:
            hit = CLEARANCE.fullmatch(issue)
            if not hit:
                return False
            i, bid = int(hit.group(1)), hit.group(2)
            found.append((i, g.bodies[bid], wire_clearance(report.diagram.block(bid), pp) + GAP_MARGIN, False))
        found += [(i, box, CAPTION_GAP + GAP_MARGIN, True) for i, box in captions]
        for i, body, gap, text in found:
            link, path = table['links'][i], g.paths[i]
            via = link.get('via') or []
            if not path or len(path) != len(via) + 2:
                return False
            branch = isinstance(link.get('from'), list)
            for k in range(0 if branch else 1, len(path) - 2):
                (x0, y0), (x1, y1) = path[k], path[k + 1]
                if abs(x0 - x1) < 1e-9:      # an upright run: out to the left or right
                    lo, hi, at, axis = min(y0, y1) * s, max(y0, y1) * s, x0 * s, 0
                    near, far, b0, b1 = body.x0, body.x1, body.y0, body.y1
                elif abs(y0 - y1) < 1e-9:
                    lo, hi, at, axis = min(x0, x1) * s, max(x0, x1) * s, y0 * s, 1
                    near, far, b0, b1 = body.y0, body.y1, body.x0, body.x1
                else:
                    return False
                # (a run moved here last round sits on the edge, up to the rounding of its corners)
                if hi <= b0 - gap + 1e-5 or lo >= b1 + gap - 1e-5 or at <= near - gap + 1e-5 or at >= far + gap - 1e-5:
                    continue
                if near < at < far and not text:
                    return False                  # through the block, not beside it
                # out the nearer side (a run through a caption: the side it is nearer)
                out = at >= far or (text and at - near > far - at)
                step = ((far + gap - at) if out else (near - gap - at)) / s
                if k == 0:
                    # a branch's first run moves only along the line it leaves (its start slides)
                    start, end = path[0][axis], path[0][axis] + step
                    if not any(abs(c[1 - axis] - path[0][1 - axis]) < 1e-4 and abs(d[1 - axis] - path[0][1 - axis]) < 1e-4
                               and min(c[axis], d[axis]) - 1e-6 <= min(start, end)
                               and max(start, end) <= max(c[axis], d[axis]) + 1e-6
                               for j, other in enumerate(g.paths) if j != i and other
                               for c, d in zip(other, other[1:])):
                        return False
                starts = []
                for j, other in enumerate(table['links']):
                    if j != i and isinstance(other.get('from'), list) and on(other['from'], path[k], path[k + 1]):
                        first = g.paths[j]
                        if not first or len(first) < 2 or abs(first[0][1 - axis] - first[1][1 - axis]) > 1e-9:
                            return False      # a branch along the run would be bent: leave it
                        starts.append(other['from'])
                for point in ((via[k - 1] if k else link['from']), via[k], *starts):
                    point[axis] = round(point[axis] + step, 6)
                moved = True
                break
        if not moved:
            return False
        report = check(table, prof)
    return (not wire_gap_issues(report, prof) and not (texts and _caption_hits(report))
            and set(report.errors) <= initial_errors)


def _restore_reads(table, reads, functions_before):
    """Put each net label's ``reads`` back after layout; a function block's output port may
    have been moved (offsets scaled with a stacked piece): follow it by its output's name."""
    from .ai_structure import endpoint
    after = table.get('functions') or {}
    for b in table['blocks']:
        ref = reads.get(b['id'])
        if ref is None:
            continue
        bid, side, offset = endpoint(ref)
        before = (functions_before.get(bid) or {}).get('out') or {}
        name = next((n for n, port in before.items()
                     if endpoint(f"{bid}.{port}")[1:] == (side, offset)), None)
        port = ((after.get(bid) or {}).get('out') or {}).get(name) if name else None
        b['reads'] = f"{bid}.{port}" if port else ref


def draft_layout(raw, parts=(), profile='ieee-double'):
    """The last resort when no layout checks: blocks in columns by signal order, every line
    port to port with at most two corners.  The figure is a draft (lines may cross blocks),
    but every link still names its two ports, so the controller reads exactly as written
    and simulates (check.Report.graph_errors is empty when only the drawing fails)."""
    from copy import deepcopy
    from .ai_structure import endpoint
    out = deepcopy(raw)
    blocks = {b['id']: b for b in out['blocks']}
    skip = {bid for part in parts for bid in part}
    succ = defaultdict(list)
    for link in out['links']:
        if isinstance(link.get('from'), str) and isinstance(link.get('to'), str):
            succ[link['from'].split('.')[0]].append(link['to'].split('.')[0])
    depth = {bid: 0 for bid in blocks}
    for _ in range(len(blocks)):            # longest path from a source, cycles cut by the bound
        changed = False
        for a, nxt in succ.items():
            for c in nxt:
                if c in depth and a in depth and depth[c] < depth[a] + 1 <= len(blocks):
                    depth[c], changed = depth[a] + 1, True
        if not changed:
            break
    columns = defaultdict(list)
    for bid, b in blocks.items():
        columns[(bid in skip, depth[bid])].append(bid)
    pitch_x, pitch_y, wrap = 2.6, 1.9, 6      # at most six columns side by side, then a new band
    keys = sorted(columns)
    band_rows, row0 = 0, 0
    for n, key in enumerate(keys):
        if n % wrap == 0 and n:
            row0 += band_rows + 1
            band_rows = 0
        for r, bid in enumerate(columns[key]):
            blocks[bid]['at'] = [round((n % wrap) * pitch_x, 3), round(-(row0 + r) * pitch_y, 3)]
        band_rows = max(band_rows, len(columns[key]))
    from .check import SIDE_DIR
    for link in out['links']:
        link.pop('via', None)
        if not (isinstance(link.get('from'), str) and isinstance(link.get('to'), str)):
            if link.get('open') and isinstance(link.get('from'), str):
                bid, side, offset = endpoint(link['from'])
                (x, y), (dx, dy) = blocks[bid]['at'], SIDE_DIR[side]
                w, h = (blocks[bid].get('size') or [0.5, 0.5])[:2]
                link['to'] = [round(x + offset if dy else x + dx * (w / 2 + 1.2), 6),
                              round(y + offset if dx else y + dy * (h / 2 + 1.2), 6)]
            continue
        link['via'] = _draft_route(blocks, link['from'], link['to'])
        if not link['via']:
            link.pop('via')
    out['regions'], out['texts'] = [], []
    return out


def _draft_route(blocks, start, end):
    """Corners of a line from port to port that stays horizontal / vertical whatever scale the
    figure prints at: a port's coordinate across its side (centre + offset) does not depend on
    the scale, only the one along its side does (a circle's radius is fixed on paper), so the
    corners use only the former."""
    from .ai_structure import endpoint
    (a, sa, oa), (c, sc, oc) = endpoint(start), endpoint(end)
    (xa, ya), (xc, yc) = blocks[a]['at'], blocks[c]['at']
    if sa in 'we' and sc in 'we':
        ya, yc = ya + oa, yc + oc
        if abs(ya - yc) < 1e-9:
            return []
        x = round((xa + xc) / 2 + 0.37, 6)
        return [[x, round(ya, 6)], [x, round(yc, 6)]]
    if sa in 'ns' and sc in 'ns':
        xa, xc = xa + oa, xc + oc
        if abs(xa - xc) < 1e-9:
            return []
        y = round((ya + yc) / 2 + 0.37, 6)
        return [[round(xa, 6), y], [round(xc, 6), y]]
    if sa in 'we':           # leaves sideways, enters from above or below
        return [[round(xc + oc, 6), round(ya + oa, 6)]]
    return [[round(xa + oa, 6), round(yc + oc, 6)]]
