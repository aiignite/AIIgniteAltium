import { useCallback, useEffect, useState } from 'react'
import { ActionIcon, Alert, Badge, Button, Card, Group, Stack, Table, Text, Tooltip } from '@mantine/core'
import { IconDownload, IconSparkles } from '@tabler/icons-react'
import { api } from '../api/client'
import { safeFilename, triggerDownload } from '../utils/download'

interface RuleRun {
  ruleId: string
  ruleVersion: string
  category: string
  status: 'pass' | 'fail' | 'not_applicable' | 'insufficient_data'
  count: number
  reason: string
}

interface ReviewRun {
  id: string
  snapshotVersion: number
  status: string
  rulesetVersion: string
  counts: { error?: number; warning?: number; info?: number }
  summary?: {
    ruleRuns?: RuleRun[]
    runSummary?: Record<string, number>
    missingFields?: string[]
    completeness?: string
  }
  dataSource?: { sourceKind?: string; completeness?: string; missingFields?: string[] }
  createdAt: string
}

interface Finding {
  findingId?: string
  rule: string
  ruleId?: string
  ruleVersion?: string
  category?: string
  severity: 'error' | 'warning' | 'info'
  title: string
  detail: string
  refs: string[]
  objectRefs?: string[]
  evidenceRefs?: string[]
  count: number
  actual?: unknown
  expected?: unknown
  unit?: string
}

interface ReviewDetail extends ReviewRun {
  findings: Finding[]
}

const SEVERITY: Record<string, { color: string; label: string }> = {
  error: { color: 'red', label: '错误' },
  warning: { color: 'yellow', label: '警告' },
  info: { color: 'blue', label: '提示' },
}

const RUN_STATUS: Record<string, { color: string; label: string }> = {
  completed: { color: 'green', label: '已完成' },
  partial: { color: 'orange', label: '部分完成' },
  blocked: { color: 'red', label: '被阻断' },
  failed: { color: 'red', label: '失败' },
}

const RULE_STATUS: Record<string, { color: string; label: string }> = {
  pass: { color: 'green', label: '通过' },
  fail: { color: 'red', label: '未通过' },
  not_applicable: { color: 'gray', label: '不适用' },
  insufficient_data: { color: 'orange', label: '证据不足' },
}

function summarizeQuestion(detail: ReviewDetail): string {
  const lines = detail.findings.map(
    (f) =>
      `- [${SEVERITY[f.severity]?.label ?? f.severity}] ${f.title}（${f.refs.join('、') || `共 ${f.count} 项`}）`,
  )
  const missing = detail.summary?.missingFields ?? []
  return `请解读快照 v${detail.snapshotVersion} 的设计审查结果（运行状态 ${detail.status}，错误 ${detail.counts.error ?? 0}、警告 ${detail.counts.warning ?? 0}、提示 ${detail.counts.info ?? 0}）${missing.length ? `；缺失数据：${missing.join('、')}` : ''}。按优先级给出整改建议，并对证据不足项说明如何补齐：\n${lines.join('\n')}`
}

function findingQuestion(f: Finding): string {
  const refs = f.refs.join('、') || `共 ${f.count} 项`
  return `请解释审查问题「${f.title}」（规则 ${f.rule}，涉及 ${refs}）。问题说明：${f.detail}。请给出定位方法和整改建议。`
}

export function ReviewPanel({
  projectId,
  currentVersion,
  onAskAI,
}: {
  projectId: string
  currentVersion: number
  onAskAI?: (question: string) => void
}) {
  const [runs, setRuns] = useState<ReviewRun[]>([])
  const [current, setCurrent] = useState<ReviewDetail | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const loadDetail = useCallback(
    async (runId: string) => {
      const detail = await api.get<ReviewDetail>(`/files/projects/${projectId}/reviews/${runId}`)
      setCurrent(detail)
    },
    [projectId],
  )

  const loadRuns = useCallback(async () => {
    const list = await api.get<ReviewRun[]>(`/files/projects/${projectId}/reviews`)
    setRuns(list)
    return list
  }, [projectId])

  useEffect(() => {
    let cancelled = false
    const init = async () => {
      try {
        const list = await loadRuns()
        if (!cancelled && list.length > 0) await loadDetail(list[0].id)
      } catch {
        if (!cancelled) setRuns([])
      }
    }
    void init()
    return () => {
      cancelled = true
    }
  }, [loadRuns, loadDetail])

  const runReview = useCallback(async () => {
    setBusy(true)
    setError('')
    try {
      const detail = await api.post<ReviewDetail>(`/files/projects/${projectId}/reviews`)
      setCurrent(detail)
      await loadRuns()
    } catch (e) {
      setError(e instanceof Error ? e.message : '审查失败')
    } finally {
      setBusy(false)
    }
  }, [projectId, loadRuns])

  const downloadReport = useCallback(async () => {
    if (!current) return
    setError('')
    try {
      const url = await api.blob(`/files/projects/${projectId}/reviews/${current.id}/report.md`)
      triggerDownload(url, safeFilename(`设计审查报告-v${current.snapshotVersion}.md`))
      window.setTimeout(() => URL.revokeObjectURL(url), 1500)
    } catch (e) {
      setError(e instanceof Error ? e.message : '报告导出失败')
    }
  }, [projectId, current])

  return (
    <Card withBorder mt="md" p="md">
      <Group justify="space-between" mb="sm">
        <Group gap="xs">
          <Text fw={600}>设计审查</Text>
          <Text size="xs" c="dimmed">
            基于当前快照 v{currentVersion} 的确定性规则检查，不消耗模型额度
          </Text>
        </Group>
        <Group gap="xs">
          {onAskAI && current && current.findings.length > 0 && (
            <Button
              size="xs"
              variant="light"
              leftSection={<IconSparkles size={14} />}
              onClick={() => onAskAI(summarizeQuestion(current))}
            >
              让 AI 解读
            </Button>
          )}
          {current && (
            <Button
              size="xs"
              variant="light"
              leftSection={<IconDownload size={14} />}
              onClick={downloadReport}
            >
              导出报告
            </Button>
          )}
          <Button size="xs" onClick={runReview} loading={busy} disabled={currentVersion === 0}>
            运行审查
          </Button>
        </Group>
      </Group>
      {error && (
        <Alert color="red" mb="sm" p="xs">
          <Text size="sm">{error}</Text>
        </Alert>
      )}
      {runs.length > 1 && (
        <Group gap="xs" mb="sm" wrap="wrap">
          {runs.map((run) => (
            <Button
              key={run.id}
              size="compact-xs"
              variant={current?.id === run.id ? 'filled' : 'light'}
              onClick={() => loadDetail(run.id)}
            >
              v{run.snapshotVersion} · {new Date(run.createdAt).toLocaleString()}
            </Button>
          ))}
        </Group>
      )}
      {!current ? (
        <Text size="sm" c="dimmed">
          还没有审查记录，点击「运行审查」生成。
        </Text>
      ) : current.findings.length === 0 ? (
        current.status === 'completed' ? (
          <Alert color="green" p="xs">
            <Text size="sm">
              v{current.snapshotVersion} 未发现问题（规则集 {current.rulesetVersion}）
            </Text>
          </Alert>
        ) : (
          <Alert color="orange" p="xs">
            <Text size="sm">
              v{current.snapshotVersion} 没有可判定的问题，但运行状态为「
              {RUN_STATUS[current.status]?.label ?? current.status}」，不能视为「无问题」。
              {(current.summary?.missingFields ?? current.dataSource?.missingFields ?? []).length > 0 &&
                ` 缺失数据：${(current.summary?.missingFields ?? current.dataSource?.missingFields ?? []).join('、')}。`}
            </Text>
          </Alert>
        )
      ) : (
        <Stack gap="xs">
          <Group gap="xs">
            <Badge color={RUN_STATUS[current.status]?.color ?? 'gray'} variant="filled">
              {RUN_STATUS[current.status]?.label ?? current.status}
            </Badge>
            <Badge color="red" variant="light">
              错误 {current.counts.error ?? 0}
            </Badge>
            <Badge color="yellow" variant="light">
              警告 {current.counts.warning ?? 0}
            </Badge>
            <Badge color="blue" variant="light">
              提示 {current.counts.info ?? 0}
            </Badge>
            <Text size="xs" c="dimmed">
              规则集 {current.rulesetVersion}
            </Text>
          </Group>
          {(current.status === 'partial' || current.status === 'blocked') && (
            <Alert color="orange" p="xs">
              <Text size="xs">
                部分规则因必要数据缺失未执行，本次不能得出「无问题」结论。
                {(current.summary?.missingFields ?? []).length > 0 &&
                  ` 缺失数据：${(current.summary?.missingFields ?? []).join('、')}。`}
              </Text>
            </Alert>
          )}
          <Table.ScrollContainer minWidth={520}>
            <Table striped withTableBorder>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>级别</Table.Th>
                  <Table.Th>问题</Table.Th>
                  <Table.Th>对象</Table.Th>
                  <Table.Th>说明</Table.Th>
                  {onAskAI && <Table.Th style={{ width: 1 }}>问 AI</Table.Th>}
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {current.findings.map((f) => (
                  <Table.Tr key={f.findingId ?? f.rule}>
                    <Table.Td>
                      <Badge color={SEVERITY[f.severity]?.color ?? 'gray'} variant="light">
                        {SEVERITY[f.severity]?.label ?? f.severity}
                      </Badge>
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm">{f.title}</Text>
                      <Text size="xs" c="dimmed">
                        {f.ruleId ?? f.rule}
                        {f.ruleVersion ? `@${f.ruleVersion}` : ''}
                        {f.category ? ` · ${f.category}` : ''}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="xs">{f.refs.join('、')}</Text>
                      {f.count > f.refs.length && (
                        <Text size="xs" c="dimmed">
                          共 {f.count} 项
                        </Text>
                      )}
                    </Table.Td>
                    <Table.Td>
                      <Text size="xs" c="dimmed">
                        {f.detail}
                      </Text>
                      {f.evidenceRefs && f.evidenceRefs.length > 0 && (
                        <Text size="10px" c="dimmed">
                          证据：{f.evidenceRefs.join('、')}
                        </Text>
                      )}
                    </Table.Td>
                    {onAskAI && (
                      <Table.Td style={{ width: 1 }}>
                        <Tooltip label="问 AI">
                          <ActionIcon
                            size="sm"
                            variant="subtle"
                            color="blue"
                            aria-label={`问 AI：${f.title}`}
                            onClick={() => onAskAI(findingQuestion(f))}
                          >
                            <IconSparkles size={14} />
                          </ActionIcon>
                        </Tooltip>
                      </Table.Td>
                    )}
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
          {(current.summary?.ruleRuns ?? []).length > 0 && (
            <>
              <Text size="xs" fw={600} mt="xs">
                规则运行状态
              </Text>
              <Table.ScrollContainer minWidth={420}>
                <Table withTableBorder>
                  <Table.Thead>
                    <Table.Tr>
                      <Table.Th>规则</Table.Th>
                      <Table.Th>状态</Table.Th>
                      <Table.Th>说明</Table.Th>
                    </Table.Tr>
                  </Table.Thead>
                  <Table.Tbody>
                    {(current.summary?.ruleRuns ?? []).map((run) => (
                      <Table.Tr key={run.ruleId}>
                        <Table.Td>
                          <Text size="xs">{run.ruleId}</Text>
                        </Table.Td>
                        <Table.Td>
                          <Badge color={RULE_STATUS[run.status]?.color ?? 'gray'} variant="light">
                            {RULE_STATUS[run.status]?.label ?? run.status}
                          </Badge>
                        </Table.Td>
                        <Table.Td>
                          <Text size="xs" c="dimmed">
                            {run.reason || (run.status === 'fail' ? `命中 ${run.count} 项` : '')}
                          </Text>
                        </Table.Td>
                      </Table.Tr>
                    ))}
                  </Table.Tbody>
                </Table>
              </Table.ScrollContainer>
            </>
          )}
        </Stack>
      )}
    </Card>
  )
}
