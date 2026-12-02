import { useState } from 'react'
import { IconChevronDown, IconSparkles } from '@tabler/icons-react'

export interface ActivatedSkillInfo {
  code: string
  name: string
  description?: string
  score?: number
  reasons?: string[]
}

export interface BlockedSkillInfo {
  code: string
  name?: string
  missingCapabilities: string[]
}

interface SkillActivationCardProps {
  skills: ActivatedSkillInfo[]
  blocked?: BlockedSkillInfo[]
}

const CAPABILITY_LABELS: Record<string, string> = {
  component_attributes: '器件属性',
  compiled_connectivity: '编译网表（连接关系）',
  bom_rows: 'BOM 行',
  pcb_statistics: 'PCB 统计',
  board_outline: '板框',
  label_occurrences: '网络标签出现',
  parse_warnings: '解析告警',
}

const capabilityLabel = (key: string) => CAPABILITY_LABELS[key] ?? key

/** 复刻 AIIgnitePLM SkillActivationCard：消息内“已激活 N 个技能”绿色卡片，
 * 并显示被数据门禁剔除的技能与缺失能力（剔除不等于“检查通过”）。 */
export function SkillActivationCard({ skills, blocked = [] }: SkillActivationCardProps) {
  const [expanded, setExpanded] = useState(blocked.length > 0 && skills.length === 0)
  if (skills.length === 0 && blocked.length === 0) return null

  return (
    <div className="ai-skill-card" style={{ marginBottom: 8, fontSize: 11, padding: '6px 10px' }}>
      <button
        type="button"
        onClick={() => setExpanded((e) => !e)}
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 6,
          width: '100%',
          background: 'none',
          border: 'none',
          padding: 0,
          cursor: 'pointer',
          color: '#047857',
          fontWeight: 600,
          fontSize: 11,
        }}
      >
        <IconSparkles size={12} />
        {skills.length > 0 ? `已激活 ${skills.length} 个技能` : '本轮没有技能运行'}
        {blocked.length > 0 && (
          <span style={{ color: '#b45309', fontWeight: 700 }}>· {blocked.length} 个因数据不足未启用</span>
        )}
        <IconChevronDown
          size={12}
          style={{ marginLeft: 'auto', transition: 'transform .15s', transform: expanded ? 'rotate(180deg)' : 'none' }}
        />
      </button>
      {expanded && (
        <div style={{ marginTop: 6, display: 'flex', flexDirection: 'column', gap: 4 }}>
          {skills.map((s) => (
            <div key={s.code} style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
              <span
                style={{
                  background: '#d1fae5',
                  borderRadius: 6,
                  padding: '1px 6px',
                  fontWeight: 700,
                  fontSize: 10,
                }}
              >
                {s.name}
              </span>
              {typeof s.score === 'number' && (
                <span style={{ fontSize: 10, color: '#059669' }}>匹配度 {s.score}</span>
              )}
              {s.description && (
                <span style={{ fontSize: 10, color: '#047857', opacity: 0.85 }}>{s.description}</span>
              )}
              {s.reasons && s.reasons.length > 0 && (
                <span style={{ fontSize: 9, color: '#059669', opacity: 0.7 }}>{s.reasons.join(' · ')}</span>
              )}
            </div>
          ))}
          {blocked.map((b) => (
            <div
              key={b.code}
              style={{
                background: '#fef3c7',
                border: '1px solid #fcd34d',
                borderRadius: 6,
                padding: '4px 6px',
                color: '#92400e',
                fontSize: 10,
                lineHeight: 1.5,
              }}
            >
              <b>{b.name || b.code}</b> 未运行：缺少 {b.missingCapabilities.map(capabilityLabel).join('、')}。
              该技能的分析器本轮没有执行，其结论不应被视为「已检查」。
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
