"""Show repeated circuits according to their actual terminal relationships.

Parallel branches share an expanded front. Series stages are all visible,
each with its own source. Ambiguous connections decline this composition.
"""
from collections import defaultdict
from copy import deepcopy

from .figure_style import PAPER_HEIGHT_CM, publication_label
from .geometry import Box, STACK_CORNER_GAP, Scale, footprint, scaled, text_size
from .layout import Annotation, Layout
from .modules import instance_detail
from .validate import LabelIssue, check, extent
from .waveforms import _text

# Printed centimetres. The exposed header fits a 9 pt identifier above the
# preceding sheet. Equal offsets also leave room for verified 45 degree taps.
STEP = .62
PAD = .34
STUB = .24
TAP_LABEL_GAP = .10  # Keep a printed millimetre between a subscript and the next return tap.


def _require(condition):
    if not condition:
        raise ValueError("端口位置、分支或可用空间不适合在前层直接展开")


class _OutsideFallback(Exception):
    """Only an optional placement was infeasible. Rebuild the external row."""


class _Front:
    def __init__(self, raw, data, checked, prof, colors):
        self.spec, self.data, self.prof = raw["modules"], data, prof
        self.colors = colors
        self.pitch = STEP
        self.nets, _, assembly = checked
        self.ports = defaultdict(dict)
        for public, ref in assembly.port_refs.items():
            owner, name = public.rsplit(".", 1)
            self.ports[owner][name] = ref
        self.sheet = Layout("Stacked power circuit")
        self.sheet.extra.update(drawing_scale=[1, 1], regions=[])
        self.expected = set()
        self.depth = {}

    def net(self, ref):
        return min([ref, *self.nets[ref]])

    def terminal(self, ref, at, *, bare=True):
        self.sheet.add(ref[:-2], "port", p=at, bare=bare)
        self.sheet.netlist[ref] = self.net(ref)

    def device(self, element, pins, *, owner="", side=None, label=None):
        name = owner+"/"+element.id if owner else element.id
        placed = self.sheet.add(name, element.kind, label or publication_label(element.label),
                       side or element.label_pos, **pins, **deepcopy(element.opts))
        for pin in pins:
            ref = f"{name}.{pin}"
            self.sheet.netlist[ref] = self.net(ref)
        return placed

    def layout(self, owner):
        sheet = instance_detail(self.spec, owner, paper_labels=True, prof=self.prof)
        _require(not any(sheet.extra.get(k) for k in
                         ("blocks", "meters", "callouts", "no_connect", "images", "regions")))
        _require(not sheet.annotations and {owner+"/"+e.id+".p" for e in sheet.elements if e.kind == "port"}
                 == set(self.ports[owner].values()))
        return sheet

    def copy_front(self, owner, *, band=None, top=None):
        """Preserve the measured layout, including wire hops and terminal order."""
        source = self.layout(owner)
        for el in source.elements:
            if el.kind == "port":
                el.label, el.opts = None, {"bare": True}
        report = check(source, self.prof)
        _require(report.ok)
        scale = report.scale
        box = extent(source, scale, self.prof)
        if band is not None and box.y1-box.y0 > band:
            # Compact only the distance between rows on the derived copy.
            # Symbols and text keep their original printed dimensions.
            source.extra["drawing_scale"] = [scale.x, scale.y*band/(box.y1-box.y0)]
            fitted = check(source, self.prof)
            _require(fitted.ok)
            scale = fitted.scale
            box = extent(source, scale, self.prof)
        offset = 0 if top is None else top-box.y1

        def locate(point):
            x, y = scaled(point, scale)
            return x, y+offset

        self.expected.update(r for r in self.nets if r.startswith(owner+"/"))
        for el in source.elements:
            self.device(el, {k: locate(p) for k, p in el.pins.items()}, owner=owner)
        for w in source.wires:
            self.sheet.wire(*(locate(p) for p in w))
        for p in source.hops:
            self.sheet.hop(locate(p))
        points = {name: self.sheet.element(ref[:-2]).pins["p"] for name, ref in self.ports[owner].items()}
        return box, points

    def backdrop(self, owners, left, bottom, right, top):
        tones = self.colors["layers"]
        for j in reversed(range(len(owners))):
            x, y = left+j*self.pitch, top+j*self.pitch
            self.sheet.extra["regions"].append({
                "id": f"layer{j}", "from": [x, bottom+j*self.pitch], "to": [right+j*self.pitch, y],
                "fill": tones[j % len(tones)], "border": "none", "shadow": True, "corner_radius": .14})
            name = _text(owners[j])
            width = text_size(name, 9)[0]
            _require(width+2*PAD < right-left)
            self.sheet.annotations.append(Annotation((x+PAD+width/2, y-STEP/2), name,
                                                     size=9, font_weight="bold"))

    def riser(self, owners, names, x, y, *, stub=STUB):
        """Trace a verified common rail between exposed edges."""
        _require(len({self.net(self.ports[o][n]) for o in owners for n in names}) == 1)
        points = []
        for j, owner in enumerate(owners):
            edge = (x+j*self.pitch, y+j*self.pitch)
            tap = (edge[0]+stub, edge[1])
            # The visible branch already includes the real port(s). The
            # hidden one may have two public names for one return conductor.
            if j:
                for name in names:
                    self.terminal(self.ports[owner][name], edge, bare=False)
                self.sheet.wire(edge, tap)
            pin = f"@tap{len(self.sheet.elements)}.p"
            self.sheet.add(pin[:-2], "port", p=tap, bare=True)
            self.sheet.netlist[pin] = self.net(self.ports[owner][names[0]])
            points.append(tap)
        self.sheet.wire(*points)
        return points

    def paired(self, groups):
        """Pair a two-terminal source with its branch by a private net.

        Only the shared return leaves the sheet. A source connected to two
        branches, or a private node with any third tap, cannot be folded.
        """
        _require(not self.data["parts"] and len(groups) == 2)
        def source(group):
            parts = [e for e in self.layout(group["instances"][0]).elements if e.kind != "port"]
            if len(parts) == 1 and parts[0].kind in ("vac", "V", "I"):
                return parts[0]
        sources = [(g, source(g)) for g in groups]
        _require(sum(e is not None for _, e in sources) == 1)
        supply, symbol = next((g, e) for g, e in sources if e)
        branch = next(g for g, e in sources if not e)
        owners = branch["instances"]
        _require(len(owners) == len(supply["instances"]) and len(owners) > 1)

        def pair(group):
            one = self.ports[group["instances"][0]]
            _require(len(one) == 2 and len(group["shared"]) == 1)
            common = group["shared"][0]
            private = next(k for k in one if k != common)
            by_net = {self.net(self.ports[o][private]): o for o in group["instances"]}
            _require(len(by_net) == len(owners))
            return common, private, by_net

        common, private, nodes = pair(branch)
        negative, positive, by_net = pair(supply)
        neutral = self.net(self.ports[owners[0]][common])
        _require(nodes.keys() == by_net.keys() and neutral not in nodes
                 and all(self.net(self.ports[o][negative]) == neutral for o in by_net.values()))
        main = owners[0]
        src = by_net[self.net(self.ports[main][private])]
        box, ports = self.copy_front(main)
        (x0, y), (x1, end) = ports[private], ports[common]
        _require(abs(y-end) < 1e-7 and x0 < x1)
        # The two source pins must have their original polarity even if the
        # positive port was authored below the negative one.
        sx, low = box.x0-.74, min(box.y0-.7, y-1.45)
        upper, lower = (sx, y), (sx, low)
        self.expected.update(r for r in self.nets if r.startswith(src+"/"))
        self.terminal(self.ports[src][positive], upper)
        self.terminal(self.ports[src][negative], lower)
        pins = {p: lower if self.net(f"{src}/{symbol.id}.{p}") == neutral else upper for p in symbol.pins}
        _require(len(set(pins.values())) == 2)
        label = publication_label(symbol.label) or _text(src)
        self.device(symbol, pins, owner=src, side="left", label=label)
        left = sx-.56-text_size(label, self.prof.font_pt)[0]
        turn, right = box.x1+.28, box.x1+.78
        self.backdrop(owners, left, low-PAD, right, box.y1+STEP+.06)
        self.sheet.wire(upper, (x0, y))
        self.sheet.wire((x1, y), (turn, y), (turn, low))
        # Rear source returns share the same physical terminal as their
        # own folded branch. Private feed nets remain inside that block.
        for j, owner in enumerate(owners[1:], 1):
            paired = by_net[self.net(self.ports[owner][private])]
            self.terminal(self.ports[paired][negative], (right+j*STEP, low+j*STEP))
        taps = self.riser(owners, [common], right, low)
        self.sheet.wire(lower, (turn, low), taps[0])
        last = taps[-1]
        tail = (last[0]+.53, last[1])
        self.sheet.wire(last, tail)
        self.sheet.add("@neutral", "port", _text(self.data["names"][neutral]), "right", p=tail)
        self.sheet.netlist["@neutral.p"] = neutral

    def fed(self, group, prefer_depth):
        """Fit two-terminal sources and loads around a common-return module."""
        owners = group["instances"]
        main = owners[0]
        refs = self.ports[main]
        _require(len(refs) in (3, 4))
        box, ports = self.copy_front(main)
        low = min(y for x, y in ports.values())
        bottom = [k for k, (x, y) in ports.items() if y == low]
        high = sorted((pt, k) for k, pt in ports.items() if pt[1] > low)
        _require(len(high) == 2 and set(bottom) <= set(group["shared"]))
        ((x0, top), feed), ((x1, out), output) = high
        _require(feed in group["shared"] and x0 < x1 and top >= out)
        common, supply = self.net(refs[bottom[0]]), self.net(refs[feed])
        _require(all(self.net(refs[k]) == common for k in bottom))
        outputs = [self.net(self.ports[o][output]) for o in owners]
        _require(len(set(outputs)) in (1, len(owners)) and common != supply
                 and not {common, supply}.intersection(outputs))
        sides = defaultdict(list)
        for part, nodes in self.data["parts"]:
            _require(set(nodes) == {"a", "b"} and common in nodes.values())
            sides[next(n for n in nodes.values() if n != common)].append((part, nodes))
        # A rising input must emerge above the preceding sheet. Use the
        # actual label extent and leave the upper lead clear of its corner.
        roof = max(top+.71, box.y1+.15)
        self.pitch = pitch = roof-top+.20
        _require(set(sides) == {supply, *outputs} and out-low > (len(owners)-1)*pitch+.22)
        left, right = box.x0-PAD, box.x1+PAD
        self.backdrop(owners, left, box.y0-PAD, right, roof)
        wire = self.sheet.wire

        def column(pair, x, y, side, *, return_y=low):
            part, nodes = pair
            pins = {p: (x, return_y if n == common else y) for p, n in nodes.items()}
            label = publication_label(part.label) or _text(part.id)
            return self.device(part, pins, label=label, side=side)

        def spacing(item):
            return max(1.15, text_size(item.label, self.prof.font_pt)[0]+.84)

        # A 45 degree line advances exactly as far as it rises. Starting
        # this far left clears every upper-left corner, including the front.
        reach = roof-top+STACK_CORNER_GAP
        rail, _ = self.riser(owners, [feed], left, top, stub=-reach)[0]
        wire((rail, top), (x0, top))
        in_x = rail-.61
        for pair in reversed(sides[supply]):
            gap = spacing(column(pair, in_x, top, "left"))
            wire((in_x, top), (rail, top))
            rail, in_x = in_x, in_x-gap
        taps = self.riser(owners, bottom, right, low, stub=PAD+STACK_CORNER_GAP)
        first = taps[0]
        xs = sorted({ports[k][0] for k in bottom})
        wire((rail, low), (xs[0], low))
        wire((xs[-1], low), first)
        if len(set(outputs)) == 1:
            x = right+(len(owners)-1)*pitch+1.04
            origin = self.riser(owners, [output], right, out, stub=PAD+STACK_CORNER_GAP)[0]
            wire((x1, out), origin)
            starts = [(origin, outputs[0])]
        else:
            x = first[0]+(len(owners)-1)*pitch+PAD
            starts = [((x1, out), outputs[0])]
            for j, owner in enumerate(owners[1:], 1):
                start = (right+j*pitch, out+j*pitch)
                self.terminal(self.ports[owner][output], start, bare=False)
                starts.append((start, outputs[j]))
            if prefer_depth and all(len(sides[node]) == 1 for node in outputs):
                # Each private net owns one device. Use its actual return tap and
                # preserve pin polarity even when the external parts are reordered.
                scale = Scale(*self.sheet.extra["drawing_scale"])
                for j, ((start, node), (tap_x, tap_y)) in enumerate(zip(starts, taps, strict=True)):
                    wire(start, (tap_x, start[1]))
                    item = column(sides[node][0], tap_x, start[1], "right", return_y=tap_y)
                    self.depth[item.id] = j
                    labels = footprint(item, scale, self.prof).labels
                    if labels and "label_offset" not in item.opts:
                        dy = tap_y + pitch + TAP_LABEL_GAP - labels[0].y0
                        if 0 < dy < PAD:
                            item.opts["label_offset"] = [0, dy]
                return
        # A shared output, multiple loads per net or a failed projection
        # uses the original row beyond the last layer.
        for start, node in starts:
            for pair in sides[node]:
                y = start[1]
                wire(start, (x, y))
                gap = spacing(column(pair, x, y, "right"))
                start = (x, y)
                x += gap
        wire(first, (start[0], low))

    def series(self, group):
        """An oriented series string of floating outputs, each fed separately.

        Follow the unique chain, not the drawing or the order of instances.
        Stage order is the message here. Show every stage in a separate
        band with its private supply. Only the common load stays outside.
        """
        owners = group["instances"]
        drawing = self.layout(owners[0])
        points = {k: drawing.element(ref.split("/", 1)[1][:-2]).pins["p"]
                  for k, ref in self.ports[owners[0]].items()}
        _require(len(points) == 4)
        left_p, left_n, right_p, right_n = sorted(points, key=lambda k: (points[k][0], -points[k][1]))
        _require(points[left_p][0] == points[left_n][0] < points[right_p][0] == points[right_n][0])

        def node(owner, name):
            return self.net(self.ports[owner][name])

        starts = {node(o, right_p): o for o in owners}
        ends = {node(o, right_n) for o in owners}
        heads = starts.keys()-ends
        _require(len(heads) == 1 and len(starts) == len(ends) == len(owners))
        order = []
        owner = starts[next(iter(heads))]
        while owner is not None:
            _require(owner not in order)
            order.append(owner)
            owner = starts.get(node(owner, right_n))
        _require(len(order) == len(owners))
        main = order[0]
        poles = {node(main, right_p), node(order[-1], right_n)}
        inputs = [{node(o, left_p), node(o, left_n)} for o in order]
        _require(len(set.union(*inputs)) == 2*len(order) and not set.union(*inputs).intersection(starts.keys() | ends))
        sources, loads = [], []
        for part, nodes in self.data["parts"]:
            _require(set(nodes) == {"a", "b"})
            if set(nodes.values()) == poles:
                loads.append((part, nodes))
            else:
                _require(part.kind in ("V", "I", "vac") and set(nodes.values()) in inputs)
                sources.append((part, nodes))
        _require(loads and len(sources) == len(order))
        # Each stage has two internal margins. Reserve one centimetre
        # for the caption and surrounding trim, plus a gutter per row.
        gutter = .38
        band = (PAPER_HEIGHT_CM-1+gutter)/len(order)-2*PAD-gutter
        _require(band > 0)
        label_width = max(text_size(publication_label(e.label) or _text(e.id),
                                    self.prof.font_pt)[0] for e, _ in sources)
        wire = self.sheet.wire
        previous = None
        row_top = 0.
        for j, owner in enumerate(order):
            box, pt = self.copy_front(owner, band=band, top=row_top)
            bottom = row_top-(box.y1-box.y0)
            sx = box.x0-.76
            left = sx-.52-label_width
            right = box.x1+PAD
            title = _text(group["title"]+" "+owner)
            width = text_size(title, 9)[0]
            _require(left+2*PAD+width < pt[right_p][0])
            self.sheet.extra["regions"].append({
                "id": f"stage{j}", "from": [left, bottom-PAD], "to": [right, row_top+PAD],
                "border": "none", "shadow": True, "corner_radius": .14,
                "fill": self.colors["zones"][j % len(self.colors["zones"])]})
            self.sheet.annotations.append(Annotation((left+PAD+width/2, row_top-.06), title,
                                                     size=9, font_weight="bold"))
            source = [(e, n) for e, n in sources if set(n.values()) == inputs[j]]
            _require(len(source) == 1)
            part, nodes = source[0]
            feed = {}
            for name in (left_p, left_n):
                xy = pt[name]
                feed[node(owner, name)] = (sx, xy[1])
                wire((sx, xy[1]), xy)
            self.device(part, {p: feed[n] for p, n in nodes.items()}, side="left",
                        label=publication_label(part.label) or _text(part.id))
            # The two adjoining terminals really share one net. A straight
            # segment preserves it without a shared vertical bus or a U-turn.
            if previous is None:
                start = pt[right_p]
            else:
                wire(previous, pt[right_p])
            previous = pt[right_n]
            for name, dy in ((right_p, -PAD), (right_n, PAD)):
                x, y = pt[name]
                self.sheet.text((x-PAD, y+dy), _text(name))
            row_top = bottom-2*PAD-gutter
        x = right+1.20
        prior = previous
        for part, nodes in loads:
            label = publication_label(part.label) or _text(part.id)
            wire(start, (x, start[1]))
            wire(prior, (x, prior[1]))
            start, prior = (x, start[1]), (x, prior[1])
            self.device(part, {p: start if n == node(main, right_p) else prior for p, n in nodes.items()},
                        side="right", label=label)
            x += text_size(label, self.prof.font_pt)[0]+.87

    def render(self, *, prefer_depth=False):
        groups = self.data["groups"]
        for part, _ in self.data["parts"]:
            self.expected.update(part.id+"."+p for p in part.pins)
        if len(groups) == 1 and not groups[0]["shared"]:
            self.series(groups[0])
        elif len(groups) == 1:
            self.fed(groups[0], prefer_depth)
        else:
            self.paired(groups)
        result = check(self.sheet, self.prof)
        if self.depth and (not result.ok or any(isinstance(i, LabelIssue) for i in result.issues)):
            raise _OutsideFallback
        if not result.ok:
            raise ValueError("前层无法通过接线或间距检查。"+result.errors[0].message)
        if len(groups) == 1 and groups[0]["shared"]:
            # Normally clear every face. A proven private device moving with
            # its own layer can project onto empty fill behind it only.
            # The usual check above still rejects real collisions.
            faces = [Box(*scaled(r["from"], result.scale), *scaled(r["to"], result.scale))
                     for r in reversed(self.sheet.extra["regions"])]
            for part, _ in self.data["parts"]:
                fp = footprint(self.sheet.element(part.id), result.scale, self.prof)
                forbidden = faces[:self.depth[part.id]+1] if part.id in self.depth else faces
                if any(face.overlaps(box) for face in forbidden for box in fp.bodies + fp.labels):
                    if self.depth:
                        raise _OutsideFallback
                    raise ValueError(f"外部器件 {part.id} 或标注与模块叠层重叠")
        # One-to-one, both directions, on every represented pin including the
        # full front sheet. A matching source signature alone cannot prove this.
        _require(self.expected <= set(result.nets) and result.nets.keys() == self.sheet.netlist.keys())
        _require(all(self.net(r) == node for r, node in self.sheet.netlist.items() if not r.startswith("@")))
        pairs = {(original, result.nets[r]) for r, original in self.sheet.netlist.items()}
        _require(len(pairs) == len({v for _, v in pairs}) == len({k for k, _ in pairs}))
        return self.sheet.to_dict()


def project(raw, data, checked, prof, colors, *, prefer_depth=False):
    # Prefer zero displacement error between homologous taps. If symbols
    # or labels cannot fit, use the same external row as older saved sheets.
    if prefer_depth:
        try:
            return _Front(raw, data, checked, prof, colors).render(prefer_depth=True)
        except _OutsideFallback:
            pass
    return _Front(raw, data, checked, prof, colors).render()
