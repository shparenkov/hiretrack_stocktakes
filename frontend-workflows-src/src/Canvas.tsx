import { createContext, useContext, useEffect, useState } from 'react';
import {
  applyEdgeChanges,
  applyNodeChanges,
  Background,
  BackgroundVariant,
  BaseEdge,
  Controls,
  EdgeLabelRenderer,
  getSmoothStepPath,
  Handle,
  MarkerType,
  MiniMap,
  Position,
  ReactFlow,
  type Edge,
  type EdgeProps,
  type Node,
  type NodeProps,
  useUpdateNodeInternals,
} from '@xyflow/react';
import { branchMinHeight, GRID, HANDLE_STEP, HANDLE_TOP, type StageNodeData } from './graph';

function StageNode({ id, data, selected }: NodeProps<Node<StageNodeData>>) {
  const { section, rows, isEnd } = data;
  const updateInternals = useUpdateNodeInternals();
  // output points appear/disappear when branches are added or the stage type changes
  const handleSig = section.Branch ? section.BranchOptions.map((b) => b.ID).join(',') : 'next';
  useEffect(() => updateInternals(id), [id, handleSig, updateInternals]);
  const minHeight = branchMinHeight(section);
  return (
    <div className={`stage${selected ? ' selected' : ''}${section.IsStart ? ' start' : ''}`} style={minHeight ? { minHeight } : undefined}>
      <Handle type="target" position={Position.Left} style={{ top: HANDLE_TOP }} />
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
      {section.Branch ? (
        <>
          {section.BranchOptions.map((b, i) => (
            <Handle
              key={b.ID}
              id={b.ID}
              type="source"
              position={Position.Right}
              className="handle-branch"
              style={{ top: HANDLE_TOP + HANDLE_STEP * i }}
            />
          ))}
          <Handle
            id="add"
            type="source"
            position={Position.Right}
            className="handle-add"
            title="Протяните к этапу, чтобы добавить ветку"
            style={{ top: HANDLE_TOP + HANDLE_STEP * section.BranchOptions.length }}
          />
        </>
      ) : (
        <Handle id="next" type="source" position={Position.Right} className="handle-next" style={{ top: HANDLE_TOP }} />
      )}
    </div>
  );
}

// Lets a selected connection show its own delete button (the edge component is
// rendered by ReactFlow, so the callback travels through context).
const EdgeActions = createContext<{ editing: boolean; remove: (edgeId: string) => void }>({ editing: false, remove: () => undefined });

// Both kinds of connection ("next" and a branch). A branch leaves from its own
// output point and its label sits right above that point, extending away from
// the stage (never over it). A selected connection gets a x button at its middle.
function LinkEdge({ id, sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition, markerEnd, data, selected }: EdgeProps) {
  const { editing, remove } = useContext(EdgeActions);
  // the vertical stretch of the line is snapped to the grid as well
  const centerX = Math.round((sourceX + targetX) / 2 / GRID) * GRID;
  const [path, midX, midY] = getSmoothStepPath({ sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition, borderRadius: 4, centerX });
  const label = String(data?.label ?? '');
  return (
    <>
      <BaseEdge id={id} path={path} markerEnd={markerEnd} interactionWidth={24} />
      <EdgeLabelRenderer>
        {label && (
          <div
            className="edge-label nodrag nopan"
            title={label}
            style={{ transform: `translate(0, -50%) translate(${sourceX + 10}px, ${sourceY - 11}px)` }}
          >
            {label}
          </div>
        )}
        {selected && editing && (
          <button
            className="edge-remove nodrag nopan"
            title="Удалить связь"
            style={{ transform: `translate(-50%, -50%) translate(${midX}px, ${midY}px)` }}
            onClick={(e) => {
              e.stopPropagation();
              remove(id);
            }}
          >
            ×
          </button>
        )}
      </EdgeLabelRenderer>
    </>
  );
}

const nodeTypes = { stage: StageNode };
const edgeTypes = { branch: LinkEdge, next: LinkEdge };

interface CanvasProps {
  nodes: Node<StageNodeData>[];
  edges: Edge[];
  viewKey: string;
  selectedId: string | null;
  editing: boolean;
  snap: boolean;
  onSelect: (id: string | null) => void;
  onMove: (id: string, pos: { x: number; y: number }) => void;
  onConnect: (source: string, target: string, handle: string | null) => void;
  onEdgesDelete: (edges: Edge[]) => void;
  onEdgeSelect: (edge: Edge | null) => void;
}

// ReactFlow wrapper. The parent owns the template and the positions; this keeps
// the transient state (a node mid-drag, selected edge) and reports changes up.
export function Canvas({ nodes, edges, viewKey, selectedId, editing, snap, onSelect, onMove, onConnect, onEdgesDelete, onEdgeSelect }: CanvasProps) {
  const [liveNodes, setLiveNodes] = useState(nodes);
  const [liveEdges, setLiveEdges] = useState<Edge[]>([]);

  useEffect(() => {
    setLiveNodes(nodes.map((n) => ({ ...n, selected: n.id === selectedId })));
  }, [nodes, selectedId]);
  useEffect(() => {
    setLiveEdges(
      edges.map((e) => ({
        ...e,
        interactionWidth: 24,
        selectable: editing,
        focusable: editing,
        markerEnd: { type: MarkerType.ArrowClosed },
        className: e.data?.kind === 'branch' ? 'edge-branch' : 'edge-next',
      }))
    );
  }, [edges]);

  return (
    <EdgeActions.Provider value={{ editing, remove: (edgeId) => { const e = edges.find((x) => x.id === edgeId); if (e) onEdgesDelete([e]); } }}>
    <ReactFlow
      key={viewKey}
      nodes={liveNodes}
      edges={liveEdges}
      nodeTypes={nodeTypes}
      edgeTypes={edgeTypes}
      className={editing ? 'editing' : ''}
      snapToGrid={snap}
      snapGrid={[GRID, GRID]}
      onNodesChange={(changes) => setLiveNodes((ns) => applyNodeChanges(changes, ns) as Node<StageNodeData>[])}
      onEdgesChange={(changes) => setLiveEdges((es) => applyEdgeChanges(changes, es))}
      onNodeDragStop={(_, n) => onMove(n.id, { x: n.position.x, y: n.position.y })}
      nodesConnectable={editing}
      onConnect={(c) => c.source && c.target && onConnect(c.source, c.target, c.sourceHandle)}
      isValidConnection={(c) => c.source !== c.target}
      deleteKeyCode={null}
      elementsSelectable
      onNodeClick={(_, n) => {
        onSelect(n.id);
        onEdgeSelect(null);
      }}
      onEdgeClick={(_, e) => editing && onEdgeSelect(e)}
      onPaneClick={() => {
        onSelect(null);
        onEdgeSelect(null);
      }}
      fitView
      fitViewOptions={{ padding: 0.15 }}
      minZoom={0.15}
      proOptions={{ hideAttribution: true }}
    >
      <Background variant={BackgroundVariant.Lines} gap={GRID} color="#dfe3e9" />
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
    </EdgeActions.Provider>
  );
}
