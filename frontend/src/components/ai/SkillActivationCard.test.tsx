import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import { render } from '../../test/render'
import { SkillActivationCard } from './SkillActivationCard'

describe('SkillActivationCard 数据门禁', () => {
  it('技能全部被剔除时仍然可见，并说明缺少哪类数据', () => {
    render(
      <SkillActivationCard
        skills={[]}
        blocked={[{ code: 'schematic-review', name: '原理图审查', missingCapabilities: ['compiled_connectivity'] }]}
      />,
    )
    expect(screen.getByText('本轮没有技能运行')).toBeTruthy()
    expect(screen.getByText(/1 个因数据不足未启用/)).toBeTruthy()
    // 缺失能力用人话展示，而不是把 compiled_connectivity 这类键名丢给用户
    expect(screen.getByText(/编译网表/)).toBeTruthy()
    expect(screen.getByText(/该技能的分析器本轮没有执行/)).toBeTruthy()
  })

  it('部分生效时展开后才显示被剔除技能', async () => {
    render(
      <SkillActivationCard
        skills={[{ code: 'bom-consistency', name: 'BOM 一致性审查' }]}
        blocked={[{ code: 'schematic-review', name: '原理图审查', missingCapabilities: ['bom_rows'] }]}
      />,
    )
    expect(screen.getByText('已激活 1 个技能')).toBeTruthy()
    expect(screen.queryByText(/缺少 BOM 行/)).toBeNull()

    await userEvent.click(screen.getByRole('button'))
    expect(screen.getByText(/缺少 BOM 行/)).toBeTruthy()
  })

  it('既没有生效也没有被剔除技能时不渲染卡片', () => {
    render(<SkillActivationCard skills={[]} blocked={[]} />)
    expect(screen.queryByRole('button')).toBeNull()
  })
})
