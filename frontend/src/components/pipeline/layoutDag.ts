/**
 * Pure DAG layout algorithm for module dependency graphs.
 * Computes layered column-depth layout, cubic Bézier edge paths, and cycle detection.
 */

export interface ModuleNode {
  id: string;
  order_index: number;
  title: string;
  status?: string | undefined;
  dependencies?: string[] | undefined;
  code_attempts?: number | undefined;
  manual_override?: boolean | undefined;
  kind?: string | undefined;
  risk_tags?: string[] | undefined;
  acceptance_criteria?: string[] | undefined;
  ladder_level?: number | undefined;
}

export interface PositionedNode extends ModuleNode {
  x: number;
  y: number;
  width: number;
  height: number;
  depth: number;
  layerIndex: number;
}

export interface PositionedEdge {
  from: string;
  to: string;
  path: string;
}

export interface DagLayoutResult {
  nodes: PositionedNode[];
  edges: PositionedEdge[];
  width: number;
  height: number;
  hasCycle: boolean;
}

export const NODE_WIDTH = 180;
export const NODE_HEIGHT = 56;
export const GAP_X = 48;
export const GAP_Y = 24;
export const PADDING_X = 24;
export const PADDING_Y = 24;

/**
 * Computes a layered DAG layout for module dependencies.
 * Columns represent longest-path depth from root dependencies.
 * Rows within each column are sorted by order_index.
 * Returns positioned nodes, cubic Bézier edge paths, canvas dimensions, and cycle status.
 */
export function layoutDag(modules: ModuleNode[]): DagLayoutResult {
  if (modules.length === 0) {
    return {
      nodes: [],
      edges: [],
      width: 0,
      height: 0,
      hasCycle: false,
    };
  }

  const nodeMap = new Map<string, ModuleNode>();
  for (const m of modules) {
    nodeMap.set(m.id, m);
  }

  // Build adjacency lists:
  // In dependency terms, if `v` depends on `u`, edge flows `u -> v` (u is prerequisite, v is dependent)
  const dependents = new Map<string, string[]>();
  const prereqs = new Map<string, string[]>();

  for (const m of modules) {
    dependents.set(m.id, []);
    prereqs.set(m.id, []);
  }

  let hasCycle = false;

  for (const m of modules) {
    const rawDeps = m.dependencies ?? [];
    for (const depId of rawDeps) {
      if (depId === m.id) {
        // Self cycle
        hasCycle = true;
        continue;
      }
      if (!nodeMap.has(depId)) {
        // Unknown external dependency: ignore for DAG positioning
        continue;
      }
      dependents.get(depId)!.push(m.id);
      prereqs.get(m.id)!.push(depId);
    }
  }

  // Deterministic order of nodes
  const sortedNodeIds = [...modules]
    .sort((a, b) => a.order_index - b.order_index || a.id.localeCompare(b.id))
    .map((m) => m.id);

  // Cycle detection and back-edge marking using 3-color DFS
  // 0 = unvisited, 1 = visiting (in recursion stack), 2 = visited
  const colors = new Map<string, number>();
  const backEdges = new Set<string>();

  function dfsDetectCycles(u: string): void {
    colors.set(u, 1);
    const nextList = dependents.get(u) ?? [];
    const sortedNext = [...nextList].sort((a, b) => {
      const na = nodeMap.get(a);
      const nb = nodeMap.get(b);
      return (na?.order_index ?? 0) - (nb?.order_index ?? 0) || a.localeCompare(b);
    });

    for (const v of sortedNext) {
      const vColor = colors.get(v) ?? 0;
      if (vColor === 1) {
        hasCycle = true;
        backEdges.add(`${u}->${v}`);
      } else if (vColor === 0) {
        dfsDetectCycles(v);
      }
    }
    colors.set(u, 2);
  }

  for (const id of sortedNodeIds) {
    if ((colors.get(id) ?? 0) === 0) {
      dfsDetectCycles(id);
    }
  }

  // Calculate longest-path depth in DAG (ignoring back edges)
  const depthMemo = new Map<string, number>();
  const visiting = new Set<string>();

  function computeDepth(v: string): number {
    if (depthMemo.has(v)) {
      return depthMemo.get(v)!;
    }
    if (visiting.has(v)) {
      return 0;
    }
    visiting.add(v);

    const validPrereqs = (prereqs.get(v) ?? []).filter((u) => !backEdges.has(`${u}->${v}`));
    let maxD = 0;
    for (const u of validPrereqs) {
      maxD = Math.max(maxD, computeDepth(u) + 1);
    }

    visiting.delete(v);
    depthMemo.set(v, maxD);
    return maxD;
  }

  for (const id of sortedNodeIds) {
    computeDepth(id);
  }

  // Group nodes into layers by depth
  const layers = new Map<number, ModuleNode[]>();
  let maxDepth = 0;

  for (const id of sortedNodeIds) {
    const d = depthMemo.get(id) ?? 0;
    if (d > maxDepth) maxDepth = d;
    if (!layers.has(d)) layers.set(d, []);
    layers.get(d)!.push(nodeMap.get(id)!);
  }

  // Sort nodes in each layer by order_index
  for (let d = 0; d <= maxDepth; d++) {
    const layer = layers.get(d);
    if (layer) {
      layer.sort((a, b) => a.order_index - b.order_index || a.id.localeCompare(b.id));
    }
  }

  // Position nodes
  const positionedNodes: PositionedNode[] = [];
  const posMap = new Map<string, PositionedNode>();
  let maxLayerSize = 0;

  for (let d = 0; d <= maxDepth; d++) {
    const nodesInLayer = layers.get(d) ?? [];
    if (nodesInLayer.length > maxLayerSize) {
      maxLayerSize = nodesInLayer.length;
    }
    nodesInLayer.forEach((mod, layerIndex) => {
      const x = PADDING_X + d * (NODE_WIDTH + GAP_X);
      const y = PADDING_Y + layerIndex * (NODE_HEIGHT + GAP_Y);
      const pNode: PositionedNode = {
        ...mod,
        x,
        y,
        width: NODE_WIDTH,
        height: NODE_HEIGHT,
        depth: d,
        layerIndex,
      };
      positionedNodes.push(pNode);
      posMap.set(mod.id, pNode);
    });
  }

  // Generate cubic Bézier edges
  const edges: PositionedEdge[] = [];

  for (const toNode of positionedNodes) {
    const validPrereqs = (prereqs.get(toNode.id) ?? []).filter(
      (u) => !backEdges.has(`${u}->${toNode.id}`)
    );
    const sortedPrereqs = [...validPrereqs].sort((a, b) => {
      const pa = posMap.get(a);
      const pb = posMap.get(b);
      return (pa?.order_index ?? 0) - (pb?.order_index ?? 0) || a.localeCompare(b);
    });

    for (const fromId of sortedPrereqs) {
      const fromNode = posMap.get(fromId);
      if (!fromNode) continue;
      const x1 = fromNode.x + NODE_WIDTH;
      const y1 = fromNode.y + NODE_HEIGHT / 2;
      const x2 = toNode.x;
      const y2 = toNode.y + NODE_HEIGHT / 2;

      const dx = Math.max(24, (x2 - x1) / 2);
      const cx1 = x1 + dx;
      const cy1 = y1;
      const cx2 = x2 - dx;
      const cy2 = y2;
      const path = `M ${x1} ${y1} C ${cx1} ${cy1}, ${cx2} ${cy2}, ${x2} ${y2}`;

      edges.push({
        from: fromId,
        to: toNode.id,
        path,
      });
    }
  }

  const width = PADDING_X * 2 + (maxDepth + 1) * NODE_WIDTH + maxDepth * GAP_X;
  const height =
    maxLayerSize > 0
      ? PADDING_Y * 2 + maxLayerSize * NODE_HEIGHT + (maxLayerSize - 1) * GAP_Y
      : 0;

  return {
    nodes: positionedNodes,
    edges,
    width,
    height,
    hasCycle,
  };
}
