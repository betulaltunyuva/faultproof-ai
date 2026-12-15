import {
  Background,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  useNodesInitialized,
  useReactFlow,
  useUpdateNodeInternals,
  type Edge,
  type Node,
  type NodeProps,
} from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { useEffect, useMemo, useState } from 'react'
import type { HealthState, Incident, ServiceConfig, ServiceHealth } from './api'
import { Badge } from './ui'
import { HEALTH } from './health'

interface ServiceNodeData extends Record<string, unknown> {
  id: string
  kind: string
  state: HealthState
  latency: number | null
  affected: boolean
  rootCause: boolean
  vertical: boolean
}

function ServiceNode({ data }: NodeProps<Node<ServiceNodeData>>) {
  const h = HEALTH[data.state]
  const ring = data.rootCause
    ? 'ring-2 ring-red-500 shadow-[0_0_24px_rgba(239,68,68,0.45)]'
    : data.affected
      ? 'ring-2 ring-amber-400/80 shadow-[0_0_18px_rgba(251,191,36,0.3)]'
      : ''
  return (
    <div className={`w-56 rounded-xl border-2 bg-slate-900 px-4 py-3 ${h.border} ${ring}`}>
      <Handle type="target" position={data.vertical ? Position.Top : Position.Left} className="!bg-slate-500" />
      <div className="flex items-center gap-2">
        <span className={`h-3 w-3 rounded-full ${h.dot} ${data.state === 'unhealthy' || data.state === 'unreachable' ? 'animate-pulse' : ''}`} />
        <span className="truncate text-base font-semibold text-slate-100">{data.id}</span>
        <span className="ml-auto text-[10px] uppercase text-slate-500">{data.kind}</span>
      </div>
      <div className={`mt-1 text-sm ${h.text}`}>{h.label}</div>
      <div className="text-xs text-slate-400">{data.latency != null ? `${Math.round(data.latency)} ms` : 'no latency'}</div>
      {(data.rootCause || data.affected) && (
        <div className="mt-1.5">
          {data.rootCause ? <Badge tone="bad">root cause #1</Badge> : <Badge tone="warn">affected</Badge>}
        </div>
      )}
      <Handle type="source" position={data.vertical ? Position.Bottom : Position.Right} className="!bg-slate-500" />
    </div>
  )
}

const nodeTypes = { service: ServiceNode }

/** Layer = longest dependency chain above the service (callers first, their dependencies after). */
function layers(services: ServiceConfig[]): Map<string, number> {
  const dependants = new Map<string, string[]>(services.map((s) => [s.id, []]))
  for (const s of services) for (const d of s.dependencies) dependants.get(d)?.push(s.id)
  const memo = new Map<string, number>()
  const depth = (id: string): number => {
    const cached = memo.get(id)
    if (cached !== undefined) return cached
    const parents = dependants.get(id) ?? []
    const v = parents.length ? 1 + Math.max(...parents.map(depth)) : 0
    memo.set(id, v)
    return v
  }
  services.forEach((s) => depth(s.id))
  return memo
}

/**
 * Opening this view straight after another page that also shows a graph (Live system -> Chaos Lab) left every node unmeasured,
 * so React Flow kept them hidden and the card stayed empty. If the nodes are not measured shortly after mounting, ask for a new
 * measurement and fit the view again.
 */
function MeasureGuard({ ids }: { ids: string }) {
  const initialized = useNodesInitialized()
  const updateNodeInternals = useUpdateNodeInternals()
  const { fitView } = useReactFlow()
  useEffect(() => {
    if (initialized) return
    const timer = window.setTimeout(() => {
      updateNodeInternals(ids.split(','))
      window.requestAnimationFrame(() => void fitView({ padding: 0.15 }))
    }, 250)
    return () => window.clearTimeout(timer)
  }, [initialized, ids, updateNodeInternals, fitView])
  return null
}

function useNarrow(): boolean {
  const [narrow, setNarrow] = useState(() => window.innerWidth < 640)
  useEffect(() => {
    const on = () => setNarrow(window.innerWidth < 640)
    window.addEventListener('resize', on)
    return () => window.removeEventListener('resize', on)
  }, [])
  return narrow
}

export default function Topology({
  services,
  health,
  incident,
  height,
  rootCause: rootCauseOverride,
}: {
  services: ServiceConfig[]
  health: Map<string, ServiceHealth>
  incident: Incident | null
  /** Canvas height in px (default: tall enough to read from across a room). */
  height?: number
  /** The service the story's diagnosis named (when the incident's own ranking was overwritten by a later analysis). */
  rootCause?: string | null
}) {
  const vertical = useNarrow()
  const rootCause = rootCauseOverride ?? incident?.root_cause_candidates[0]?.service ?? null
  const affected = useMemo(() => new Set(incident?.affected_services ?? []), [incident])

  const { nodes, edges } = useMemo(() => {
    const layer = layers(services)
    const perLayer = new Map<number, number>()
    const nodes: Node<ServiceNodeData>[] = services.map((s) => {
      const l = layer.get(s.id) ?? 0
      const idx = perLayer.get(l) ?? 0
      perLayer.set(l, idx + 1)
      const along = l * (vertical ? 150 : 320)
      const across = idx * (vertical ? 250 : 140)
      const h = health.get(s.id)
      return {
        id: s.id,
        type: 'service',
        position: vertical ? { x: across, y: along } : { x: along, y: across },
        data: {
          id: s.id,
          kind: s.kind,
          state: h?.state ?? 'unknown',
          latency: h?.latency_ms ?? null,
          affected: affected.has(s.id) && s.id !== rootCause,
          rootCause: s.id === rootCause,
          vertical,
        },
      }
    })
    const edges: Edge[] = services.flatMap((s) =>
      s.dependencies.map((d) => {
        const state = health.get(d)?.state
        const bad = state === 'unhealthy' || state === 'unreachable' || d === rootCause
        const color = bad ? '#f87171' : '#475569'
        return {
          id: `${s.id}->${d}`,
          source: s.id,
          target: d,
          className: bad ? 'fp-edge-bad' : '',
          style: { stroke: color, strokeWidth: bad ? 3 : 2 },
          markerEnd: { type: MarkerType.ArrowClosed, color },
        }
      }),
    )
    return { nodes, edges }
  }, [services, health, affected, rootCause, vertical])

  return (
    <div style={{ height: height ?? (vertical ? 640 : 420) }}>
      <ReactFlow
        key={vertical ? 'v' : 'h'}
        nodes={nodes}
        edges={edges}
        nodeTypes={nodeTypes}
        fitView
        fitViewOptions={{ padding: 0.15 }}
        nodesDraggable={false}
        nodesConnectable={false}
        elementsSelectable={false}
        zoomOnScroll={false}
        panOnScroll={false}
        preventScrolling={false}
        proOptions={{ hideAttribution: true }}
      >
        <Background gap={20} color="#1e293b" />
        <MeasureGuard ids={services.map((s) => s.id).join(',')} />
      </ReactFlow>
    </div>
  )
}
