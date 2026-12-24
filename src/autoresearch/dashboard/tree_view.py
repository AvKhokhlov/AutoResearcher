import html
import json
import shlex
import subprocess
import textwrap

CARD_WIDTH = 360
SCALE = 96.0
HEADER_HEIGHT = 46
METRIC_ROW_HEIGHT = 18
META_LABEL_HEIGHT = 15
META_LINE_HEIGHT = 15
STATUS_COLORS = {
    "completed": ("#f4fbf5", "#2e7d32"),
    "failed": ("#fff5f5", "#c62828"),
    "interrupted": ("#fff8ec", "#ef6c00"),
    "running": ("#f2f8ff", "#1565c0"),
    "planned": ("#f8f8f8", "#616161"),
}


def _clean(value):
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return f"{value:.4g}"
    return str(value)


def metric_value(snapshot, metric):
    metrics = snapshot.get("metrics") or {}
    if metric in metrics:
        return metrics.get(metric)
    observations = (snapshot.get("metric_observations") or {}).get(metric) or []
    if observations:
        values = [item.get("value") for item in observations if item.get("value") is not None]
        if values:
            return sum(values) / len(values)
    return None


def _format_metric(snapshot, metric, show_delta, snapshots):
    value = metric_value(snapshot, metric)
    text = _clean(value)
    if not show_delta or value is None:
        return text
    parents = snapshot.get("parents") or []
    if len(parents) != 1 or parents[0] not in snapshots:
        return text
    parent_value = metric_value(snapshots[parents[0]], metric)
    if parent_value is None:
        return text
    try:
        delta = float(value) - float(parent_value)
    except (TypeError, ValueError):
        return text
    sign = "+" if delta >= 0 else ""
    return f"{text} ({sign}{_clean(round(delta, 4))})"


def _wrap_lines(value, width=46, max_lines=5):
    text = _clean(value)
    lines = []
    for raw in text.splitlines() or [""]:
        lines.extend(textwrap.wrap(raw, width=width) or [""])
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        if lines[-1]:
            lines[-1] = lines[-1].rstrip() + "…"
    return lines


def _node_content(snapshot, experiment_id, metrics, metadata_fields, show_delta, snapshots):
    title = snapshot.get("name") or experiment_id
    metrics_rows = []
    for metric in metrics:
        metrics_rows.append(
            (
                metric,
                _format_metric(snapshot, metric, show_delta, snapshots),
            )
        )
    metadata_rows = []
    for field in metadata_fields:
        metadata_rows.append((field, _wrap_lines(snapshot.get(field))))
    if not metrics_rows:
        metrics_rows = [("", "no metrics selected")]
    if not metadata_rows:
        metadata_rows = [("", ["no metadata selected"])]

    metrics_height = HEADER_HEIGHT + len(metrics_rows) * METRIC_ROW_HEIGHT + 14
    metadata_height = HEADER_HEIGHT + 14
    for _field, lines in metadata_rows:
        metadata_height += META_LABEL_HEIGHT + len(lines) * META_LINE_HEIGHT + 5
    height = max(metrics_height, metadata_height, 128)
    height = min(height, 420)

    metrics_html = []
    for label, value in metrics_rows:
        if label:
            metrics_html.append(
                '<div class="metric-row">'
                f'<span class="metric-label">{html.escape(label)}</span>'
                f'<span class="metric-value">{html.escape(value)}</span>'
                "</div>"
            )
        else:
            metrics_html.append(f'<div class="empty-row">{html.escape(value)}</div>')

    metadata_html = []
    for field, lines in metadata_rows:
        if field:
            block = [
                '<div class="meta-block">',
                f'<div class="meta-label">{html.escape(field)}</div>',
                '<div class="meta-value">',
            ]
            for line in lines:
                block.append(f'<div class="meta-line">{html.escape(line)}</div>')
            block.append("</div></div>")
            metadata_html.append("".join(block))
        else:
            metadata_html.append(f'<div class="empty-row">{html.escape(lines[0])}</div>')

    fill, border = STATUS_COLORS.get(
        str(snapshot.get("status") or "").lower(), ("#ffffff", "#555555")
    )
    return {
        "id": experiment_id,
        "title": title,
        "metrics_html": "".join(metrics_html),
        "metadata_html": "".join(metadata_html),
        "width": CARD_WIDTH,
        "height": int(height),
        "fill": fill,
        "border": border,
    }


def _layout(nodes, snapshots):
    lines = [
        "digraph G {",
        "graph [rankdir=TB, nodesep=0.35, ranksep=0.55];",
        'node [shape=box, fixedsize=true, label=""];',
    ]
    for node in nodes:
        safe_id = node["id"].replace('"', '\\"')
        lines.append(
            f'"{safe_id}" [width={node["width"] / SCALE:.4f}, '
            f'height={node["height"] / SCALE:.4f}];'
        )
    for node in nodes:
        child_id = node["id"].replace('"', '\\"')
        for parent in snapshots[node["id"]].get("parents") or []:
            if parent in snapshots:
                safe_parent = parent.replace('"', '\\"')
                lines.append(f'"{safe_parent}" -> "{child_id}";')
    lines.append("}")
    result = subprocess.run(
        ["dot", "-Tplain"],
        input="\n".join(lines),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip()[:500])
    positions = {}
    edges = []
    for raw in result.stdout.splitlines():
        parts = shlex.split(raw)
        if not parts:
            continue
        if parts[0] == "node" and len(parts) >= 6:
            node_id = parts[1]
            try:
                x, y, width, height = (
                    float(parts[2]),
                    float(parts[3]),
                    float(parts[4]),
                    float(parts[5]),
                )
            except ValueError:
                continue
            positions[node_id] = {
                "x": x * SCALE,
                "y": y * SCALE,
                "width": width * SCALE,
                "height": height * SCALE,
            }
        elif parts[0] == "edge" and len(parts) >= 3:
            edges.append((parts[1], parts[2]))
    return positions, edges


def build_tree_component(
    snapshots,
    *,
    selected_id=None,
    metrics=None,
    metadata_fields=None,
    show_delta=True,
):
    nodes = [
        _node_content(
            snapshots[experiment_id],
            experiment_id,
            list(metrics or []),
            list(metadata_fields or []),
            show_delta,
            snapshots,
        )
        for experiment_id in sorted(snapshots)
    ]
    try:
        positions, edges = _layout(nodes, snapshots)
    except Exception as exc:
        return None, f"Tree layout failed: {exc}"
    max_y = max((pos["y"] + pos["height"] / 2 for pos in positions.values()), default=0.0)
    min_x = min((pos["x"] - pos["width"] / 2 for pos in positions.values()), default=0.0)
    max_x = max((pos["x"] + pos["width"] / 2 for pos in positions.values()), default=0.0)
    pad = 40
    canvas_width = int((max_x - min_x) + 2 * pad)
    canvas_height = int((2 * max_y) + 2 * pad)

    node_html = []
    for node in nodes:
        node_id = node["id"]
        pos = positions.get(node_id)
        if not pos:
            continue
        left = pos["x"] - pos["width"] / 2 - min_x + pad
        top = max_y - (pos["y"] + pos["height"] / 2) + pad
        selected = node_id == selected_id
        fill = "#fff1f1" if selected else node["fill"]
        border = "#e45756" if selected else node["border"]
        node_html.append(
            f'<div class="node mode-metrics{" selected" if selected else ""}" '
            f'id="node-{html.escape(node_id)}" data-id="{html.escape(node_id)}" '
            f'style="left:{left:.1f}px;top:{top:.1f}px;'
            f'width:{node["width"]}px;height:{node["height"]}px;'
            f'background:{fill};border-color:{border};">'
            f'<div class="node-header" title="{html.escape(node["title"])}">'
            f'<div class="node-title">{html.escape(node["title"])}</div>'
            f'<div class="node-id">{html.escape(node_id)}</div>'
            "</div>"
            f'<div class="node-body metrics">{node["metrics_html"]}</div>'
            f'<div class="node-body metadata">{node["metadata_html"]}</div>'
            "</div>"
        )

    edge_svg = []
    for parent, child in edges:
        if parent not in positions or child not in positions:
            continue
        ppos = positions[parent]
        cpos = positions[child]
        pleft = ppos["x"] - ppos["width"] / 2 - min_x + pad
        ptop = max_y - (ppos["y"] + ppos["height"] / 2) + pad
        x1 = pleft + ppos["width"] / 2
        y1 = ptop + ppos["height"]
        cleft = cpos["x"] - cpos["width"] / 2 - min_x + pad
        ctop = max_y - (cpos["y"] + cpos["height"] / 2) + pad
        x2 = cleft + cpos["width"] / 2
        y2 = ctop
        mid = (y1 + y2) / 2
        edge_svg.append(
            f'<path d="M {x1:.1f} {y1:.1f} C {x1:.1f} {mid:.1f}, '
            f'{x2:.1f} {mid:.1f}, {x2:.1f} {y2:.1f}" '
            'fill="none" stroke="#9e9e9e" stroke-width="1.5" '
            'marker-end="url(#arrow)"/>'
        )

    children_map = {
        experiment_id: sorted(
            child
            for child, snapshot in snapshots.items()
            if experiment_id in (snapshot.get("parents") or [])
        )
        for experiment_id in snapshots
    }
    all_ids = sorted(snapshots)
    payload = json.dumps({"children": children_map, "all": all_ids})

    document = f"""
<style>
  html, body {{ margin: 0; padding: 0; background: transparent; font-family: Arial, sans-serif; }}
  #viewport {{ position: relative; width: 100%; height: 680px; overflow: hidden;
    background: #fbfbfd; border: 1px solid #e3e3e8; border-radius: 10px; cursor: grab; }}
  #viewport.dragging {{ cursor: grabbing; }}
  #canvas {{ position: absolute; left: 0; top: 0; transform-origin: 0 0; }}
  #edges {{ position: absolute; left: 0; top: 0; pointer-events: none; }}
  .node {{ position: absolute; border: 2px solid #777; border-radius: 12px;
    box-shadow: 0 2px 8px rgba(0,0,0,.09); padding: 10px 12px; box-sizing: border-box;
    overflow: hidden; cursor: pointer; }}
  .node.selected {{ box-shadow: 0 0 0 3px rgba(228,87,86,.22), 0 4px 14px rgba(0,0,0,.16); }}
  .node-header {{ height: 34px; overflow: hidden; }}
  .node-title {{ font-size: 14px; font-weight: 700; white-space: nowrap;
    overflow: hidden; text-overflow: ellipsis; color: #1c1c1c; }}
  .node-id {{ font-size: 10px; color: #777; white-space: nowrap; overflow: hidden;
    text-overflow: ellipsis; margin-top: 2px; }}
  .node-body {{ display: none; margin-top: 4px; }}
  .node.mode-metrics .metrics {{ display: block; }}
  .node.mode-metadata .metadata {{ display: block; }}
  .metric-row {{ display: flex; justify-content: space-between; gap: 12px;
    font-size: 11.5px; line-height: 18px; }}
  .metric-label {{ color: #555; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  .metric-value {{ font-weight: 600; color: #222; white-space: nowrap; }}
  .meta-block {{ margin-bottom: 4px; }}
  .meta-label {{ font-size: 10px; color: #777; text-transform: uppercase; letter-spacing: .03em;
    line-height: 15px; }}
  .meta-line {{ font-size: 11.5px; line-height: 15px; color: #222; white-space: nowrap;
    overflow: hidden; text-overflow: ellipsis; }}
  .empty-row {{ font-size: 11px; color: #888; line-height: 18px; }}
  .controls {{ position: absolute; top: 10px; right: 10px; display: flex; gap: 6px; z-index: 10; }}
  .controls button {{ border: 1px solid #d0d0d8; background: #fff; border-radius: 7px;
    width: 32px; height: 30px; font-size: 15px; cursor: pointer; }}
  .controls button.wide {{ width: auto; padding: 0 10px; font-size: 12px; }}
  #hint {{ position: absolute; left: 10px; bottom: 8px; font-size: 11px; color: #888;
    background: rgba(255,255,255,.85); padding: 3px 7px; border-radius: 6px; z-index: 9; }}
  #menu {{ position: fixed; display: none; z-index: 100; min-width: 245px; background: #fff;
    border: 1px solid #d6d6de; border-radius: 9px; box-shadow: 0 8px 26px rgba(0,0,0,.16);
    padding: 6px; font-size: 12px; }}
  .menu-title {{ font-weight: 700; padding: 5px 8px 7px; color: #333; font-size: 12px;
    border-bottom: 1px solid #eee; margin-bottom: 4px; white-space: nowrap; overflow: hidden;
    text-overflow: ellipsis; max-width: 270px; }}
  .menu-section {{ font-size: 10px; color: #888; padding: 5px 8px 2px; text-transform: uppercase; }}
  .menu-item {{ padding: 6px 8px; border-radius: 6px; cursor: pointer; color: #222; }}
  .menu-item:hover {{ background: #f1f3f7; }}
</style>
<div id="viewport">
  <div id="canvas" style="width:{canvas_width}px;height:{canvas_height}px;">
    <svg id="edges" width="{canvas_width}" height="{canvas_height}"
      viewBox="0 0 {canvas_width} {canvas_height}">
      <defs>
        <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6"
          markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 0 L 10 5 L 0 10 z" fill="#9e9e9e"></path>
        </marker>
      </defs>
      {''.join(edge_svg)}
    </svg>
    {''.join(node_html)}
  </div>
  <div class="controls">
    <button id="zoom-in" title="Zoom in">+</button>
    <button id="zoom-out" title="Zoom out">−</button>
    <button id="fit" class="wide" title="Fit tree">Fit</button>
  </div>
  <div id="hint">Drag background to pan · wheel to zoom · click to highlight ·
    right-click node for metrics/metadata</div>
  <div id="menu"></div>
</div>
<script>
(() => {{
  const data = {payload};
  const viewport = document.getElementById('viewport');
  const canvas = document.getElementById('canvas');
  const menu = document.getElementById('menu');
  const canvasWidth = {canvas_width};
  const canvasHeight = {canvas_height};
  let scale = 1, tx = 0, ty = 0;
  let dragging = false, moved = false, startX = 0, startY = 0, startTx = 0, startTy = 0;
  const storageKey = 'ar-tree-modes-v1';
  const saved = (() => {{
    try {{ return JSON.parse(localStorage.getItem(storageKey) || '{{}}'); }}
    catch (e) {{ return {{}}; }}
  }})();

  function applyTransform() {{
    canvas.style.transform = `translate(${{tx}}px,${{ty}}px) scale(${{scale}})`;
  }}
  function fit() {{
    const vw = viewport.clientWidth;
    const vh = viewport.clientHeight;
    const s = Math.min(vw / canvasWidth, vh / canvasHeight) * 0.92;
    scale = Math.min(Math.max(s, 0.08), 1.15);
    tx = (vw - canvasWidth * scale) / 2;
    ty = (vh - canvasHeight * scale) / 2;
    applyTransform();
  }}
  function zoomAt(factor, clientX, clientY) {{
    const rect = viewport.getBoundingClientRect();
    const px = clientX - rect.left;
    const py = clientY - rect.top;
    const worldX = (px - tx) / scale;
    const worldY = (py - ty) / scale;
    const newScale = Math.min(Math.max(scale * factor, 0.06), 3.0);
    tx = px - worldX * newScale;
    ty = py - worldY * newScale;
    scale = newScale;
    applyTransform();
  }}
  function descendants(id) {{
    const out = [id];
    const queue = [id];
    while (queue.length) {{
      const cur = queue.shift();
      for (const child of (data.children[cur] || [])) {{
        if (!out.includes(child)) {{ out.push(child); queue.push(child); }}
      }}
    }}
    return out;
  }}
  function setMode(ids, mode) {{
    for (const id of ids) {{
      const el = document.getElementById('node-' + id);
      if (!el) continue;
      el.classList.toggle('mode-metrics', mode === 'metrics');
      el.classList.toggle('mode-metadata', mode === 'metadata');
      saved[id] = mode;
    }}
    try {{ localStorage.setItem(storageKey, JSON.stringify(saved)); }} catch (e) {{}}
  }}
  function hideMenu() {{ menu.style.display = 'none'; }}
  function addItem(text, onClick) {{
    const item = document.createElement('div');
    item.className = 'menu-item';
    item.textContent = text;
    item.addEventListener('click', (event) => {{
      event.stopPropagation();
      onClick();
      hideMenu();
    }});
    menu.appendChild(item);
  }}
  function showMenu(event, id) {{
    event.preventDefault();
    event.stopPropagation();
    menu.innerHTML = '';
    const title = document.createElement('div');
    title.className = 'menu-title';
    title.textContent = id;
    menu.appendChild(title);
    const ids = {{
      node: [id],
      subtree: descendants(id),
      all: data.all,
    }};
    for (const [mode, label] of [['metrics', 'Metrics'], ['metadata', 'Metadata']]) {{
      const section = document.createElement('div');
      section.className = 'menu-section';
      section.textContent = label;
      menu.appendChild(section);
      addItem(label + ' — this node', () => setMode(ids.node, mode));
      addItem(label + ' — subtree', () => setMode(ids.subtree, mode));
      addItem(label + ' — all nodes', () => setMode(ids.all, mode));
    }}
    menu.style.display = 'block';
    const rect = menu.getBoundingClientRect();
    let left = event.clientX;
    let top = event.clientY;
    if (left + rect.width > window.innerWidth - 8) left = window.innerWidth - rect.width - 8;
    if (top + rect.height > window.innerHeight - 8) top = window.innerHeight - rect.height - 8;
    menu.style.left = Math.max(4, left) + 'px';
    menu.style.top = Math.max(4, top) + 'px';
  }}

  for (const node of document.querySelectorAll('.node')) {{
    const id = node.dataset.id;
    if (saved[id] === 'metadata') {{
      node.classList.remove('mode-metrics');
      node.classList.add('mode-metadata');
    }}
    node.addEventListener('contextmenu', (event) => showMenu(event, id));
    node.addEventListener('click', (event) => {{
      if (moved || event.button !== 0) return;
      event.stopPropagation();
      for (const other of document.querySelectorAll('.node.selected')) {{
        if (other !== node) other.classList.remove('selected');
      }}
      node.classList.add('selected');
    }});
  }}

  viewport.addEventListener('mousedown', (event) => {{
    if (event.button !== 0) return;
    if (event.target.closest('.controls') || event.target.closest('#menu')) return;
    if (event.target.closest('.node')) return;
    dragging = true;
    moved = false;
    startX = event.clientX;
    startY = event.clientY;
    startTx = tx;
    startTy = ty;
    viewport.classList.add('dragging');
  }});
  window.addEventListener('mousemove', (event) => {{
    if (!dragging) return;
    const dx = event.clientX - startX;
    const dy = event.clientY - startY;
    if (Math.abs(dx) + Math.abs(dy) > 3) moved = true;
    tx = startTx + dx;
    ty = startTy + dy;
    applyTransform();
  }});
  window.addEventListener('mouseup', () => {{
    dragging = false;
    viewport.classList.remove('dragging');
    setTimeout(() => {{ moved = false; }}, 0);
  }});
  viewport.addEventListener('wheel', (event) => {{
    event.preventDefault();
    zoomAt(Math.exp(-event.deltaY * 0.0015), event.clientX, event.clientY);
  }}, {{ passive: false }});
  window.addEventListener('click', hideMenu);
  window.addEventListener('keydown', (event) => {{ if (event.key === 'Escape') hideMenu(); }});
  window.addEventListener('resize', fit);
  document.getElementById('zoom-in').addEventListener('click', (event) => {{
    event.stopPropagation();
    const rect = viewport.getBoundingClientRect();
    zoomAt(1.25, rect.left + rect.width / 2, rect.top + rect.height / 2);
  }});
  document.getElementById('zoom-out').addEventListener('click', (event) => {{
    event.stopPropagation();
    const rect = viewport.getBoundingClientRect();
    zoomAt(0.8, rect.left + rect.width / 2, rect.top + rect.height / 2);
  }});
  document.getElementById('fit').addEventListener('click', (event) => {{
    event.stopPropagation();
    fit();
  }});
  fit();
}})();
</script>
"""
    return document, 720
