import {
  ClockCircleOutlined,
  CopyOutlined,
  DeleteOutlined,
  EditOutlined,
  EyeOutlined,
  FilterOutlined,
  PlayCircleOutlined,
  PlusOutlined,
  ReloadOutlined,
  SettingOutlined,
} from '@ant-design/icons'
import { Column, Pie } from '@ant-design/plots'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  App as AntdApp,
  Button,
  Card,
  Collapse,
  Descriptions,
  Divider,
  Form,
  Image,
  Input,
  InputNumber,
  Modal,
  Pagination,
  Radio,
  Row,
  Col,
  Select,
  Space,
  Statistic,
  Switch,
  Table,
  Tag,
  Timeline,
  Typography,
} from 'antd'
import type { TableColumnsType } from 'antd'
import { useState } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'

import { api, ApiClientError } from './api/client'
import type {
  ArticleDetailResponse,
  ArticleResponse,
  CalibrationResponse,
  ForecastRunRequest,
  JobResponse,
  JobEventResponse,
  ForecastResultResponse,
  ScheduleCreate,
  ScheduleResponse,
  SourceResponse,
} from './api/types'
import {
  DetailDrawer,
  EmptyBlock,
  ErrorBlock,
  JsonCard,
  LoadingBlock,
  PageTitle,
  ScheduleSummary,
  StatusTag,
  useNotifyError,
} from './components'
import { commodityGroups, commodityLabel, commoditySectorLabel, compactText, eventTypeLabel, formatDate, formatPercent, formatReturn, sourceLabel, statusLabel } from './lib/format'

const ACTIVE_JOB_STATUSES = new Set(['queued', 'running'])

function isActive(status: string | null | undefined): boolean {
  return Boolean(status && ACTIVE_JOB_STATUSES.has(status))
}

function pageValue(searchParams: URLSearchParams): number {
  const page = Number(searchParams.get('page') ?? '1')
  return Number.isFinite(page) && page > 0 ? page : 1
}

function pageSizeValue(searchParams: URLSearchParams, fallback = 20): number {
  const pageSize = Number(searchParams.get('page_size') ?? fallback)
  return Number.isFinite(pageSize) && pageSize > 0 ? pageSize : fallback
}

function updateParams(
  searchParams: URLSearchParams,
  setSearchParams: (params: URLSearchParams, options?: { replace?: boolean }) => void,
  updates: Record<string, string | number | boolean | null | undefined>,
  resetPage = true,
) {
  const next = new URLSearchParams(searchParams)
  Object.entries(updates).forEach(([key, value]) => {
    if (value === null || value === undefined || value === '') next.delete(key)
    else next.set(key, String(value))
  })
  if (resetPage) next.delete('page')
  setSearchParams(next, { replace: true })
}

function compactQuery(searchParams: URLSearchParams): string {
  const value = searchParams.toString()
  return value ? `?${value}` : ''
}

function shanghaiIsoDate(): string {
  const values = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(new Date())
  const part = (type: Intl.DateTimeFormatPartTypes) => values.find((item) => item.type === type)?.value ?? ''
  return `${part('year')}-${part('month')}-${part('day')}`
}

function isoDateToUtc(value: string): Date | null {
  const parts = value.split('-').map(Number)
  if (parts.length !== 3 || parts.some((item) => !Number.isInteger(item))) return null
  const [year, month, day] = parts
  const result = new Date(Date.UTC(year, month - 1, day))
  return result.getUTCFullYear() === year && result.getUTCMonth() === month - 1 && result.getUTCDate() === day ? result : null
}

function utcToIsoDate(value: Date): string {
  return `${value.getUTCFullYear()}-${String(value.getUTCMonth() + 1).padStart(2, '0')}-${String(value.getUTCDate()).padStart(2, '0')}`
}

function addUtcDays(value: Date, count: number): Date {
  const result = new Date(value)
  result.setUTCDate(result.getUTCDate() + count)
  return result
}

function isWeekday(value: Date): boolean {
  const weekday = value.getUTCDay()
  return weekday > 0 && weekday < 6
}

function followingWeekdays(value: Date, count: number): Date[] {
  const days: Date[] = []
  let cursor = value
  while (days.length < count) {
    cursor = addUtcDays(cursor, 1)
    if (isWeekday(cursor)) days.push(cursor)
  }
  return days
}

function forecastTargetDays(value: string | undefined): string[] {
  if (!value) return []
  const start = isoDateToUtc(value)
  if (!start || !isWeekday(start)) return []
  return [start, ...followingWeekdays(start, 2)].map(utcToIsoDate)
}

function defaultForecastTargetStart(): string {
  let target = isoDateToUtc(shanghaiIsoDate())!
  while (!isWeekday(target)) target = addUtcDays(target, 1)
  return utcToIsoDate(target)
}

function maximumForecastTargetStart(): string {
  const today = isoDateToUtc(shanghaiIsoDate())!
  return utcToIsoDate(followingWeekdays(today, 3)[2])
}

function urlsFromMessage(message: string | null | undefined): string[] {
  const matches = message?.match(/https?:\/\/[^\s,，、；。]+/g) ?? []
  return [...new Set(matches.map((url) => url.replace(/[)\]}>]+$/, '')))]
}

function urlsFromDetails(details: JobEventResponse['details']): string[] {
  const values = details?.urls
  if (!Array.isArray(values)) return []
  return [...new Set(values.filter((value): value is string => typeof value === 'string' && /^https?:\/\//.test(value)))]
}

function FailureUrlLinks({ urls }: { urls: string[] }) {
  if (!urls.length) return null
  return <Space wrap size={[8, 4]}><Typography.Text type="secondary">失败网页：</Typography.Text>{urls.map((url) => <Typography.Link key={url} href={url} target="_blank" rel="noreferrer">{url}</Typography.Link>)}</Space>
}

function QueryPagination({
  page,
  pageSize,
  total,
  onChange,
}: {
  page: number
  pageSize: number
  total: number
  onChange: (page: number, pageSize: number) => void
}) {
  return <Pagination current={page} pageSize={pageSize} total={total} showSizeChanger showTotal={(count) => `共 ${count} 条`} onChange={onChange} />
}

export function OverviewPage() {
  const query = useQuery({ queryKey: ['overview'], queryFn: ({ signal }) => api.overview(signal) })
  const commodities = useQuery({ queryKey: ['commodities'], queryFn: ({ signal }) => api.commodities(signal) })
  const { message } = AntdApp.useApp()
  const notifyError = useNotifyError()
  const runAll = useMutation({ mutationFn: () => api.createCrawlRun({ mode: 'latest' }), onSuccess: (job) => message.success(`已入队：${job.id}`), onError: (error) => notifyError(error) })

  if (query.isLoading || commodities.isLoading) return <LoadingBlock rows={7} />
  if (query.isError || commodities.isError || !query.data || !commodities.data) return <ErrorBlock error={query.error ?? commodities.error} onRetry={() => void query.refetch()} />
  const data = query.data
  const healthData = Object.entries(data.source_health.reduce<Record<string, number>>((acc, source) => {
    acc[source.health_status] = (acc[source.health_status] ?? 0) + 1
    return acc
  }, {})).map(([type, value]) => ({ type: statusLabel(type), value }))
  const commodityByCode = new Map(commodities.data.map((commodity) => [commodity.code, commodity]))
  const commodityData = Object.entries(data.commodity_counts).map(([code, value]) => {
    const commodity = commodityByCode.get(code)
    return {
      name: commodityLabel(code, commodities.data),
      sector: commoditySectorLabel(commodity?.sector),
      value,
    }
  })
  const anomalies = data.source_health.filter((source) => source.health_status !== 'healthy' || source.consecutive_failures > 0)
  const columns: TableColumnsType<SourceResponse> = [
    { title: '来源', dataIndex: 'name' },
    { title: '健康状态', dataIndex: 'health_status', render: (value: string) => <StatusTag status={value} /> },
    { title: '启用', dataIndex: 'enabled', render: (value: boolean) => value ? <Tag color="success">已启用</Tag> : <Tag>已停用</Tag> },
    { title: '连续失败', dataIndex: 'consecutive_failures' },
    { title: '最近成功', dataIndex: 'last_success_at', render: (value: string | null) => formatDate(value) },
  ]

  return (
    <Space direction="vertical" size={20} className="page-stack">
      <PageTitle title="概览" subtitle="采集、任务与预测状态的单页总览" extra={<Button type="primary" icon={<PlayCircleOutlined />} loading={runAll.isPending} onClick={() => runAll.mutate()}>运行全部启用来源</Button>} />
      {runAll.isSuccess ? <Alert type="success" showIcon message={`任务已入队：${runAll.data.id}`} closable /> : null}
      <Row gutter={[16, 16]}>
        <Col xs={24} sm={12} lg={6}><Card bordered={false}><Statistic title="文章总数" value={data.article_count} /></Card></Col>
        <Col xs={24} sm={12} lg={6}><Card bordered={false}><Statistic title="今日新增" value={data.today_new} /></Card></Col>
        <Col xs={24} sm={12} lg={6}><Card bordered={false}><Statistic title="启用来源" value={data.enabled_source_count} suffix={`/ ${data.configured_source_count}`} /></Card></Col>
        <Col xs={24} sm={12} lg={6}><Card bordered={false}><Statistic title="活动任务" value={data.active_job_count} suffix={`· ${data.enabled_schedule_count} 个调度`} /></Card></Col>
      </Row>
      <Row gutter={[16, 16]}>
        <Col xs={24} lg={14}><Card title="品种分布（按期货分类）" bordered={false}>{commodityData.length ? <Column data={commodityData} xField="name" yField="value" colorField="sector" group height={300} scale={{ x: { paddingInner: 0.25, paddingOuter: 0.1 } }} axis={{ x: { labelAutoRotate: false, labelAutoHide: false, labelAutoEllipsis: false } }} style={{ maxWidth: 32 }} label={{ text: 'value', position: 'top' }} /> : <EmptyBlock />}</Card></Col>
        <Col xs={24} lg={10}><Card title="来源健康分布" bordered={false}>{healthData.length ? <Pie data={healthData} angleField="value" colorField="type" height={270} label={{ text: 'value' }} /> : <EmptyBlock />}</Card></Col>
      </Row>
      <Card title="异常来源" bordered={false} extra={<Link to="/sources">查看来源管理</Link>}>
        {anomalies.length ? <Table rowKey="id" columns={columns} dataSource={anomalies} pagination={false} /> : <EmptyBlock description="当前没有异常来源" />}
      </Card>
      <Card title="最近失败与部分成功" bordered={false} extra={<Link to="/jobs?status=failed">查看任务</Link>}>
        {data.recent_failures.length ? <Table rowKey="id" pagination={false} dataSource={data.recent_failures} columns={[
          { title: '任务', dataIndex: 'id', render: (id: string) => <Link to={`/jobs/${id}`}>{id.slice(0, 8)}</Link> },
          { title: '类型', dataIndex: 'kind' },
          { title: '状态', dataIndex: 'status', render: (value: string) => <StatusTag status={value} /> },
          { title: '错误', dataIndex: 'error_message', render: (value: string | null) => compactText(value, 80) },
          { title: '结束时间', dataIndex: 'finished_at', render: (value: string | null) => formatDate(value) },
        ]} /> : <EmptyBlock description="没有最近失败任务" />}
      </Card>
    </Space>
  )
}

function ArticleDrawer({ articleId, onClose, sources }: { articleId?: number; onClose: () => void; sources: SourceResponse[] }) {
  const query = useQuery({ queryKey: ['article', articleId], queryFn: ({ signal }) => api.article(articleId as number, signal), enabled: articleId !== undefined })
  return (
    <DetailDrawer open={articleId !== undefined} onClose={onClose} title={query.data?.title ?? '资讯详情'} width={780}>
      {query.isLoading ? <LoadingBlock rows={6} /> : query.isError || !query.data ? <ErrorBlock error={query.error} onRetry={() => void query.refetch()} /> : <ArticleDetailContent article={query.data} sources={sources} />}
    </DetailDrawer>
  )
}

function ArticleDetailContent({ article, sources }: { article: ArticleDetailResponse; sources: SourceResponse[] }) {
  const { message } = AntdApp.useApp()
  return (
    <Space direction="vertical" size={16} className="drawer-stack">
      <Space wrap><StatusTag status={article.content_type} /><Tag>{eventTypeLabel(article.event_type)}</Tag>{article.price_echo ? <Tag color="gold">价格回声</Tag> : null}{article.duplicate_of_id ? <Tag>重复项 #{article.duplicate_of_id}</Tag> : null}</Space>
      <Descriptions column={1} size="small" bordered>
        <Descriptions.Item label="来源">{sourceLabel(article.source_id, sources)}</Descriptions.Item>
        <Descriptions.Item label="品种">{article.commodities.map((item) => item.name).join('、') || '—'}</Descriptions.Item>
        <Descriptions.Item label="发布时间">{formatDate(article.published_at)}</Descriptions.Item>
        <Descriptions.Item label="可用时间">{formatDate(article.available_at)}</Descriptions.Item>
        <Descriptions.Item label="首见时间">{formatDate(article.first_seen_at)}</Descriptions.Item>
      </Descriptions>
      <Space wrap>
        <Button type="primary" href={article.canonical_url} target="_blank" rel="noreferrer">打开原文</Button>
        <Button icon={<CopyOutlined />} onClick={() => void navigator.clipboard.writeText(window.location.href).then(() => message.success('链接已复制'))}>复制链接</Button>
      </Space>
      <Divider orientation="left">正文</Divider>
      <Typography.Paragraph className="article-body">{article.body_text || article.summary || '暂无正文'}</Typography.Paragraph>
      <Collapse items={[{ key: 'diagnostics', label: '快照诊断信息', children: <Space direction="vertical" className="full-width"> <Descriptions column={1} size="small"><Descriptions.Item label="内容指纹">{article.content_hash}</Descriptions.Item><Descriptions.Item label="解析版本">{article.parser_version}</Descriptions.Item></Descriptions>{article.raw_snapshots.map((snapshot) => <JsonCard key={snapshot.id} title={`快照 #${snapshot.id} · ${snapshot.parse_status}`} value={snapshot} />)}</Space> }]} />
    </Space>
  )
}

export function ArticlesPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const navigate = useNavigate()
  const { id } = useParams()
  const articleId = id ? Number(id) : undefined
  const commodities = useQuery({ queryKey: ['commodities'], queryFn: ({ signal }) => api.commodities(signal) })
  const sources = useQuery({ queryKey: ['sources'], queryFn: ({ signal }) => api.sources(signal) })
  const facets = useQuery({ queryKey: ['article-facets'], queryFn: ({ signal }) => api.articleFacets(signal) })
  const page = pageValue(searchParams)
  const pageSize = pageSizeValue(searchParams, 20)
  const priceEcho = searchParams.get('price_echo')
  const articles = useQuery({
    queryKey: ['articles', searchParams.toString()],
    queryFn: ({ signal }) => api.articles({
      commodity: searchParams.get('commodity') || undefined,
      sourceId: searchParams.get('source_id') || undefined,
      contentType: searchParams.get('content_type') || undefined,
      eventType: searchParams.get('event_type') || undefined,
      priceEcho: priceEcho === null ? undefined : priceEcho === 'true',
      dateFrom: searchParams.get('date_from') || undefined,
      dateTo: searchParams.get('date_to') || undefined,
      keyword: searchParams.get('keyword') || undefined,
      includeDuplicates: searchParams.get('include_duplicates') === 'true',
      page,
      pageSize,
      signal,
    }),
  })
  const closeDetail = () => navigate({ pathname: '/articles', search: compactQuery(searchParams) })
  if (commodities.isLoading || sources.isLoading || facets.isLoading) return <LoadingBlock rows={8} />
  if (commodities.isError || sources.isError || facets.isError) return <ErrorBlock error={commodities.error ?? sources.error ?? facets.error} />
  const rows = articles.data?.items ?? []
  const columns: TableColumnsType<ArticleResponse> = [
    { title: '标题', dataIndex: 'title', width: 360, render: (value: string, item) => <Space direction="vertical" size={0}><Typography.Text strong ellipsis={{ tooltip: value }}>{value}</Typography.Text><Typography.Text type="secondary">{compactText(item.summary, 70)}</Typography.Text></Space> },
    { title: '来源', dataIndex: 'source_id', width: 180, render: (value: string) => sourceLabel(value, sources.data ?? []) },
    { title: '品种', dataIndex: 'commodities', render: (items: ArticleResponse['commodities']) => items.map((item) => <Tag key={item.code}>{item.name}</Tag>) },
    { title: '类型', dataIndex: 'content_type', render: (value: string, item) => <Space><Tag>{value}</Tag>{item.event_type ? <Tag color="blue">{eventTypeLabel(item.event_type)}</Tag> : null}</Space> },
    { title: '可用时间', dataIndex: 'available_at', width: 160, render: (value: string) => formatDate(value) },
    { title: '价格', dataIndex: 'price_echo', width: 90, render: (value: boolean) => value ? <Tag color="gold">有</Tag> : <Tag>无</Tag> },
  ]

  return (
    <Space direction="vertical" size={16} className="page-stack">
      <PageTitle title="资讯" subtitle="服务端分页、可复现的筛选与正文诊断" extra={<Button icon={<ReloadOutlined />} onClick={() => void articles.refetch()}>刷新</Button>} />
      <Card bordered={false} className="filter-card">
        <Space direction="vertical" className="full-width">
          <Space wrap>
            <Select allowClear placeholder="品种" style={{ width: 180 }} value={searchParams.get('commodity') || undefined} onChange={(value) => updateParams(searchParams, setSearchParams, { commodity: value })} options={commodityGroups(commodities.data ?? [])} />
            <Select allowClear placeholder="来源" style={{ width: 190 }} value={searchParams.get('source_id') || undefined} onChange={(value) => updateParams(searchParams, setSearchParams, { source_id: value })} options={sources.data?.map((item) => ({ value: item.id, label: item.name }))} />
            <Select allowClear placeholder="内容类型" style={{ width: 150 }} value={searchParams.get('content_type') || undefined} onChange={(value) => updateParams(searchParams, setSearchParams, { content_type: value })} options={facets.data?.content_types.map((value) => ({ value, label: value }))} />
            <Select allowClear placeholder="事件类型" style={{ width: 150 }} value={searchParams.get('event_type') || undefined} onChange={(value) => updateParams(searchParams, setSearchParams, { event_type: value })} options={facets.data?.event_types.map((value) => ({ value, label: eventTypeLabel(value) }))} />
            <Select allowClear placeholder="价格回声" style={{ width: 130 }} value={priceEcho ?? undefined} onChange={(value) => updateParams(searchParams, setSearchParams, { price_echo: value })} options={[{ value: 'true', label: '有价格回声' }, { value: 'false', label: '无价格回声' }]} />
            <Input allowClear placeholder="关键词" style={{ width: 220 }} value={searchParams.get('keyword') ?? ''} onChange={(event) => updateParams(searchParams, setSearchParams, { keyword: event.target.value })} onPressEnter={(event) => updateParams(searchParams, setSearchParams, { keyword: event.currentTarget.value })} prefix={<FilterOutlined />} />
          </Space>
          <Space wrap>
            <Input placeholder="起始时间 ISO" value={searchParams.get('date_from') ?? ''} onChange={(event) => updateParams(searchParams, setSearchParams, { date_from: event.target.value })} style={{ width: 220 }} />
            <Input placeholder="结束时间 ISO" value={searchParams.get('date_to') ?? ''} onChange={(event) => updateParams(searchParams, setSearchParams, { date_to: event.target.value })} style={{ width: 220 }} />
            <Radio.Group value={searchParams.get('include_duplicates') === 'true' ? 'all' : 'unique'} onChange={(event) => updateParams(searchParams, setSearchParams, { include_duplicates: event.target.value === 'all' ? true : null })}><Radio.Button value="unique">隐藏重复项</Radio.Button><Radio.Button value="all">显示重复项</Radio.Button></Radio.Group>
          </Space>
        </Space>
      </Card>
      {articles.isLoading ? <LoadingBlock /> : articles.isError ? <ErrorBlock error={articles.error} onRetry={() => void articles.refetch()} /> : rows.length ? <Card bordered={false} title={`资讯列表 · ${articles.data?.total ?? 0} 条`}><Table rowKey="id" columns={columns} dataSource={rows} loading={articles.isFetching} pagination={false} onRow={(record) => ({ onClick: () => navigate({ pathname: `/articles/${record.id}`, search: compactQuery(searchParams) }), className: 'clickable-row' })} scroll={{ x: 1050 }} /><div className="pagination-row"><QueryPagination page={articles.data?.page ?? page} pageSize={articles.data?.page_size ?? pageSize} total={articles.data?.total ?? 0} onChange={(nextPage, nextPageSize) => updateParams(searchParams, setSearchParams, { page: nextPage, page_size: nextPageSize }, false)} /></div></Card> : <EmptyBlock description="没有符合条件的资讯" />}
      <ArticleDrawer articleId={articleId} onClose={closeDetail} sources={sources.data ?? []} />
    </Space>
  )
}

export function SourcesPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const notifyError = useNotifyError()
  const { message } = AntdApp.useApp()
  const sources = useQuery({ queryKey: ['sources'], queryFn: ({ signal }) => api.sources(signal) })
  const [filter, setFilter] = useState(searchParams.get('health') ?? 'all')
  const [enabledFilter, setEnabledFilter] = useState(searchParams.get('enabled') ?? 'all')
  const visible = sources.data?.filter((source) => (filter === 'all' || source.health_status === filter) && (enabledFilter === 'all' || String(source.enabled) === enabledFilter)) ?? []
  const toggle = useMutation<SourceResponse, unknown, { id: string; enabled: boolean }, { previous?: SourceResponse[] }>({
    mutationFn: ({ id, enabled }) => api.patchSource(id, { enabled }),
    onMutate: async ({ id, enabled }) => {
      await queryClient.cancelQueries({ queryKey: ['sources'] })
      const previous = queryClient.getQueryData<SourceResponse[]>(['sources'])
      queryClient.setQueryData<SourceResponse[]>(['sources'], previous?.map((item) => item.id === id ? { ...item, enabled } : item))
      return { previous }
    },
    onError: (error, _variables, context) => {
      if (context?.previous) queryClient.setQueryData(['sources'], context.previous)
      notifyError(error)
    },
    onSettled: () => void queryClient.invalidateQueries({ queryKey: ['sources'] }),
  })
  const run = useMutation({
    mutationFn: ({ id, mode, pages }: { id: string; mode: 'latest' | 'backfill'; pages?: number }) => api.createCrawlRun({ source_id: id, mode, pages }),
    onSuccess: (job) => message.success(`已入队：${job.id}`),
    onError: (error) => {
      if (error instanceof ApiClientError && error.details.existing_job_id) navigate(`/jobs/${error.details.existing_job_id}`)
      else notifyError(error)
    },
  })
  if (sources.isLoading) return <LoadingBlock rows={7} />
  if (sources.isError || !sources.data) return <ErrorBlock error={sources.error} onRetry={() => void sources.refetch()} />
  const healthOptions = [...new Set(sources.data.map((item) => item.health_status))].map((value) => ({ value, label: statusLabel(value) }))
  return (
    <Space direction="vertical" size={16} className="page-stack">
      <PageTitle title="来源" subtitle="健康状态、检查点与抓取控制" extra={<Space><Select value={filter} onChange={(value) => { setFilter(value); updateParams(searchParams, setSearchParams, { health: value === 'all' ? null : value }, false) }} options={[{ value: 'all', label: '全部健康状态' }, ...healthOptions]} /><Select value={enabledFilter} onChange={(value) => { setEnabledFilter(value); updateParams(searchParams, setSearchParams, { enabled: value === 'all' ? null : value }, false) }} options={[{ value: 'all', label: '全部启停状态' }, { value: 'true', label: '已启用' }, { value: 'false', label: '已停用' }]} /></Space>} />
      <Card bordered={false}>
        <Table rowKey="id" dataSource={visible} pagination={false} scroll={{ x: 1100 }} columns={[
          { title: '来源', dataIndex: 'name', width: 240, render: (value: string, item) => <Space direction="vertical" size={0}><Typography.Text strong>{value}</Typography.Text><Typography.Text type="secondary">{item.adapter} · {item.profile}</Typography.Text></Space> },
          { title: '健康', dataIndex: 'health_status', render: (value: string, item) => <Space><StatusTag status={value} />{item.last_error_code ? <Tag color="error">{item.last_error_code}</Tag> : null}</Space> },
          { title: '启用', dataIndex: 'enabled', render: (value: boolean, item) => <Switch checked={value} loading={toggle.isPending && toggle.variables?.id === item.id} checkedChildren="启用" unCheckedChildren="停用" onChange={(enabled) => toggle.mutate({ id: item.id, enabled })} /> },
          { title: '检查点', dataIndex: 'checkpoint', render: (value: SourceResponse['checkpoint']) => value ? <Typography.Text code>{JSON.stringify(value)}</Typography.Text> : '—' },
          { title: '最近成功', dataIndex: 'last_success_at', render: (value: string | null) => formatDate(value) },
          { title: '操作', key: 'actions', fixed: 'right', render: (_: unknown, item: SourceResponse) => <Space><Button size="small" icon={<PlayCircleOutlined />} onClick={() => run.mutate({ id: item.id, mode: 'latest' })}>抓取最新</Button><Button size="small" icon={<ClockCircleOutlined />} onClick={() => run.mutate({ id: item.id, mode: 'backfill', pages: 5 })}>回填 5 页</Button></Space> },
        ] as TableColumnsType<SourceResponse>} expandable={{ expandedRowRender: (item) => <Collapse items={[{ key: 'config', label: '配置详情', children: <JsonCard title="结构配置" value={item.config} /> }, { key: 'checkpoint', label: '检查点详情', children: <JsonCard title="运行时检查点" value={item.checkpoint} /> }]} /> }} />
      </Card>
    </Space>
  )
}

function JobDrawer({ jobId, onClose, sources }: { jobId?: string; onClose: () => void; sources: SourceResponse[] }) {
  const job = useQuery({ queryKey: ['job', jobId], queryFn: ({ signal }) => api.job(jobId as string, signal), enabled: Boolean(jobId), refetchInterval: (query) => isActive(query.state.data?.status) ? 5_000 : false })
  const events = useQuery({ queryKey: ['job-events', jobId], queryFn: ({ signal }) => api.jobEvents(jobId as string, signal), enabled: Boolean(jobId), refetchInterval: (_query) => isActive(job.data?.status) ? 5_000 : false })
  return <DetailDrawer open={Boolean(jobId)} onClose={onClose} title={job.data ? `${job.data.kind} · ${job.data.id.slice(0, 8)}` : '任务详情'}>
    {job.isLoading ? <LoadingBlock rows={5} /> : job.isError || !job.data ? <ErrorBlock error={job.error} onRetry={() => void job.refetch()} /> : <Space direction="vertical" className="drawer-stack" size={16}>
      <Space wrap><StatusTag status={job.data.status} /><Tag>{job.data.kind}</Tag>{job.data.source_id ? <Tag>{sourceLabel(job.data.source_id, sources)}</Tag> : null}</Space>
      <Descriptions bordered size="small" column={1}><Descriptions.Item label="任务 ID">{job.data.id}</Descriptions.Item><Descriptions.Item label="创建时间">{formatDate(job.data.created_at, true)}</Descriptions.Item><Descriptions.Item label="开始时间">{formatDate(job.data.started_at, true)}</Descriptions.Item><Descriptions.Item label="完成时间">{formatDate(job.data.finished_at, true)}</Descriptions.Item><Descriptions.Item label="尝试次数">{job.data.attempt} / {job.data.max_attempts}</Descriptions.Item></Descriptions>
      {job.data.error_message ? <Alert type={job.data.status === 'failed' ? 'error' : 'warning'} message={job.data.error_code ?? '任务异常'} description={<Space direction="vertical" size={4}><Typography.Text>{job.data.error_message}</Typography.Text><FailureUrlLinks urls={urlsFromMessage(job.data.error_message)} /></Space>} /> : null}
      <JsonCard title="统计信息" value={job.data.stats} />
      <Divider orientation="left">事件时间线</Divider>
      {events.data?.length ? <Timeline items={events.data.map((event) => { const urls = urlsFromDetails(event.details); return { color: event.level === 'error' ? 'red' : event.level === 'warning' ? 'orange' : 'blue', children: <Space direction="vertical" size={0}><Typography.Text>{event.message}</Typography.Text><FailureUrlLinks urls={urls.length ? urls : urlsFromMessage(event.message)} /><Typography.Text type="secondary">{formatDate(event.created_at, true)} · {event.code}</Typography.Text></Space> } })} /> : <EmptyBlock description="尚无事件" />}
    </Space>}
  </DetailDrawer>
}

export function JobsPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const navigate = useNavigate()
  const { id } = useParams()
  const sources = useQuery({ queryKey: ['sources'], queryFn: ({ signal }) => api.sources(signal) })
  const page = pageValue(searchParams)
  const pageSize = pageSizeValue(searchParams, 20)
  const query = useQuery({ queryKey: ['jobs', searchParams.toString()], queryFn: ({ signal }) => api.jobs({ page, pageSize, kind: searchParams.get('kind') || undefined, status: searchParams.get('status') || undefined, sourceId: searchParams.get('source_id') || undefined, signal }), refetchInterval: (result) => result.state.data?.items.some((item) => isActive(item.status)) ? 5_000 : false })
  const runAll = useMutation({ mutationFn: () => api.createCrawlRun({ mode: 'latest' }) })
  const notifyError = useNotifyError()
  const { message } = AntdApp.useApp()
  if (query.isLoading || sources.isLoading) return <LoadingBlock rows={7} />
  if (query.isError || sources.isError || !query.data) return <ErrorBlock error={query.error ?? sources.error} onRetry={() => void query.refetch()} />
  const items = query.data.items
  const detailClose = () => navigate({ pathname: '/jobs', search: compactQuery(searchParams) })
  return <Space direction="vertical" size={16} className="page-stack">
    <PageTitle title="任务" subtitle="抓取与预测共用的单并发队列" extra={<Space><Button type="primary" icon={<PlayCircleOutlined />} loading={runAll.isPending} onClick={() => runAll.mutate(undefined, { onSuccess: (job) => message.success(`已入队：${job.id}`), onError: notifyError })}>运行全部启用来源</Button><Button icon={<ReloadOutlined />} onClick={() => void query.refetch()}>手动刷新</Button></Space>} />
    <Card bordered={false} className="filter-card"><Space wrap><Select allowClear placeholder="任务类型" value={searchParams.get('kind') || undefined} style={{ width: 150 }} onChange={(value) => updateParams(searchParams, setSearchParams, { kind: value })} options={[{ value: 'crawl', label: '抓取' }, { value: 'forecast', label: '预测' }]} /><Select allowClear placeholder="任务状态" value={searchParams.get('status') || undefined} style={{ width: 150 }} onChange={(value) => updateParams(searchParams, setSearchParams, { status: value })} options={['queued', 'running', 'succeeded', 'partial', 'failed'].map((value) => ({ value, label: statusLabel(value) }))} /><Select allowClear placeholder="来源" value={searchParams.get('source_id') || undefined} style={{ width: 220 }} onChange={(value) => updateParams(searchParams, setSearchParams, { source_id: value })} options={sources.data?.map((item) => ({ value: item.id, label: item.name }))} /></Space></Card>
    <Card bordered={false} title={`任务列表 · ${query.data.total} 条`}><Table rowKey="id" loading={query.isFetching} dataSource={items} pagination={false} onRow={(record) => ({ onClick: () => navigate({ pathname: `/jobs/${record.id}`, search: compactQuery(searchParams) }), className: 'clickable-row' })} columns={[
      { title: '任务', dataIndex: 'id', render: (value: string) => <Typography.Text code>{value.slice(0, 8)}</Typography.Text> },
      { title: '类型', dataIndex: 'kind' },
      { title: '来源 / 合约', render: (_: unknown, item: JobResponse) => item.source_id ? sourceLabel(item.source_id, sources.data ?? []) : item.contract ?? '全部来源' },
      { title: '状态', dataIndex: 'status', render: (value: string) => <StatusTag status={value} /> },
      { title: '创建时间', dataIndex: 'created_at', render: (value: string) => formatDate(value) },
      { title: '错误', dataIndex: 'error_message', render: (value: string | null) => compactText(value, 70) },
      { title: '查看', render: () => <EyeOutlined /> },
    ] as TableColumnsType<JobResponse>} />
      <div className="pagination-row"><QueryPagination page={query.data.page} pageSize={query.data.page_size} total={query.data.total} onChange={(nextPage, nextPageSize) => updateParams(searchParams, setSearchParams, { page: nextPage, page_size: nextPageSize }, false)} /></div>
    </Card>
    <JobDrawer jobId={id} onClose={detailClose} sources={sources.data ?? []} />
  </Space>
}

function CalibrationPanel({ calibration }: { calibration: NonNullable<CalibrationResponse> }) {
  const navigate = useNavigate()
  const skipped = calibration.meta.skipped_reason
  const llmError = calibration.meta.llm_error
  return <Space direction="vertical" size={16} className="full-width">
    {skipped ? <Alert type="info" message="资讯校准已跳过" description={skipped} /> : llmError ? <Alert type="warning" message="LLM 校准失败，已透传原预测" description={llmError} /> : <Card size="small"><Space wrap><Statistic title="研判方向" value={{ bullish: '偏多', bearish: '偏空', range: '震荡' }[calibration.view] ?? calibration.view} /><Statistic title="研判置信度" value={calibration.confidence * 100} suffix="%" precision={1} /></Space><Divider /><Typography.Paragraph>{calibration.commentary || '暂无研判文本'}</Typography.Paragraph></Card>}
    <Table size="small" rowKey="day" pagination={false} dataSource={calibration.days} columns={[
      { title: '预测节点', dataIndex: 'day', render: (value: number) => `第 ${value * 7} 根` },
      { title: '上涨概率', render: (_: unknown, item) => `${formatPercent(item.original.up_probability)} → ${formatPercent(item.calibrated.up_probability)}` },
      { title: '收益率', render: (_: unknown, item) => `${formatReturn(item.original.predicted_return)} → ${formatReturn(item.calibrated.predicted_return)}` },
      { title: '偏移', render: (_: unknown, item) => `${formatPercent(item.applied_shift.prob)} / ${formatReturn(item.applied_shift.return)}` },
      { title: '一致性', dataIndex: 'agreement', render: (value: string) => <Tag color={value === 'agree' ? 'success' : 'warning'}>{value === 'agree' ? '一致' : '分歧'}</Tag> },
    ]} />
    {calibration.sources.length ? <Card size="small" title={`校准资讯 · ${calibration.sources.length} 条`}><Table size="small" rowKey="id" pagination={false} dataSource={calibration.sources} columns={[{ title: '时间', dataIndex: 'available_at', render: (value: string) => formatDate(value) }, { title: '事件', dataIndex: 'event_type', render: (value: string) => eventTypeLabel(value) }, { title: '标题', dataIndex: 'title', render: (value: string, item) => <Button type="link" onClick={() => navigate(`/articles/${item.id}`)}>{compactText(value, 70)}</Button> }, { title: '可影响端点', dataIndex: 'eligible_target_close_at', render: (value: string[]) => value.map((item) => formatDate(item)).join('、') }]} /></Card> : <EmptyBlock description="没有可用的校准资讯" />}
  </Space>
}

function ForecastDrawer({ runId, onClose }: { runId?: string; onClose: () => void }) {
  const run = useQuery({ queryKey: ['forecast-run', runId], queryFn: ({ signal }) => api.forecastRun(runId as string, signal), enabled: Boolean(runId), refetchInterval: (query) => isActive(query.state.data?.status) ? 5_000 : false })
  const result = useQuery({ queryKey: ['forecast-result', runId], queryFn: ({ signal }) => api.forecastResult(runId as string, signal), enabled: Boolean(runId) && Boolean(run.data && !isActive(run.data.status)), retry: false })
  return <DetailDrawer open={Boolean(runId)} onClose={onClose} title={run.data ? `${run.data.contract ?? '预测'} · ${statusLabel(run.data.status)}` : '预测详情'} width={860}>
    {run.isLoading ? <LoadingBlock rows={6} /> : run.isError || !run.data ? <ErrorBlock error={run.error} onRetry={() => void run.refetch()} /> : isActive(run.data.status) ? <Space direction="vertical" className="drawer-stack"><Alert type="info" message="预测任务执行中" description={`Worker 完成 ${run.data.forecast_provider === 'timesfm' ? 'TimesFM 3.0' : 'Kronos'} 预测后会继续进行资讯校准，详情每 5 秒刷新。`} showIcon /><Descriptions bordered size="small" column={1}><Descriptions.Item label="任务 ID">{run.data.id}</Descriptions.Item><Descriptions.Item label="预测模型">{run.data.forecast_provider === 'timesfm' ? 'TimesFM 3.0' : 'Kronos'}</Descriptions.Item><Descriptions.Item label="状态"><StatusTag status={run.data.status} /></Descriptions.Item></Descriptions></Space> : run.data.status === 'failed' ? <Alert type="error" message={run.data.error_code ?? '预测失败'} description={run.data.error_message ?? '未提供错误详情'} /> : result.isLoading ? <LoadingBlock rows={8} /> : result.isError || !result.data ? <ErrorBlock error={result.error} onRetry={() => void result.refetch()} /> : <ForecastResultContent result={result.data} runId={run.data.id} />}
  </DetailDrawer>
}

function ForecastResultContent({ result, runId }: { result: ForecastResultResponse; runId: string }) {
  return <Space direction="vertical" size={16} className="drawer-stack">
    <Space wrap><StatusTag status={result.run.status} /><Tag>{result.forecast.instrument}</Tag><Tag color="blue">{result.forecast.provider_id === 'timesfm' ? 'TimesFM 3.0' : result.forecast.provider_id}</Tag></Space>
    {result.has_plot ? <Card title="预测走势图" size="small"><Image preview={{ mask: '查看原图' }} src={api.forecastPlotUrl(runId)} alt={`${result.forecast.instrument} 预测走势图`} style={{ display: 'block', width: '100%' }} /></Card> : <Alert type="info" message="预测走势图尚未生成" />}
    <Descriptions bordered size="small" column={2}><Descriptions.Item label="预测起点">{formatDate(result.forecast.origin_timestamp)}</Descriptions.Item><Descriptions.Item label="起点收盘">{result.forecast.origin_close}</Descriptions.Item><Descriptions.Item label="预测区间">固定 21 根 K 线（第 21 根结束：{formatDate(result.forecast.target_close_at.at(-1) ?? '')}）</Descriptions.Item><Descriptions.Item label="任务状态"><StatusTag status={result.run.status} /></Descriptions.Item></Descriptions>
    {result.calibration ? <CalibrationPanel calibration={result.calibration} /> : <Alert type="info" message="本次任务没有生成资讯校准结果" />}
  </Space>
}

export function ForecastsPage() {
  const [searchParams] = useSearchParams()
  const navigate = useNavigate()
  const { id } = useParams()
  const commodities = useQuery({ queryKey: ['commodities'], queryFn: ({ signal }) => api.commodities(signal) })
  const runs = useQuery({ queryKey: ['forecast-runs'], queryFn: ({ signal }) => api.forecastRuns(1, 50, signal), refetchInterval: (query) => query.state.data?.items.some((item) => isActive(item.status)) ? 5_000 : false })
  const [form] = Form.useForm()
  const selectedSector = Form.useWatch('sector', form) as string | undefined
  const selectedCommodityCode = Form.useWatch('commodity_code', form) as string | undefined
  const [targetStartDate, setTargetStartDate] = useState(defaultForecastTargetStart)
  const create = useMutation({ mutationFn: api.createForecastRun, onSuccess: (job) => navigate(`/forecasts/${job.id}?contract=${encodeURIComponent(String(job.contract ?? form.getFieldValue('contract')))}`) })
  const notifyError = useNotifyError()
  if (commodities.isLoading || runs.isLoading) return <LoadingBlock rows={8} />
  if (commodities.isError || runs.isError || !runs.data || !commodities.data) return <ErrorBlock error={commodities.error ?? runs.error} onRetry={() => { void commodities.refetch(); void runs.refetch() }} />
  const items = runs.data.items
  const initialCommodity = commodities.data[0]
  const activeSector = selectedSector ?? initialCommodity?.sector
  const activeCommodity = selectedCommodityCode
    ? commodities.data.find((item) => item.code === selectedCommodityCode)
    : selectedSector ? undefined : initialCommodity
  const sectorOptions = [...new Set(commodities.data.map((item) => item.sector))]
    .sort((left, right) => left.localeCompare(right, 'zh-CN'))
    .map((sector) => ({ value: sector, label: commoditySectorLabel(sector) }))
  const commodityOptions = commodities.data
    .filter((item) => item.sector === activeSector)
    .sort((left, right) => left.name.localeCompare(right.name, 'zh-CN'))
    .map((item) => ({ value: item.code, label: `${item.name}（${item.futures_prefix}）· ${item.news_count} 条资讯` }))
  const requestedForecastProvider = searchParams.get('forecast_provider')
  const initialForecastProvider = requestedForecastProvider === 'kronos' || requestedForecastProvider === 'timesfm'
    ? requestedForecastProvider
    : 'timesfm'
  const targetStartIsValid = forecastTargetDays(targetStartDate).length === 3
  const updateTargetStartDate = (value: string) => {
    form.setFieldValue('target_start_date', value)
    setTargetStartDate(value)
  }
  const submit = (values: Record<string, unknown>) => {
    const request = { ...values }
    delete request.sector
    create.mutate(
      {
        ...request,
        contract: String(values.contract ?? '').trim(),
        calibrate: values.calibrate !== false,
      } as ForecastRunRequest,
      { onError: notifyError },
    )
  }
  return <Space direction="vertical" size={16} className="page-stack">
    <PageTitle title="预测" subtitle="选择板块、品种、合约与预测起点；系统固定预测后续 21 根 K 线" />
    <Card bordered={false} title="创建预测任务">
      <Alert type="info" showIcon message="Worker 会围绕预测起点拉取约 500 根历史 K 线与固定 21 根预测路径，并写入 data/kline；行情服务不可用时使用 v2 缓存。图中已有实际行情为黑线，未来区间只显示所选模型的预测与资讯校准走势。" style={{ marginBottom: 16 }} />
      <Form
        form={form}
        layout="vertical"
        initialValues={{
          sector: initialCommodity?.sector,
          commodity_code: initialCommodity?.code,
          contract: searchParams.get('contract') ?? undefined,
          forecast_provider: initialForecastProvider,
          target_start_date: targetStartDate,
          calibrate: true,
          lookback_days: 7,
          max_articles: 20,
        }}
        onFinish={submit}
      >
        <Space wrap align="end">
          <Form.Item name="sector" label="板块" rules={[{ required: true, message: '请选择板块' }]}>
            <Select
              style={{ width: 190 }}
              options={sectorOptions}
              onChange={(sector: string) => {
                const currentCommodity = form.getFieldValue('commodity_code') as string | undefined
                if (!commodities.data.some((item) => item.code === currentCommodity && item.sector === sector)) {
                  form.setFieldsValue({ commodity_code: undefined, contract: undefined })
                }
              }}
            />
          </Form.Item>
          <Form.Item name="commodity_code" label="品种" rules={[{ required: true, message: '请选择品种' }]}>
            <Select
              showSearch
              optionFilterProp="label"
              style={{ width: 220 }}
              placeholder="先选择板块"
              options={commodityOptions}
              onChange={() => {
                form.setFieldsValue({ contract: undefined })
              }}
            />
          </Form.Item>
          <Form.Item
            name="contract"
            label="具体合约"
            rules={[
              { required: true, message: '请输入或选择具体合约' },
              { pattern: /^[A-Za-z][A-Za-z0-9._-]*$/, message: '合约格式不正确' },
              {
                validator: async (_rule, value) => {
                  if (!value || !activeCommodity) return Promise.resolve()
                  const prefix = String(value).match(/^[A-Za-z]+/)?.[0]?.toLowerCase()
                  return prefix === activeCommodity.futures_prefix
                    ? Promise.resolve()
                    : Promise.reject(new Error(`该合约应以 ${activeCommodity.futures_prefix} 开头`))
                },
              },
            ]}
          >
            <Input
              style={{ width: 220 }}
              placeholder={activeCommodity ? `例如 ${activeCommodity.futures_prefix}2701` : '先选择品种'}
            />
          </Form.Item>
          <Form.Item
            name="target_start_date"
            label="预测起点"
            rules={[
              { required: true, message: '请选择起始交易日' },
              {
                validator: async (_rule, value) => forecastTargetDays(String(value ?? '')).length === 3
                  ? Promise.resolve()
                  : Promise.reject(new Error('起始日期必须为工作日')),
              },
            ]}
          >
            <Input
              type="date"
              max={maximumForecastTargetStart()}
              style={{ width: 170 }}
              onInput={(event) => updateTargetStartDate(event.currentTarget.value)}
              onChange={(event) => updateTargetStartDate(event.target.value)}
            />
          </Form.Item>
          <Form.Item name="forecast_provider" label="预测模型" rules={[{ required: true, message: '请选择预测模型' }]}>
            <Select style={{ width: 150 }} options={[{ value: 'kronos', label: 'Kronos' }, { value: 'timesfm', label: 'TimesFM 3.0' }]} />
          </Form.Item>
          <Form.Item name="calibrate" label="资讯校准" valuePropName="checked">
            <Switch checkedChildren="开启" unCheckedChildren="关闭" />
          </Form.Item>
          <Form.Item label=" ">
            <Button type="primary" htmlType="submit" icon={<PlayCircleOutlined />} loading={create.isPending}>开始预测</Button>
          </Form.Item>
        </Space>
        <Typography.Text type={targetStartIsValid ? undefined : 'danger'}>
          {targetStartIsValid ? `预测范围：从 ${targetStartDate} 起固定预测 21 根 K 线` : '请选择工作日作为预测起点'}
        </Typography.Text>
        {activeCommodity ? <Typography.Text type="secondary">已收录资讯：{activeCommodity.news_count} 条（已去重）</Typography.Text> : null}
        <Collapse ghost items={[{ key: 'advanced', label: '高级校准参数', children: <Space wrap><Form.Item name="lookback_days" label="资讯回溯天数"><InputNumber min={1} max={30} /></Form.Item><Form.Item name="max_articles" label="最多资讯"><InputNumber min={1} max={50} /></Form.Item><Form.Item name="model" label="校准模型"><Input placeholder="留空使用配置" /></Form.Item><Form.Item name="temperature" label="温度"><InputNumber min={0} max={2} step={0.1} /></Form.Item></Space> }]} />
      </Form>
    </Card>
    <Card bordered={false} title="历史预测任务"><Table rowKey="id" dataSource={items} pagination={false} onRow={(record) => ({ onClick: () => navigate(`/forecasts/${record.id}?contract=${encodeURIComponent(String(record.contract ?? ''))}`), className: 'clickable-row' })} columns={[{ title: '合约', dataIndex: 'contract' }, { title: '预测模型', dataIndex: 'forecast_provider', render: (value: string | null) => value === 'timesfm' ? 'TimesFM 3.0' : value ?? '—' }, { title: '预测起点', dataIndex: 'target_days', render: (value: string[] | null) => value?.[0] ?? '—' }, { title: '状态', dataIndex: 'status', render: (value: string) => <StatusTag status={value} /> }, { title: '校准', dataIndex: 'calibrate', render: (value: boolean) => value ? '预测 + 资讯' : '仅预测' }, { title: '创建时间', dataIndex: 'created_at', render: (value: string) => formatDate(value) }, { title: '错误', dataIndex: 'error_message', render: (value: string | null) => compactText(value, 70) }]} /></Card>
    <ForecastDrawer runId={id} onClose={() => navigate({ pathname: '/forecasts', search: compactQuery(searchParams) })} />
  </Space>
}

function ScheduleModal({ open, schedule, sources, onClose, onSaved }: { open: boolean; schedule: ScheduleResponse | null; sources: SourceResponse[]; onClose: () => void; onSaved: () => void }) {
  const [form] = Form.useForm()
  const notifyError = useNotifyError()
  const mutation = useMutation({ mutationFn: (values: ScheduleCreate) => schedule ? api.patchSchedule(schedule.id, values) : api.createSchedule(values), onSuccess: () => { onSaved(); onClose() }, onError: notifyError })
  return <Modal title={schedule ? '编辑调度' : '新建调度'} open={open} onCancel={onClose} destroyOnClose footer={null} afterOpenChange={(visible) => { if (visible) form.setFieldsValue(schedule ? { ...schedule, source_id: schedule.source_id ?? undefined } : { timezone: 'Asia/Shanghai', mode: 'latest', pages: 1, enabled: false, cron_expression: '0 8 * * *' }) }}><Form form={form} layout="vertical" onFinish={(values) => mutation.mutate({ ...values, source_id: values.source_id || null })}><Form.Item name="name" label="名称" rules={[{ required: true, message: '请输入名称' }]}><Input /></Form.Item><Form.Item name="source_id" label="来源"><Select allowClear placeholder="全部启用来源" options={sources.map((item) => ({ value: item.id, label: item.name }))} /></Form.Item><Form.Item name="cron_expression" label="Cron" rules={[{ required: true }]}><Input placeholder="0 8 * * *" /></Form.Item><Form.Item name="timezone" label="时区" rules={[{ required: true }]}><Input /></Form.Item><Space><Form.Item name="mode" label="抓取模式"><Radio.Group options={[{ label: '最新', value: 'latest' }, { label: '回填', value: 'backfill' }]} optionType="button" /></Form.Item><Form.Item name="pages" label="页数"><InputNumber min={1} max={20} /></Form.Item></Space><Form.Item name="enabled" label="状态" valuePropName="checked"><Switch checkedChildren="启用" unCheckedChildren="停用" /></Form.Item><Form.Item><Space><Button onClick={onClose}>取消</Button><Button type="primary" htmlType="submit" loading={mutation.isPending}>保存</Button></Space></Form.Item></Form></Modal>
}

export function SchedulesPage() {
  const sources = useQuery({ queryKey: ['sources'], queryFn: ({ signal }) => api.sources(signal) })
  const schedules = useQuery({ queryKey: ['schedules'], queryFn: ({ signal }) => api.schedules(signal) })
  const queryClient = useQueryClient()
  const notifyError = useNotifyError()
  const [modal, setModal] = useState<{ open: boolean; schedule: ScheduleResponse | null }>({ open: false, schedule: null })
  const toggle = useMutation({ mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) => api.patchSchedule(id, { enabled }), onSuccess: () => void queryClient.invalidateQueries({ queryKey: ['schedules'] }), onError: notifyError })
  const remove = useMutation({ mutationFn: api.deleteSchedule, onSuccess: () => void queryClient.invalidateQueries({ queryKey: ['schedules'] }), onError: notifyError })
  const presets = useMutation<unknown, unknown, Array<[string, string]>>({ mutationFn: async (entries) => { for (const [name, cron_expression] of entries) await api.createSchedule({ name, cron_expression, timezone: 'Asia/Shanghai', mode: 'latest', pages: 1, enabled: true }) }, onSuccess: () => void queryClient.invalidateQueries({ queryKey: ['schedules'] }), onError: notifyError })
  if (sources.isLoading || schedules.isLoading) return <LoadingBlock rows={7} />
  if (sources.isError || schedules.isError || !schedules.data || !sources.data) return <ErrorBlock error={sources.error ?? schedules.error} onRetry={() => void schedules.refetch()} />
  return <Space direction="vertical" size={16} className="page-stack">
    <PageTitle title="调度" subtitle="Cron、时区、页数与最近执行状态" extra={<Space><Button icon={<SettingOutlined />} onClick={() => presets.mutate([['每日一次', '37 8 * * *']])}>预设：每日一次</Button><Button icon={<SettingOutlined />} onClick={() => presets.mutate([['每日三次-早', '13 9 * * *'], ['每日三次-午', '17 13 * * *'], ['每日三次-晚', '23 18 * * *']])}>预设：每日三次</Button><Button type="primary" icon={<PlusOutlined />} onClick={() => setModal({ open: true, schedule: null })}>新建调度</Button></Space>} />
    <Card bordered={false}><Table rowKey="id" dataSource={schedules.data} pagination={false} scroll={{ x: 1200 }} columns={([{ title: '名称', dataIndex: 'name', render: (value: string, item) => <Space direction="vertical" size={0}><Typography.Text strong>{value}</Typography.Text><Typography.Text type="secondary">{item.timezone}</Typography.Text></Space> }, { title: '来源', dataIndex: 'source_id', render: (value: string | null) => value ? sourceLabel(value, sources.data) : '全部启用来源' }, { title: 'Cron', dataIndex: 'cron_expression' }, { title: '模式 / 页数', render: (_: unknown, item) => `${item.mode === 'latest' ? '最新' : '回填'} · ${item.pages} 页` }, { title: '状态', dataIndex: 'enabled', render: (value: boolean, item) => <Switch checked={value} loading={toggle.isPending && toggle.variables?.id === item.id} onChange={(enabled) => toggle.mutate({ id: item.id, enabled })} /> }, { title: '执行摘要', render: (_: unknown, item) => <ScheduleSummary nextRunAt={item.next_run_at} recentRun={item.recent_run} /> }, { title: '操作', fixed: 'right', render: (_: unknown, item) => <Space><Button icon={<EditOutlined />} onClick={() => setModal({ open: true, schedule: item })}>编辑</Button><Button danger icon={<DeleteOutlined />} onClick={() => Modal.confirm({ title: '删除这个调度？', content: '删除后不会删除历史任务，但会停止后续自动入队。', okText: '删除', okButtonProps: { danger: true }, cancelText: '取消', onOk: () => remove.mutate(item.id) })}>删除</Button></Space> }] as TableColumnsType<ScheduleResponse>)} /></Card>
    <ScheduleModal open={modal.open} schedule={modal.schedule} sources={sources.data} onClose={() => setModal({ open: false, schedule: null })} onSaved={() => void queryClient.invalidateQueries({ queryKey: ['schedules'] })} />
  </Space>
}
