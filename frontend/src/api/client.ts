import createClient from 'openapi-fetch'

import type {
  ArticleDetailResponse,
  ArticlesFacetsResponse,
  ArticlesResponse,
  CommodityResponse,
  CrawlRunRequest,
  ErrorResponse,
  ForecastContractsResponse,
  ForecastResultResponse,
  ForecastRunRequest,
  HealthResponse,
  JobEventResponse,
  JobResponse,
  JobsResponse,
  OverviewResponse,
  ScheduleCreate,
  SchedulePatch,
  ScheduleResponse,
  SourcePatch,
  SourceResponse,
} from './types'
import type { paths } from './generated'

const client = createClient<paths>({
  baseUrl: import.meta.env.MODE === 'test' ? 'http://127.0.0.1' : '',
  fetch: (input) => globalThis.fetch(input),
})

export class ApiClientError extends Error {
  readonly status: number
  readonly code: string
  readonly details: Record<string, unknown>

  constructor(message: string, status: number, error?: ErrorResponse['error']) {
    super(message)
    this.name = 'ApiClientError'
    this.status = status
    this.code = error?.code ?? 'request_failed'
    this.details = error?.details ?? {}
  }
}

type Result<T> = { data?: T; error?: unknown; response: Response }

async function unwrap<T>({ data, error, response }: Result<T>): Promise<T> {
  if (!response.ok) {
    const envelope = error as ErrorResponse | undefined
    throw new ApiClientError(
      envelope?.error?.message ?? `请求失败（HTTP ${response.status}）`,
      response.status,
      envelope?.error,
    )
  }
  return data as T
}

function compact<T extends Record<string, unknown>>(value: T): Partial<T> {
  return Object.fromEntries(Object.entries(value).filter(([, item]) => item !== undefined && item !== null)) as Partial<T>
}

export const api = {
  health: (signal?: AbortSignal) => client.GET('/api/v1/health', { signal }).then((result) => unwrap<HealthResponse>(result)),
  overview: (signal?: AbortSignal) => client.GET('/api/v1/overview', { signal }).then((result) => unwrap<OverviewResponse>(result)),
  commodities: (signal?: AbortSignal) => client.GET('/api/v1/commodities', { signal }).then((result) => unwrap<CommodityResponse[]>(result)),
  sources: (signal?: AbortSignal) => client.GET('/api/v1/sources', { signal }).then((result) => unwrap<SourceResponse[]>(result)),
  patchSource: (sourceId: string, body: SourcePatch) =>
    client
      .PATCH('/api/v1/sources/{source_id}', { params: { path: { source_id: sourceId } }, body })
      .then((result) => unwrap<SourceResponse>(result)),
  createCrawlRun: (body: CrawlRunRequest) =>
    client.POST('/api/v1/crawl-runs', { body }).then((result) => unwrap<JobResponse>(result)),
  forecastContracts: (signal?: AbortSignal) =>
    client.GET('/api/v1/forecast-contracts', { signal }).then((result) => unwrap<ForecastContractsResponse[]>(result)),
  forecastRuns: (page = 1, pageSize = 20, signal?: AbortSignal) =>
    client
      .GET('/api/v1/forecast-runs', { params: { query: { page, page_size: pageSize } }, signal })
      .then((result) => unwrap<JobsResponse>(result)),
  createForecastRun: (body: ForecastRunRequest) =>
    client.POST('/api/v1/forecast-runs', { body }).then((result) => unwrap<JobResponse>(result)),
  forecastRun: (runId: string, signal?: AbortSignal) =>
    client.GET('/api/v1/forecast-runs/{run_id}', { params: { path: { run_id: runId } }, signal }).then((result) => unwrap<JobResponse>(result)),
  forecastResult: (runId: string, signal?: AbortSignal) =>
    client
      .GET('/api/v1/forecast-runs/{run_id}/result', { params: { path: { run_id: runId } }, signal })
      .then((result) => unwrap<ForecastResultResponse>(result)),
  forecastPlotUrl: (runId: string) => `/api/v1/forecast-runs/${encodeURIComponent(runId)}/plot`,
  jobs: (params: {
    page?: number
    pageSize?: number
    kind?: string
    status?: string
    sourceId?: string
    signal?: AbortSignal
  } = {}) =>
    client
      .GET('/api/v1/jobs', {
        params: {
          query: compact({
            page: params.page ?? 1,
            page_size: params.pageSize ?? 20,
            kind: params.kind,
            status: params.status,
            source_id: params.sourceId,
          }),
        },
        signal: params.signal,
      })
      .then((result) => unwrap<JobsResponse>(result)),
  job: (jobId: string, signal?: AbortSignal) =>
    client.GET('/api/v1/jobs/{job_id}', { params: { path: { job_id: jobId } }, signal }).then((result) => unwrap<JobResponse>(result)),
  jobEvents: (jobId: string, signal?: AbortSignal) =>
    client
      .GET('/api/v1/jobs/{job_id}/events', { params: { path: { job_id: jobId } }, signal })
      .then((result) => unwrap<JobEventResponse[]>(result)),
  articles: (params: {
    commodity?: string
    sourceId?: string
    contentType?: string
    eventType?: string
    priceEcho?: boolean
    dateFrom?: string
    dateTo?: string
    keyword?: string
    includeDuplicates?: boolean
    page?: number
    pageSize?: number
    signal?: AbortSignal
  } = {}) =>
    client
      .GET('/api/v1/articles', {
        params: {
          query: compact({
            commodity: params.commodity,
            source_id: params.sourceId,
            content_type: params.contentType,
            event_type: params.eventType,
            price_echo: params.priceEcho,
            date_from: params.dateFrom,
            date_to: params.dateTo,
            keyword: params.keyword,
            include_duplicates: params.includeDuplicates,
            page: params.page ?? 1,
            page_size: params.pageSize ?? 20,
          }),
        },
        signal: params.signal,
      })
      .then((result) => unwrap<ArticlesResponse>(result)),
  articleFacets: (signal?: AbortSignal) =>
    client.GET('/api/v1/articles/facets', { signal }).then((result) => unwrap<ArticlesFacetsResponse>(result)),
  article: (articleId: number, signal?: AbortSignal) =>
    client
      .GET('/api/v1/articles/{article_id}', { params: { path: { article_id: articleId } }, signal })
      .then((result) => unwrap<ArticleDetailResponse>(result)),
  schedules: (signal?: AbortSignal) => client.GET('/api/v1/schedules', { signal }).then((result) => unwrap<ScheduleResponse[]>(result)),
  createSchedule: (body: ScheduleCreate) =>
    client.POST('/api/v1/schedules', { body }).then((result) => unwrap<ScheduleResponse>(result)),
  patchSchedule: (scheduleId: string, body: SchedulePatch) =>
    client
      .PATCH('/api/v1/schedules/{schedule_id}', { params: { path: { schedule_id: scheduleId } }, body })
      .then((result) => unwrap<ScheduleResponse>(result)),
  deleteSchedule: (scheduleId: string) =>
    client
      .DELETE('/api/v1/schedules/{schedule_id}', { params: { path: { schedule_id: scheduleId } } })
      .then((result) => unwrap<unknown>(result).then(() => undefined)),
}

export type { ArticleDetailResponse, ArticlesResponse, JobResponse, ScheduleResponse, SourceResponse }
