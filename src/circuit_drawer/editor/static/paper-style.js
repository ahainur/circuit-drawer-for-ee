// Where a frame's shadow goes: into `own`, or into a layer before the earlier frame beside it that it
// would otherwise fall on. `nodes` holds the first node drawn for each frame (geometry.shadows_under).
function shadowLayer(el, parent, nodes, under, own) {
  const next = under == null ? null : nodes[under];
  if (!next) return own;
  const layer = el('g', {'pointer-events': 'none', 'data-frame-shadow': ''}, parent);
  parent.insertBefore(layer, next);
  return layer;
}
// Draw the same inset bands as TikZ in printed centimetres, also for unequal axes.
function drawPaperInset(el, parent, x, y, width, height, decoration, outline) {
  if (!decoration?.inset?.length) return;
  const [sx, sy] = decoration.scale;
  const group = el('g', {transform: `translate(${x} ${y}) scale(${1/sx} ${1/sy})`,
    'pointer-events': 'none', 'aria-hidden': 'true', 'data-paper-inset': ''}, parent);
  for (const band of decoration.inset) {
    const attrs = {fill:'none', stroke:'black', 'stroke-opacity':band.opacity, 'stroke-width':band.width};
    if (outline) {
      const rect = [band.depth, -height*sy+band.depth, width*sx-band.depth, -band.depth];
      regionShape(group, rect, {rx:band.radius, ry:band.radius}, outline, attrs);
    } else {
      el('rect', {x: band.depth, y: band.depth, width: width*sx - 2*band.depth,
        height: height*sy - 2*band.depth, rx: band.radius, ry: band.radius, ...attrs}, group);
    }
  }
}
// The colour preset menu of both figure ribbons: 原配色 and the presets, the look of a reference picture
// when the project has one, the swatches of the one in use, and one line saying what it did (style_presets.summary).
function stylePresetMenu(figure) {
  const select = document.getElementById('figureStyle');
  const used = figure.preset?.style || '';
  const presets = [...(figure.presets || [])];
  if (figure.preset?.reference) presets.push({id: used, name: figure.preset.name === '参考图' ? '照参考图' : `参考图：${figure.preset.name}`, colors: figure.preset.colors});
  select.replaceChildren(...[{id: '', name: '原配色'}, ...presets].map(preset => {
    const option = document.createElement('option');
    option.value = preset.id;
    option.textContent = window.cdI18n?.translate(preset.name) || preset.name;
    return option;
  }));
  select.value = used;
  document.getElementById('figureSwatch').replaceChildren(
    ...(presets.find(preset => preset.id === used)?.colors || []).map(color => {
      const box = document.createElement('i');
      box.style.background = color;
      return box;
    }));
  const note = document.getElementById('figureStyleNote');
  note.hidden = !figure.preset;
  note.replaceChildren(...(figure.preset?.lines || []).map(line => {
    const span = document.createElement('span');
    span.textContent = window.cdI18n?.translate(line) || line;
    return span;
  }));
}
