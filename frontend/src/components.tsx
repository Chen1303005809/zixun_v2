import { CopyOutlined, ReloadOutlined } from '@ant-design/icons'
import { Alert, App as AntdApp, Button, Card, Drawer, Empty, Layout, Menu, Result, Skeleton, Space, Tag, Typography } from 'antd'
import { useQuery } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { Component } from 'react'
import { Link, Outlet, useLocation, useNavigate } from 'react-router-dom'

import { api, ApiClientError } from './api/client'
import { formatDate, statusLabel } from './lib/format'

const { Header, Sider, Content } = Layout
const { Text, Title } = Typography

export function StatusTag({ status }: { status: string | null | undefined }) {
  const color = status === 'succeeded' || status === 'healthy' ? 'success' : status === 'failed' || status === 'restricted' ? 'error' : status === 'running' || status === 'queued' ? 'processing' : 'default'
  return <Tag color={color}>{statusLabel(status)}</Tag>
}

export function PageTitle({ title, subtitle, extra }: { title: string; subtitle?: string; extra?: ReactNode }) {
  return (
    <div className="page-title-row">
      <div>
        <Title level={2} className="page-title">{title}</Title>
        {subtitle ? <Text type="secondary">{subtitle}</Text> : null}
      </div>
      {extra ? <Space wrap>{extra}</Space> : null}
    </div>
  )
}

export function LoadingBlock({ rows = 4 }: { rows?: number }) {
  return <Card bordered={false}><Skeleton active paragraph={{ rows }} /></Card>
}

export function ErrorBlock({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const message = error instanceof Error ? error.message : '请求失败，请稍后重试。'
  return (
    <Alert
      type="error"
      showIcon
      message="数据加载失败"
      description={message}
      action={onRetry ? <Button icon={<ReloadOutlined />} onClick={onRetry}>重试</Button> : undefined}
    />
  )
}

export function EmptyBlock({ description = '暂无数据', action }: { description?: string; action?: ReactNode }) {
  return <Card bordered={false}><Empty description={description}>{action}</Empty></Card>
}

export function DetailDrawer({ title, open, onClose, children, width = 680 }: { title: ReactNode; open: boolean; onClose: () => void; children: ReactNode; width?: number }) {
  return <Drawer title={title} open={open} onClose={onClose} width={width} destroyOnClose>{children}</Drawer>
}

export function CopyLinkButton() {
  const { message } = AntdApp.useApp()
  return (
    <Button
      icon={<CopyOutlined />}
      onClick={() => {
        void navigator.clipboard.writeText(window.location.href).then(() => message.success('链接已复制'))
      }}
    >
      复制链接
    </Button>
  )
}

export function JsonCard({ title, value }: { title: string; value: unknown }) {
  return (
    <Card size="small" title={title} className="json-card">
      <pre>{JSON.stringify(value ?? {}, null, 2)}</pre>
    </Card>
  )
}

export function OfflinePage({ onRetry }: { onRetry: () => void }) {
  return <Result status="500" title="后端离线" subTitle="无法连接到本机 FastAPI，请确认 API 与 Worker 已启动。" extra={<Button type="primary" onClick={onRetry}>重新连接</Button>} />
}

export class ErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state: { error: Error | null } = { error: null }

  static getDerivedStateFromError(error: Error) {
    return { error }
  }

  render() {
    if (this.state.error) {
      return <Result status="error" title="页面发生异常" subTitle={this.state.error.message} />
    }
    return this.props.children
  }
}

const menuItems = [
  { key: '/overview', label: <Link to="/overview">概览</Link> },
  { key: '/articles', label: <Link to="/articles">资讯</Link> },
  { key: '/sources', label: <Link to="/sources">来源</Link> },
  { key: '/jobs', label: <Link to="/jobs">任务</Link> },
  { key: '/forecasts', label: <Link to="/forecasts">预测</Link> },
  { key: '/schedules', label: <Link to="/schedules">调度</Link> },
]

function selectedMenuKey(pathname: string): string {
  const match = menuItems.find((item) => pathname === item.key || pathname.startsWith(`${item.key}/`))
  return match?.key ?? '/overview'
}

export function AppShell() {
  const location = useLocation()
  const navigate = useNavigate()
  const health = useQuery({ queryKey: ['health'], queryFn: ({ signal }) => api.health(signal), retry: false, refetchInterval: 30_000 })

  return (
    <Layout className="app-layout">
      <Sider width={216} theme="light" className="app-sider">
        <div className="brand" onClick={() => navigate('/overview')} role="button" tabIndex={0}>
          <div className="brand-mark">研</div>
          <div><strong>资讯研判台</strong><Text type="secondary">ZIXUN V2</Text></div>
        </div>
        <Menu mode="inline" selectedKeys={[selectedMenuKey(location.pathname)]} items={menuItems} />
        <div className="sider-footer"><Text type="secondary">单用户本机工具</Text></div>
      </Sider>
      <Layout>
        <Header className="app-header">
          <Space>
            <span className={`health-dot ${health.isError ? 'offline' : 'online'}`} />
            <Text type="secondary">{health.isError ? '后端离线' : health.isLoading ? '连接中…' : 'API 已连接'}</Text>
          </Space>
          <Text type="secondary">数据时区：Asia/Shanghai</Text>
        </Header>
        <Content className="app-content">
          {health.isError ? <OfflinePage onRetry={() => void health.refetch()} /> : <Outlet />}
        </Content>
      </Layout>
    </Layout>
  )
}

export function useNotifyError() {
  const { message } = AntdApp.useApp()
  return (error: unknown, ...context: unknown[]) => {
    const fallback = typeof context[0] === 'string' ? context[0] : '操作失败'
    const text = error instanceof ApiClientError ? error.message : error instanceof Error ? error.message : fallback
    message.error(text)
  }
}

export function ScheduleSummary({ nextRunAt, recentRun }: { nextRunAt: string | null; recentRun: { job_status: string | null; due_at: string } | null }) {
  return (
    <Space direction="vertical" size={0}>
      <Text>下次：{formatDate(nextRunAt)}</Text>
      <Text type="secondary">最近：{recentRun ? `${statusLabel(recentRun.job_status)} · ${formatDate(recentRun.due_at)}` : '尚未执行'}</Text>
    </Space>
  )
}
