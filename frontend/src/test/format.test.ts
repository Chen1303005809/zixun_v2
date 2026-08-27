import { describe, expect, it } from 'vitest'

import { commodityGroups, commodityLabel, commoditySectorLabel, eventTypeLabel } from '../lib/format'

const commodities = [
  { code: 'rebar', name: '螺纹钢', aliases: ['螺纹钢'], sector: '黑色系', futures_prefix: 'rb', news_count: 0 },
  { code: 'soybeans', name: '黄大豆一号', aliases: ['大豆'], sector: '农产品', futures_prefix: 'a', news_count: 0 },
]

describe('commodity display helpers', () => {
  it('uses Chinese commodity names and future sector labels', () => {
    expect(commodityLabel('rebar', commodities)).toBe('螺纹钢')
    expect(commoditySectorLabel('有色')).toBe('有色金属期货')
    expect(eventTypeLabel('production_event')).toBe('生产事件')
    expect(eventTypeLabel('price_adjustment')).toBe('价格调整')
  })

  it('groups commodity options by future sector', () => {
    expect(commodityGroups(commodities)).toEqual([
      { label: '黑色系期货', options: [{ value: 'rebar', label: '螺纹钢' }] },
      { label: '农产品期货', options: [{ value: 'soybeans', label: '黄大豆一号' }] },
    ])
  })
})
