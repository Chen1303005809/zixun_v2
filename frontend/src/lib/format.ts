import type { CommodityResponse, SourceResponse } from '../api/types'

const commoditySectorLabels: Record<string, string> = {
  黑色系: '黑色系期货',
  能源化工: '能源化工期货',
  农产品: '农产品期货',
  有色: '有色金属期货',
  新能源: '新能源期货',
}
const commoditySectorOrder = ['黑色系', '能源化工', '农产品', '有色', '新能源']

export const eventTypeLabels: Record<string, string> = {
  unknown: '未知事件',
  daily_recap: '日报 / 复盘',
  weekly_data: '周度数据',
  monthly_data: '月度数据',
  supply: '供应信息',
  supply_data: '供应数据',
  inventory: '库存数据',
  shipment_arrival: '发运 / 到港',
  production_event: '生产事件',
  shutdown: '停产 / 停运',
  restart: '复产 / 复工',
  maintenance: '检修',
  auction: '竞拍',
  price_adjustment: '价格调整',
  policy: '政策 / 环保',
  accident: '事故 / 灾害',
  transport_disruption: '运输中断',
}

export function formatDate(value: string | null | undefined, withSeconds = false): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    ...(withSeconds ? { second: '2-digit' as const } : {}),
  }).format(date)
}

export function formatPercent(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  return `${(value * 100).toFixed(digits)}%`
}

export function formatReturn(value: number | null | undefined): string {
  return formatPercent(value, 2)
}

export function compactText(value: string | null | undefined, length = 100): string {
  if (!value) return '—'
  return value.length > length ? `${value.slice(0, length)}…` : value
}

export function sourceLabel(sourceId: string | null | undefined, sources: SourceResponse[] = []): string {
  if (!sourceId) return '全部来源'
  return sources.find((source) => source.id === sourceId)?.name ?? sourceId
}

export function commoditySectorLabel(sector: string | null | undefined): string {
  if (!sector) return '其他期货'
  return commoditySectorLabels[sector] ?? `${sector}期货`
}

export function commodityLabel(code: string | null | undefined, commodities: CommodityResponse[] = []): string {
  if (!code) return '未分类品种'
  return commodities.find((commodity) => commodity.code === code)?.name ?? code
}

export function commodityGroups(commodities: CommodityResponse[]): Array<{
  label: string
  options: Array<{ value: string; label: string }>
}> {
  const groups = new Map<string, CommodityResponse[]>()
  commodities.forEach((commodity) => {
    const items = groups.get(commodity.sector) ?? []
    items.push(commodity)
    groups.set(commodity.sector, items)
  })
  return [...groups.entries()]
    .sort(([left], [right]) => {
      const leftIndex = commoditySectorOrder.indexOf(left)
      const rightIndex = commoditySectorOrder.indexOf(right)
      return (leftIndex < 0 ? commoditySectorOrder.length : leftIndex) - (rightIndex < 0 ? commoditySectorOrder.length : rightIndex)
    })
    .map(([sector, items]) => ({
    label: commoditySectorLabel(sector),
    options: items
      .slice()
      .sort((left, right) => left.name.localeCompare(right.name, 'zh-CN'))
      .map((commodity) => ({ value: commodity.code, label: commodity.name })),
    }))
}

export function eventTypeLabel(eventType: string | null | undefined): string {
  if (!eventType) return '事件类型未知'
  return eventTypeLabels[eventType] ?? eventType
}

export const statusLabels: Record<string, string> = {
  queued: '排队中',
  running: '执行中',
  succeeded: '成功',
  partial: '部分成功',
  failed: '失败',
  healthy: '健康',
  warning: '警告',
  restricted: '受限',
  unknown: '未知',
  disabled: '已停用',
}

export function statusLabel(status: string | null | undefined): string {
  if (!status) return '—'
  return statusLabels[status] ?? status
}
