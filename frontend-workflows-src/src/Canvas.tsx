import { useEffect, useState } from 'react';
import {
  applyEdgeChanges,
  applyNodeChanges,
  Background,
  Controls,
  Handle,
  MarkerType,
  MiniMap,
  Position,
  ReactFlow,
  type Edge,
  type Node,
  type NodeProps,
} from '@xyflow/react';
import type { StageNodeData } from './graph';

function StageNode({ data, selected }: NodeProps<Node<StageNodeData>>) {
  const { section, rows, isEnd } = data;
  return (
    <div className={`stage${selected ? ' selected' : ''}${section.IsStart ? ' start' : ''}`}>
      <Handle type="target" position={Position.Left} />
      <div className="stage-head">
        <span className="stage-title" title={section.Title}>
          {section.Title || '(без названия)'}
        </span>
        {section.IsStart && <span className="tag tag-start">старт</span>}
        {section.Branch && <span className="tag tag-branch">ветвление</span>}
        {isEnd && <span className="tag tag-end">конец</span>}
      </div>
      <ul className="stage-rows">
        {rows.length === 0 && <li className="row muted">нет вопросов</li>}
        {rows.map((r) => (
          <li className="row" key={r.id} title={`${r.kind}: ${r.text}`}>
            <span className="row-icon">{r.icon}</span>
            <span className="row-text">{r.text || r.kind}</span>
          </li>
        ))}
      </ul>
      {section.qbe && (
        <div className="stage-qbe" title="Действие (QBE) при прохождении этапа">
          ⚙ {section.qbe.name}
        </div>
      )}
      <Handle type="source" position={Position.Right} />
    </div>
  );
}

const nodeTypes = { stage: StageNode };

interface CanvasProps {
  nodes: Node<StageNodeData>[];
  edges: Edge[];
  viewKey: string;
  selectedId: string | null;
  editing: boolean;
  onSelect: (id: string | null) => void;
  onMove: (id: string, pos: { x: number; y: number }) => void;
  onConnect: (source: string, target: string) => void;
  onEdgesDelete: (edges: Edge[]) => void;
}

// ReactFlow wrapper. The parent owns the template and the positions; this keeps
// the transient state (a node mid-drag, selected edge) and reports changes up.
export function Canvas({ nodes, edges, viewKey, selectedId, editing, onSelect, onMove, onConnect, onEdgesDelete }: CanvasProps) {
  const [liveNodes, setLiveNodes] = useState(nodes);
  const [liveEdges, setLiveEdges] = useState<Edge[]>([]);

  useEffect(() => {
    setLiveNodes(nodes.map((n) => ({ ...n, selected: n.id === selectedId })));
  }, [nodes, selectedId]);
  useEffect(() => {
    setLiveEdges(
      edges.map((e) => ({
        ...e,
        markerEnd: { type: MarkerType.ArrowClosed },
        className: e.data?.kind === 'branch' ? 'edge-branch' : 'edge-next',
      }))
    );
  }, [edges]);

  return (
    <ReactFlow
      key={viewKey}
      nodes={liveNodes}
      edges={liveEdges}
      nodeTypes={nodeTypes}
      onNodesChange={(changes) => setLiveNodes((ns) => applyNodeChanges(changes, ns) as Node<StageNodeData>[])}
      onEdgesChange={(changes) => setLiveEdges((es) => applyEdgeChanges(changes, es))}
      onNodeDragStop={(_, n) => onMove(n.id, { x: n.position.x, y: n.position.y })}
      nodesConnectable={editing}
      onConnect={(c) => c.source && c.target && onConnect(c.source, c.target)}
      isValidConnection={(c) => c.source !== c.target}
      deleteKeyCode={editing ? 'Delete' : null}
      // Only a connection the user selected itself is deleted from the keyboard.
      // (A selected stage would otherwise drag all its connections along; stages
      // have their own delete button.)
      onBeforeDelete={async ({ edges: es }) => ({ nodes: [], edges: es.filter((e) => e.selected) })}
      onEdgesDelete={onEdgesDelete}
      elementsSelectable
      onNodeClick={(_, n) => onSelect(n.id)}
      onPaneClick={() => onSelect(null)}
      fitView
      fitViewOptions={{ padding: 0.15 }}
      minZoom={0.15}
      proOptions={{ hideAttribution: true }}
    >
      <Background gap={20} />
      <Controls showInteractive={false} />
      <MiniMap
        pannable
        zoomable
        className="minimap"
        nodeColor="#8a93a3"
        nodeStrokeWidth={0}
        maskColor="rgba(120,130,150,0.18)"
        style={{ width: 160, height: 100 }}
      />
    </ReactFlow>
  );
}
